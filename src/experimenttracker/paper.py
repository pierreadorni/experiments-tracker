"""The Autopilot run's paper: one source folder, compiled and counted by the tracker.

The lead keeps the paper as a folder in its worktree and publishes it whole. The
tracker copies the folder, compiles the copy without shell access, renders its pages
and counts what a reviewer would look at first, so neither the lead nor the owner has
to trust a remembered state of the draft. A folder that does not compile is not
published: the last good version stays the official one.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

MAX_FILES = 300
MAX_BYTES = 40 * 1024 * 1024
MAX_PAGES = 20
MAX_ERRORS = 8
# The lead's tool call is cut at 120 seconds, so every step shares one shorter deadline.
COMPILE_SECONDS = 90
DPI = 130
PDF, SOURCE = "paper.pdf", "paper-source.zip"
_MAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.tex")
_BUILD_PRODUCTS = {
    ".aux", ".bcf", ".blg", ".fdb_latexmk", ".fls", ".lof", ".log", ".lot", ".out", ".synctex", ".toc"
}  # fmt: skip


class PaperError(ValueError):
    """The folder cannot be published; the text tells the lead what to correct."""


def page_name(number):
    return f"page-{number}.png"


def page_images(target):
    """The rendered pages of one published version, in order."""
    pages = (Path(target) / page_name(number) for number in range(1, MAX_PAGES + 1))
    return [path for path in pages if path.is_file()]


def facts(text):
    """Countable properties of the LaTeX source, so no agent has to judge or remember them."""
    body = _uncommented(text)
    cites = {
        key.strip()
        for group in re.findall(r"\\cite\w*\*?(?:\[[^\]]*\])*\{([^}]*)\}", body)
        for key in group.split(",")
        if key.strip()
    }
    return {
        "words": len(re.findall(r"[A-Za-z][A-Za-z'-]+", re.sub(r"\\[A-Za-z]+\*?", " ", body))),
        # A figure may be drawn in LaTeX, and one figure may hold several images.
        "figures": body.count("\\begin{figure") or body.count("\\includegraphics"),
        "tables": body.count("\\begin{table"),
        "citations": len(cites),
        "todos": body.count("TODO"),
    }


def describe(counted):
    """The counted properties as one line for a prompt."""
    text = (
        f"about {counted['words']} words, {counted['figures']} figures, {counted['tables']} tables, "
        f"{counted['citations']} distinct citations, {counted['todos']} TODO marks"
    )
    if counted.get("pages"):
        pages = f"{counted['pages']} pages"
        if counted.get("references_page"):
            pages += f" (the reference list starts on page {counted['references_page']})"
        text = pages + ", " + text
    return text


def gaps(counted):
    """Defects that can be counted, for a prompt.

    A count is a target as soon as it is a threshold, so whether there is enough of
    something (citations, figures, text) is left to the review of the rendered pages.
    """
    found = []
    if not counted["figures"]:
        found.append("no figures")
    if counted["todos"]:
        found.append(f"{counted['todos']} TODO marks")
    return found + counted.get("problems", [])


def latest(db, run_id):
    """The newest paper version with its counts, or ``None``.

    A published version carries what the compilation found; one saved as text only (before
    ``publish_paper``) is counted from its source and marked as not compiled.
    """
    row = db.execute(
        "SELECT d.version,d.content,d.created_at,f.id AS file_id,r.result FROM autopilot_documents d "
        "LEFT JOIN autopilot_files f ON f.request_id=d.request_id AND f.run_id=d.run_id "
        "LEFT JOIN autopilot_requests r ON r.request_id=d.request_id "
        "WHERE d.run_id=? AND d.name='paper.tex' ORDER BY d.version DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    receipt = json.loads(row["result"] or "{}")
    counted = receipt.get("paper") if isinstance(receipt, dict) else None
    return {
        "version": row["version"],
        "created_at": row["created_at"],
        "compiled": row["file_id"] is not None,
        **(counted or facts(row["content"])),
    }


def current_pages(db, run_id):
    """The page images of the newest version, or none when it was not compiled."""
    row = db.execute(
        "SELECT f.path FROM autopilot_documents d LEFT JOIN autopilot_files f "
        "ON f.request_id=d.request_id AND f.run_id=d.run_id "
        "WHERE d.run_id=? AND d.name='paper.tex' ORDER BY d.version DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    return page_images(Path(row["path"]).parent) if row and row["path"] else []


def review(db, run_id):
    """The Strategist's newest verdict on a paper version, or ``None``.

    ``current`` says whether it judged the newest version, so an edit made after a review
    is never covered by it.
    """
    from . import autopilot_policy

    row = db.execute(
        "SELECT json_extract(input,'$.paper_version') AS version,result FROM agent_actions "
        "WHERE experiment_id=? AND phase='strategist' AND state='completed' "
        "AND json_extract(input,'$.paper_version') IS NOT NULL "
        "ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (autopilot_policy.lead_id(run_id),),
    ).fetchone()
    if row is None:
        return None
    note = json.loads(row["result"] or "{}")
    newest = db.execute(
        "SELECT MAX(version) AS version FROM autopilot_documents WHERE run_id=? AND name='paper.tex'",
        (run_id,),
    ).fetchone()["version"]
    return {
        "version": row["version"],
        "current": row["version"] == newest,
        "verdict": note.get("paper_verdict", "not_reviewed"),
        "blockers": note.get("paper_blockers", []),
    }


def accepted(db, run_id):
    """Whether a review of the newest version found nothing that blocks submission."""
    verdict = review(db, run_id)
    return verdict is not None and verdict["current"] and verdict["verdict"] == "ready"


def review_line(db, run_id):
    verdict = review(db, run_id)
    if verdict is None:
        return "Paper review: none yet; end a turn with done to ask for one"
    text = f"Paper review: version {verdict['version']} is " + (
        "ready for submission"
        if verdict["verdict"] == "ready"
        else f"not ready, {len(verdict['blockers'])} blocking points"
        if verdict["verdict"] == "major_revision"
        else "not judged"
    )
    if not verdict["current"]:
        text += "; the newest version is not reviewed yet, end a turn with done to ask for it"
    return text


def status_line(db, run_id):
    """The paper's counted state for the lead's and the Strategist's project status."""
    paper = latest(db, run_id)
    if paper is None:
        return "Paper: no draft yet"
    line = f"Paper: version {paper['version']}, {describe(paper)}"
    if not paper["compiled"]:
        line += "; never compiled by the tracker, publish its folder with publish_paper"
    missing = gaps(paper)
    if missing:
        line += "\nPaper still lacks or shows: " + "; ".join(missing)
    return line + "\n" + review_line(db, run_id)


