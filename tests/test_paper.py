"""The lead publishes one paper folder; the tracker compiles, counts and shows it."""

import io
import shutil
import zipfile
from uuid import uuid4

import pytest
from test_autopilot_strategist import main_argument
from test_iteration_autopilot import action as lead_action
from test_iteration_autopilot import tool

from experimenttracker import autopilot_policy, paper, strategist
from experimenttracker.publish.projections import Projections
from experimenttracker.store import Conflict

LATEX = shutil.which("pdflatex") and shutil.which("bibtex")
MAIN = r"""\documentclass{article}
\usepackage{graphicx}
\begin{document}
\title{Synthetic} \author{Nobody}\maketitle
\input{sections/body}
\bibliographystyle{plain}\bibliography{refs}
\end{document}
"""
BODY = r"""Synthetic text citing \cite{one} and \cite{absent}. % \cite{hidden} TODO
See Figure~\ref{nowhere}. TODO: a result.
"""
BIB = "@misc{one, title={Synthetic entry}, author={Nobody}, year={2020}}\n"


def folder(root, **files):
    path = root / "paper"
    (path / "sections").mkdir(parents=True)
    contents = {"paper.tex": MAIN, "sections/body.tex": BODY, "refs.bib": BIB, "paper.log": "old", **files}
    for name, text in contents.items():
        (path / name).write_text(text)
    return path


def request(**fields):
    return {"request_id": str(uuid4()), **fields}


def fake_build(calls, **counted):
    """A stand-in for the compiler that writes the files a real build leaves."""

    def build(worktree, name, main, target):
        calls.append((str(worktree), name, main))
        target.mkdir(parents=True)
        (target / paper.PDF).write_bytes(b"%PDF synthetic")
        (target / paper.page_name(1)).write_bytes(b"\x89PNG one")
        (target / paper.page_name(2)).write_bytes(b"\x89PNG two")
        with zipfile.ZipFile(target / paper.SOURCE, "w") as archive:
            archive.writestr("paper.tex", "source")
        text = r"\cite{a} \includegraphics{f}"
        return text, {**paper.facts(text), "pages": 2, "references_page": 2, "problems": [], **counted}

    return build


def test_only_the_papers_own_sources_are_collected(tmp_path):
    path = folder(tmp_path)
    (path / ".hidden").write_text("x")
    (path / "paper.pdf").write_text("old build")
    assert paper.collect(tmp_path, "paper", "paper.tex")[1] == ["paper.tex", "refs.bib", "sections/body.tex"]
    for name, main in (
        (".", "paper.tex"),
        ("../x", "paper.tex"),
        ("/etc", "paper.tex"),
        ("missing", "paper.tex"),
    ):
        with pytest.raises(paper.PaperError):
            paper.collect(tmp_path, name, main)
    for main in ("other.tex", "-shell-escape.tex", "sections/body.tex"):
        with pytest.raises(paper.PaperError):
            paper.collect(tmp_path, "paper", main)
    (path / "secret.tex").symlink_to("/etc/passwd")
    with pytest.raises(paper.PaperError, match="link"):
        paper.collect(tmp_path, "paper", "paper.tex")


def test_counts_read_the_included_files_and_ignore_comments(tmp_path):
    text = paper.flatten(folder(tmp_path), "paper.tex")
    counted = paper.facts(text)
    assert counted["citations"] == 2 and counted["todos"] == 1 and counted["figures"] == 0
    drawn = r"\begin{figure}\begin{tikzpicture}\end{tikzpicture}\end{figure}"
    assert paper.facts(drawn)["figures"] == 1
    assert paper.facts(drawn + r"\begin{figure*}\includegraphics{a}\includegraphics{b}")["figures"] == 2
    assert paper.gaps(counted) == ["no figures", "only 2 works cited", "1 TODO marks"]


def test_a_log_gives_errors_with_their_line_and_visible_problems():
    log = (
        "./paper.tex:7: Undefined control sequence.\nl.7 \\nope\n"
        "LaTeX Warning: Citation `absent' on page 1 undefined on input line 3.\n"
        "Package natbib Warning: Citation `absent' on page 2 undefined on input line 9.\n"
        "LaTeX Warning: Reference `nowhere' on page 1 undefined on input line 4.\n"
        "Overfull \\hbox (1.2pt too wide) in paragraph\nOverfull \\hbox (31.7pt too wide) in paragraph\n"
    )
    assert paper.errors(log) == ["./paper.tex:7: Undefined control sequence. [l.7 \\nope]"]
    assert paper.problems(log) == [
        "undefined citations: absent",
        "undefined references: nowhere",
        "text runs past its column in 1 places, by up to 32 pt",
    ]