def _uncommented(text):
    return re.sub(r"(?<!\\)%.*", "", text)


def _text(path):
    return path.read_text(encoding="utf-8", errors="replace")


def flatten(folder, name, depth=0):
    """The main file with its ``\\input`` and ``\\include`` files in place, as one text."""

    def included(match):
        target = match.group(1).strip()
        for candidate in (target, target + ".tex"):
            path = folder / candidate
            if path.is_file() and path.resolve().is_relative_to(folder.resolve()):
                return flatten(folder, candidate, depth + 1)
        return match.group(0)

    text = _text(folder / name)
    if depth >= 5:
        return text
    return re.sub(r"(?<!\\)\\(?:input|include)\{([^}]+)\}", included, text)


def _folder(worktree, value):
    root = Path(worktree).resolve()
    requested = Path(value)
    path = requested if requested.is_absolute() else root / requested
    if ".." in requested.parts or path.is_symlink() or not path.is_dir():
        raise PaperError(f"paper folder {value!r} is not a directory inside your worktree")
    path = path.resolve()
    if path == root or not path.is_relative_to(root):
        raise PaperError("the paper needs its own folder inside your worktree, such as paper/")
    return path


def collect(worktree, folder, main):
    """The relative paths of the folder's source files, within the size limits."""
    source = _folder(worktree, folder)
    if not _MAIN.fullmatch(main):
        raise PaperError("main must be a .tex file name at the top of the paper folder")
    built = {main[:-4] + ".pdf", main[:-4] + ".synctex.gz"}
    names, total = [], 0
    for directory, folders, files in os.walk(source):
        folders[:] = sorted(f for f in folders if not f.startswith("."))
        for name in [*folders, *files]:
            if (Path(directory) / name).is_symlink():
                raise PaperError(f"the paper folder contains a link, copy the file instead: {name}")
        for name in sorted(files):
            path = Path(directory) / name
            relative = path.relative_to(source).as_posix()
            if name.startswith(".") or path.suffix.lower() in _BUILD_PRODUCTS or relative in built:
                continue
            total += path.stat().st_size
            names.append(relative)
            if len(names) > MAX_FILES or total > MAX_BYTES:
                raise PaperError(
                    f"the paper folder is over {MAX_FILES} files or {MAX_BYTES // 1024 // 1024} MiB: "
                    "keep only what the paper needs"
                )
    if main not in names:
        raise PaperError(f"{main} is missing from the paper folder")
    return source, names


class _Tools:
    """Run bounded programs in the build copy under one shared deadline."""

    def __init__(self, cwd, home):
        self.cwd = cwd
        self.deadline = time.monotonic() + COMPILE_SECONDS
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home),
            "TEXMFHOME": str(home / "texmf"),
            "TEXMFVAR": str(home / "texmf-var"),
            "TEXMFCONFIG": str(home / "texmf-config"),
            "LC_ALL": "C.UTF-8",
            # TeX reads and writes only below the build copy and the TeX installation.
            "openin_any": "p",
            "openout_any": "p",
            "max_print_line": "1000",
            "error_line": "254",
            "half_error_line": "238",
        }

    def run(self, *command):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise PaperError(f"compilation took longer than {COMPILE_SECONDS} seconds")
        # The file-size limit keeps a looping document from filling the state disk.
        process = subprocess.Popen(
            ["/bin/sh", "-c", 'ulimit -f 400000; exec "$@"', "sh", *command],
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            return process.wait(left)
        except subprocess.TimeoutExpired:
            raise PaperError(f"compilation took longer than {COMPILE_SECONDS} seconds") from None
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def errors(log):
    """The first LaTeX errors of a log, each with the source line it stopped at."""
    lines, found = log.splitlines(), []
    for index, line in enumerate(lines):
        if not (re.match(r"\S[^:]*:\d+: ", line) or line.startswith("! ")):
            continue
        at = next((x.strip() for x in lines[index + 1 : index + 12] if re.match(r"l\.\d+ ", x)), "")
        text = line.strip().removeprefix("! ") + (f" [{at}]" if at else "")
        if text not in found and "==> Fatal error occurred" not in text:
            found.append(text[:400])
        if len(found) >= MAX_ERRORS:
            break
    return found


def problems(log, bibliography=""):
    """What compiled but is still visibly wrong on the page."""
    missing = {"Citation": [], "Reference": []}
    for kind, key in re.findall(r"(Citation|Reference) [`'](.+?)'[^\n]*undefined", log):
        if key not in missing[kind]:
            missing[kind].append(key)
    found = [f"undefined {kind.lower()}s: {', '.join(keys[:10])}" for kind, keys in missing.items() if keys]
    wide = [float(w) for w in re.findall(r"Overfull \\hbox \(([\d.]+)pt too wide\)", log)]
    wide = [w for w in wide if w > 5]
    if wide:
        found.append(f"text runs past its column in {len(wide)} places, by up to {max(wide):.0f} pt")
    entries = re.findall(r"^Warning--(.+)$", bibliography, re.M)
    if entries:
        found.append(f"{len(entries)} BibTeX warnings, first: {entries[0][:160]}")
    return found


def _compile(tools, build, main):
    stem = main[:-4]
    latex = shutil.which("pdflatex")
    command = (latex, "-no-shell-escape", "-interaction=nonstopmode", "-file-line-error", main)

    def typeset():
        tools.run(*command)
        log = build / f"{stem}.log"
        text = _text(log) if log.is_file() else ""
        broken = errors(text)
        if broken or not (build / f"{stem}.pdf").is_file():
            raise PaperError(
                "LaTeX errors:\n- " + "\n- ".join(broken or [text[-600:].strip() or "pdflatex wrote no log"])
            )
        return text

    log, bibliography = typeset(), ""
    aux = _text(build / f"{stem}.aux") if (build / f"{stem}.aux").is_file() else ""
    if (build / f"{stem}.bcf").is_file():
        biber = shutil.which("biber")
        if not biber:
            raise PaperError("biblatex needs biber, which this host does not have: use BibTeX")
        if tools.run(biber, "--quiet", stem):
            raise PaperError("biber failed: " + _tail(build / f"{stem}.blg"))
        log = typeset()
    elif "\\bibdata" in aux and "\\citation" in aux:  # BibTeX refuses a draft that cites nothing
        bibtex = shutil.which("bibtex")
        failed = tools.run(bibtex, stem) > 1 if bibtex else True
        report = build / f"{stem}.blg"
        bibliography = _text(report) if report.is_file() else ""
        if failed:
            raise PaperError("BibTeX failed: " + (_tail(report) if bibtex else "bibtex is not installed"))
        log = typeset()
    for _ in range(3):
        log = typeset()
        if not re.search(r"Rerun to get|Rerun LaTeX|may have changed", log):
            break
    return log, bibliography


def _tail(path):
    """The end of a bibliography log, without BibTeX's usage statistics."""
    return _text(path).partition("You've used")[0][-800:].strip() if path.is_file() else "no log"


def _render(tools, pdf, target, pages):
    """Page images for the web app and the page on which the references start, if the host can."""
    ghostscript = shutil.which("gs")
    if not ghostscript:
        return None
    common = (ghostscript, "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", f"-dLastPage={min(pages, MAX_PAGES)}")
    tools.run(
        *common,
        "-sDEVICE=png16m",
        f"-r{DPI}",
        "-dTextAlphaBits=4",
        "-dGraphicsAlphaBits=4",
        f"-sOutputFile={target}/page-%d.png",
        str(pdf),
    )
    home = Path(tools.env["HOME"])
    tools.run(*common, "-sDEVICE=txtwrite", f"-sOutputFile={home}/page-%d.txt", str(pdf))
    start = None
    for number in range(1, min(pages, MAX_PAGES) + 1):
        path = home / f"page-{number}.txt"
        # Small capitals and letter spacing split the heading, and columns share lines.
        text = re.sub(r"[ \t]", "", _text(path)).upper() if path.is_file() else ""
        if re.search(r"REFERENCES(\n|\[1\]|1\.)", text) or "BIBLIOGRAPHY\n" in text:
            start = number
    return start


def build(worktree, folder, main, target):
    """Compile a copy of the paper folder into ``target`` and return its text and counts.

    ``target`` gains the PDF, the source archive and the page images. Without pdflatex on
    the host, only the source archive is made and the counts carry no page number.
    """
    source, names = collect(worktree, folder, main)
    target = Path(target)
    target.mkdir(parents=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".paper-", dir=target.parent) as scratch:
        copy, home = Path(scratch) / "build", Path(scratch) / "home"
        home.mkdir()
        for name in names:
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, copy / name, follow_symlinks=False)
        text = flatten(copy, main)
        with zipfile.ZipFile(target / SOURCE, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in names:  # fixed timestamps: the same folder gives the same bytes
                archive.writestr(
                    zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)),
                    (copy / name).read_bytes(),
                    zipfile.ZIP_DEFLATED,
                )
        counted = facts(text)
        if not shutil.which("pdflatex"):
            return text, {**counted, "problems": ["not compiled: this host has no pdflatex"]}
        tools = _Tools(copy, home)
        log, bibliography = _compile(tools, copy, main)
        pdf = copy / (main[:-4] + ".pdf")
        written = re.findall(r"Output written on .*?\((\d+) pages?", log)
        pages = int(written[-1]) if written else 0
        try:
            references = _render(tools, pdf, target, pages)
        except PaperError:
            references = None  # the PDF is good; only its previews ran out of time
        shutil.copyfile(pdf, target / PDF)
        return text, {
            **counted,
            "pages": pages,
            "references_page": references,
            "problems": problems(log, bibliography),
        }