@pytest.mark.skipif(not LATEX, reason="needs pdflatex and bibtex")
def test_a_real_folder_compiles_with_its_bibliography(tmp_path):
    folder(tmp_path)
    target = tmp_path / "out"
    text, counted = paper.build(tmp_path, "paper", "paper.tex", target)
    assert "Synthetic text citing" in text and counted["pages"] == 1
    assert "undefined citations: absent" in counted["problems"]
    assert "undefined references: nowhere" in counted["problems"]
    assert (target / paper.PDF).read_bytes().startswith(b"%PDF")
    if shutil.which("gs"):
        assert (target / paper.page_name(1)).read_bytes().startswith(b"\x89PNG")
        assert counted["references_page"] == 1
    with zipfile.ZipFile(target / paper.SOURCE) as archive:
        assert archive.namelist() == ["paper.tex", "refs.bib", "sections/body.tex"]
    # Only the results stay; the build copy is gone and the lead's folder is untouched.
    assert not list(tmp_path.glob(".paper-*")) and not (tmp_path / "paper" / "paper.aux").exists()


@pytest.mark.skipif(not LATEX, reason="needs pdflatex and bibtex")
@pytest.mark.parametrize(
    "body,message",
    [
        (r"\nope", "Undefined control sequence"),
        (r"\includegraphics{missing}", "missing"),
        (r"\input{/etc/hostname}", "hostname"),
        (r"\def\x{\x}\x", "longer than"),
    ],
)
def test_a_paper_that_does_not_compile_says_why(tmp_path, monkeypatch, body, message):
    monkeypatch.setattr(paper, "COMPILE_SECONDS", 5)
    folder(tmp_path, **{"sections/body.tex": body})
    with pytest.raises(paper.PaperError, match=message):
        paper.build(tmp_path, "paper", "paper.tex", tmp_path / "out")


@pytest.mark.skipif(not LATEX, reason="needs pdflatex and bibtex")
def test_a_paper_cannot_run_commands(tmp_path):
    folder(tmp_path, **{"sections/body.tex": r"\immediate\write18{touch escaped} text"})
    paper.build(tmp_path, "paper", "paper.tex", tmp_path / "out")
    assert not list(tmp_path.rglob("escaped"))


def test_a_published_paper_is_the_one_official_version(runtime, monkeypatch, tmp_path):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    store = service.store
    identity = lead_action(service, run)
    calls = []
    monkeypatch.setattr(paper, "build", fake_build(calls))
    first = request()
    receipt = service.publish_paper(identity, first, tmp_path)
    assert receipt["versions"] == {"paper.tex": 1} and receipt["paper"]["pages"] == 2
    assert receipt["still_lacks_or_shows"] == ["only 1 works cited"]
    assert [name.rpartition("/")[2] for name in receipt["page_images"]] == ["page-1.png", "page-2.png"]
    # A replay adopts the receipt without compiling again.
    assert service.publish_paper(identity, first, tmp_path) == receipt and len(calls) == 1
    assert service.publish_paper(identity, request(), tmp_path)["versions"] == {"paper.tex": 2}

    for name in ("paper.tex", "references.bib"):
        with pytest.raises(Conflict, match="publish_paper"):
            tool(service, identity, "update_document", name=name, base_version=2, text="text only")
    with store.tx() as db:
        status = autopilot_policy.project_status(db, run["id"])
        assert "Paper: version 2, 2 pages (the reference list starts on page 2)" in status
        assert "Paper still lacks or shows: only 1 works cited" in status
        assert "counted by the tracker: 2 pages" in strategist.prompt(db, run["id"])

    view = Projections(store, autopilot=lambda: service).autopilot_view("test-project")
    assert view["paper"]["version"] == 2 and view["paper"]["compiled"] is True
    kinds = {}
    for item in view["downloads"]:
        assert "read" not in item and item["available"]
        kinds.setdefault(item["kind"], []).append(item)
    assert [p["page"] for p in kinds["page"]] == [1, 2] and kinds["page"][0]["media_type"] == "image/png"
    assert len(kinds["file"]) == len(kinds["source"]) == 1
    items = Projections(store, autopilot=lambda: service).autopilot_items("test-project")
    handoff = items[kinds["handoff"][0]["blob_id"]]["read"]()
    with zipfile.ZipFile(io.BytesIO(handoff)) as archive:
        assert {"paper/paper.tex", "paper/paper.pdf"} <= set(archive.namelist())
        assert "paper.tex" not in archive.namelist()


def test_a_failed_compilation_keeps_the_last_good_paper(runtime, monkeypatch, tmp_path):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    identity = lead_action(service, run)
    monkeypatch.setattr(paper, "build", fake_build([]))
    service.publish_paper(identity, request(), tmp_path)

    def broken(worktree, name, main, target):
        target.mkdir()
        raise paper.PaperError("LaTeX errors:\n- ./paper.tex:7: Undefined control sequence.")

    monkeypatch.setattr(paper, "build", broken)
    failed = request()
    with pytest.raises(ValueError, match="paper.tex:7"):
        service.publish_paper(identity, failed, tmp_path)
    assert service.document(run["id"], "paper.tex")["version"] == 1
    assert not (service.config.state_dir / "papers" / failed["request_id"]).exists()
    # The corrected folder may reuse the refused request.
    monkeypatch.setattr(paper, "build", fake_build([]))
    assert service.publish_paper(identity, failed, tmp_path)["versions"] == {"paper.tex": 2}


def test_a_text_only_draft_is_marked_as_never_compiled(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    with service.store.tx() as db:
        db.execute(
            "INSERT INTO autopilot_documents VALUES(?,'paper.tex',1,'r','lead',NULL,1,'Draft TODO','[]',?)",
            (run["id"], strategist.clock.now()),
        )
        status = autopilot_policy.project_status(db, run["id"])
    assert "never compiled by the tracker, publish its folder with publish_paper" in status
    assert "no figures; only 0 works cited; 1 TODO marks" in status
    assert service.view("test-project")["paper"]["compiled"] is False


def test_the_ledger_stays_short_enough_to_be_read(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    identity = lead_action(service, run)
    limit = autopilot_policy.MAX_LEDGER
    with pytest.raises(Conflict, match="rewrite it as the current state"):
        tool(service, identity, "update_document", name="ledger", base_version=0, text="x" * (limit + 1))
    tool(service, identity, "update_document", name="ledger", base_version=0, text="x" * limit)
    with service.store.tx() as db:
        assert "over the limit" not in autopilot_policy.lead_context(db, run["id"])[0]
        # A ledger saved before the limit stays readable and is asked to be rewritten.
        db.execute("UPDATE autopilot_documents SET content=? WHERE name='ledger'", ("y" * 195000,))
        assert "has 195000 characters, over the limit" in autopilot_policy.lead_context(db, run["id"])[0]
    tool(service, identity, "update_document", name="ledger", base_version=1, text="Current state.")
    old = tool(service, identity, "project_status", document="ledger", version=1)
    assert len(old["document"]["content"]) == 195000


@pytest.mark.skipif(not LATEX, reason="needs pdflatex and bibtex")
def test_a_missing_bibliography_style_is_named(tmp_path):
    folder(tmp_path, **{"paper.tex": MAIN.replace("{plain}", "{absentstyle}")})
    with pytest.raises(paper.PaperError, match="absentstyle") as caught:
        paper.build(tmp_path, "paper", "paper.tex", tmp_path / "out")
    assert "function calls" not in str(caught.value)


@pytest.mark.asyncio
async def test_the_lead_publishes_through_its_controller(runtime, monkeypatch, tmp_path):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    workflow = runtime[3]
    lead_action(service, run)
    calls = []
    monkeypatch.setattr(paper, "build", fake_build(calls))
    monkeypatch.setattr(workflow.workspaces, "branch_checkout", lambda eid: str(tmp_path / eid))
    receipt = await workflow.controller.call(lead, "publish_paper", request(folder="draft"))
    assert receipt["versions"] == {"paper.tex": 1}
    assert calls == [(str(tmp_path / lead), "draft", "paper.tex")]
