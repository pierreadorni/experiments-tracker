"""Named experiment branches, bounded commits and durable job source exports (T3.1).

The module owns repository-local Git state only. Callers save the identity returned by
``plan`` in ``experiment_branches`` and pass it to ``create_planned``, so the branch,
base commit and path are fixed before Git changes state. Nothing here dispatches work
or writes project registrations.
"""

import os
import re
import shutil
import stat
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from .. import clock
from ..workspaces import WorkspaceUnavailable, git, safe_name

BRANCH_PREFIX = "exp/"
WORKTREES = ".worktrees"
PIN_PREFIX = "refs/et/"
AUTHOR = "ExperimentTracker Agent"
EMAIL = "experimenttracker@localhost"
# Backend commits end their subject with the request token they were made for.
_BACKEND_SUBJECT = re.compile(r"\[et:[^\]]*\]\s*\Z")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_REF_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _root(folder):
    """The exact repository working-tree root, never a subdirectory."""
    path = Path(folder)
    if path.is_symlink() or not path.is_dir():
        raise WorkspaceUnavailable("The Git repository is missing or its identity changed")
    try:
        top = Path(git(path, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    except WorkspaceUnavailable:
        raise WorkspaceUnavailable("The selected folder is not a Git repository") from None
    if top != path.resolve():
        raise WorkspaceUnavailable("Branch worktrees require the project's Git repository root")
    return top


def _main_checkout(repo):
    root = _root(repo)
    git_dir = Path(git(root, "rev-parse", "--absolute-git-dir").decode().strip()).resolve()
    common = Path(git(root, "rev-parse", "--git-common-dir").decode().strip())
    common = (root / common if not common.is_absolute() else common).resolve()
    if git_dir != common:
        raise WorkspaceUnavailable("Branch worktrees require the project's main checkout")
    return root


def _commit(repo, value):
    if not isinstance(value, str) or not value or value.startswith("-"):
        raise WorkspaceUnavailable("A commit identity is required")
    try:
        return git(repo, "rev-parse", "--verify", "--end-of-options", f"{value}^{{commit}}").decode().strip()
    except WorkspaceUnavailable:
        raise WorkspaceUnavailable("The requested commit is not available in the repository") from None


def _ref_commit(repo, ref):
    """The object one exact full ref names, or ``None`` when that ref is absent.

    Reads only this ref: ``for-each-ref`` scans every ref under the prefix, which took
    minutes with hundreds of loose job pins on a network filesystem. ``--quiet`` makes
    an absent ref exit 1 (a real failure stays an error), and the symbolic full name
    must equal ``ref`` so Git's name guessing can never answer for another ref.
    """
    name = git(repo, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", ref, allow=(0, 1))
    if name.decode().strip() != ref:
        return None
    commit = git(repo, "rev-parse", "--verify", "--quiet", ref, allow=(0, 1)).decode().strip()
    return commit or None


def _worktrees(repo):
    """Registered worktrees by real path, each with its branch and lock reason."""
    result, path, branch, lock = {}, None, None, None
    for field in git(repo, "worktree", "list", "--porcelain", "-z").decode().split("\0"):
        if not field:
            if path is not None:
                result[Path(os.path.realpath(path))] = (branch, lock)
            path, branch, lock = None, None, None
        elif field.startswith("worktree "):
            path = field[len("worktree ") :]
        elif field.startswith("branch "):
            branch = field[len("branch ") :]
        elif field == "locked":
            lock = ""
        elif field.startswith("locked "):
            lock = field[len("locked ") :]
    if path is not None:
        result[Path(os.path.realpath(path))] = (branch, lock)
    return result


def _at(repo, target):
    return _worktrees(repo).get(Path(os.path.realpath(target)), (None, None))


def _branch_at(repo, target):
    return _at(repo, target)[0]


def _today():
    return datetime.fromtimestamp(clock.now(), UTC).strftime("%Y%m%d")


def _exclude_worktrees(repo):
    path = Path(git(repo, "rev-parse", "--git-path", "info/exclude").decode().strip())
    path = path if path.is_absolute() else repo / path
    if path.is_symlink():
        raise WorkspaceUnavailable("The repository exclude file is a symlink; no Git state was changed")
    path.parent.mkdir(parents=True, exist_ok=True)
    content = path.read_text() if path.exists() else ""
    line = f"/{WORKTREES}/"
    if line in content.splitlines():
        return
    with path.open("a") as handle:
        if content and not content.endswith("\n"):
            handle.write("\n")
        handle.write(line + "\n")


def plan(repo, slug, base="main"):
    """Return the validated identity to save before creating, without changing Git state."""
    root = _main_checkout(repo)
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        raise WorkspaceUnavailable("Experiment slugs must be one safe path component")
    base_commit = _commit(root, base)
    return {
        "repo": str(root),
        "branch": f"{BRANCH_PREFIX}{_today()}-{slug}",
        "worktree": str(root / WORKTREES / slug),
        "base_commit": base_commit,
        "head_commit": base_commit,
    }


def branch_eligible(folder, base="main"):
    """True when ``folder`` is a main checkout that has the base branch to start from."""
    try:
        return bool(_commit(_main_checkout(folder), base))
    except WorkspaceUnavailable:
        return False


def _identity(root, identity):
    try:
        branch = identity["branch"]
        worktree = Path(identity["worktree"])
        base_commit = identity["base_commit"]
    except (KeyError, TypeError):
        raise WorkspaceUnavailable("A saved experiment branch identity is required") from None
    named = (
        re.fullmatch(re.escape(BRANCH_PREFIX) + r"(\d{8})-(.+)", branch) if isinstance(branch, str) else None
    )
    if (
        not named
        or not _SLUG.fullmatch(worktree.name)
        or named.group(2) != worktree.name
        or worktree.parent != root / WORKTREES
        or identity.get("repo") not in (None, str(root))
    ):
        raise WorkspaceUnavailable("The saved experiment branch identity is not safe")
    return branch, worktree, base_commit


def agent_commits(worktree, saved, head):
    """The commits an agent added on top of ``saved`` up to ``head``, oldest first.

    ``None`` unless ``saved`` is an ancestor of ``head`` along a linear history in which
    no commit carries this backend's author or a backend request subject: rewritten or
    merged history, and anything resembling a backend commit, are never adopted as
    agent work.
    """
    if not saved or saved == head:
        return None
    try:
        git(worktree, "merge-base", "--is-ancestor", saved, head)
    except WorkspaceUnavailable:
        return None
    if git(worktree, "rev-list", "--merges", f"{saved}..{head}").strip():
        return None
    rows = git(worktree, "log", "--reverse", "--format=%H%x00%an <%ae>%x00%s", f"{saved}..{head}")
    commits = [row.split("\0") for row in rows.decode().splitlines()]
    if not commits or any(
        author == f"{AUTHOR} <{EMAIL}>" or _BACKEND_SUBJECT.search(subject) for _, author, subject in commits
    ):
        return None
    return [sha for sha, _, _ in commits]


def verify(repo, identity, lock=None, adopt_agent_commits=False):
    """Confirm a saved identity names the exact branch and worktree; never reset.

    Only with ``adopt_agent_commits`` does a head that an agent advanced by linear
    commits on the exact branch pass; the result lists them under ``agent_commits``.
    Any other head is refused.
    """
    root = _main_checkout(repo)
    branch, worktree, base_commit = _identity(root, identity)
    if _branch_at(root, worktree) != f"refs/heads/{branch}":
        raise WorkspaceUnavailable("The exact experiment branch worktree is missing")
    if worktree.is_symlink() or not worktree.is_dir():
        raise WorkspaceUnavailable("The saved experiment worktree is missing or replaced")
    if lock is not None and _at(root, worktree)[1] != lock:
        raise WorkspaceUnavailable("The exact experiment worktree lock identity changed")
    _commit(root, base_commit)
    head = git(worktree, "rev-parse", "HEAD").decode().strip()
    saved = identity.get("head_commit")
    adopted = agent_commits(worktree, saved, head) if adopt_agent_commits else None
    if saved not in (None, head) and adopted is None:
        raise WorkspaceUnavailable("The experiment worktree HEAD is not its saved commit")
    if not adopt_agent_commits:
        return {**identity, "head_commit": head}
    return {**identity, "head_commit": head, "agent_commits": adopted or []}


def verify_commit(repo, identity, message, lock=None, adopt_agent_commits=False):
    """Confirm the exact saved worktree before committing its next head.

    A backend commit can change Git state and then lose its reply. Repeating the
    exact request adopts one child commit whose parent is the saved head, whose
    subject is exactly this request's message and whose author is this backend;
    any other difference is refused. The caller must not commit further edits after
    an adoption, which ``committed`` reports. With ``adopt_agent_commits``, linear
    agent commits on the exact branch (see ``agent_commits``) are also accepted:
    beneath that backend commit (``committed``), or as the head when the backend
    never committed, in which case the caller commits the request on top of them.
    """
    if not isinstance(message, str) or not message or message != message.strip() or "\n" in message:
        raise WorkspaceUnavailable("A single-line commit intent is required")
    root = _main_checkout(repo)
    branch, worktree, base_commit = _identity(root, identity)
    if _branch_at(root, worktree) != f"refs/heads/{branch}":
        raise WorkspaceUnavailable("The exact experiment branch worktree is missing")
    if worktree.is_symlink() or not worktree.is_dir():
        raise WorkspaceUnavailable("The saved experiment worktree is missing or replaced")
    if lock is not None and _at(root, worktree)[1] != lock:
        raise WorkspaceUnavailable("The exact experiment worktree lock identity changed")
    _commit(root, base_commit)
    head = git(worktree, "rev-parse", "HEAD").decode().strip()
    saved = identity.get("head_commit")
    if saved in (None, head):
        return {**identity, "head_commit": head, "committed": False, "agent_commits": []}
    try:
        parent = git(worktree, "rev-parse", "--verify", f"{head}^").decode().strip()
    except WorkspaceUnavailable:
        parent = None
    subject = git(worktree, "log", "-1", "--format=%s", head).decode().strip()
    author = git(worktree, "log", "-1", "--format=%an <%ae>", head).decode().strip()
    if subject == message and author == f"{AUTHOR} <{EMAIL}>":
        adopted = agent_commits(worktree, saved, parent) if adopt_agent_commits and parent != saved else []
        if parent == saved or adopted:
            return {**identity, "head_commit": head, "committed": True, "agent_commits": adopted}
    elif adopt_agent_commits:
        adopted = agent_commits(worktree, saved, head)
        if adopted:
            return {**identity, "head_commit": head, "committed": False, "agent_commits": adopted}
    raise WorkspaceUnavailable("The experiment worktree HEAD is not its saved commit")


def create_planned(identity, lock=None):
    """Create exactly the identity its caller saved before Git changed state.

    Repeating the call for the same identity only confirms the exact branch worktree,
    so a lost creation response reconciles instead of planning another branch. Another
    branch, an occupied path or a foreign worktree is refused, never adopted or reset.
    """
    try:
        root = _main_checkout(identity["repo"])
    except (KeyError, TypeError):
        raise WorkspaceUnavailable("A saved experiment branch identity is required") from None
    branch, worktree, base_commit = _identity(root, identity)
    if identity.get("head_commit") not in (None, base_commit):
        raise WorkspaceUnavailable("A new experiment branch starts at its saved base commit")
    registered_branch = _branch_at(root, worktree)
    if registered_branch == f"refs/heads/{branch}":
        return verify(root, identity, lock=lock)
    if registered_branch is not None:
        raise WorkspaceUnavailable("The saved experiment worktree path belongs to another branch")
    if _ref_commit(root, f"refs/heads/{branch}"):
        raise WorkspaceUnavailable("The saved experiment branch already exists without its worktree")
    parent = root / WORKTREES
    if worktree.exists() or worktree.is_symlink():
        raise WorkspaceUnavailable("The intended experiment worktree path is already occupied")
    if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
        raise WorkspaceUnavailable("The experiment worktree parent is not a safe directory")
    _exclude_worktrees(root)
    parent.mkdir(parents=True, exist_ok=True)
    locked = ["--lock", "--reason", lock] if lock else []
    git(root, "worktree", "add", *locked, "-b", branch, str(worktree), base_commit)
    if _branch_at(root, worktree) != f"refs/heads/{branch}":
        raise WorkspaceUnavailable("Git did not register the exact experiment branch worktree")
    head = git(worktree, "rev-parse", "HEAD").decode().strip()
    if head != base_commit:
        raise WorkspaceUnavailable("The new experiment worktree does not start at the requested base")
    return verify(root, {**identity, "head_commit": head}, lock=lock)


def create(repo, slug, base="main"):
    """Create ``exp/<date>-<slug>`` at ``<repo>/.worktrees/<slug>`` from ``base``.

    Returns the identity. Existing branches or worktree paths are never adopted or
    overwritten; a durable caller saves ``plan`` output and uses ``create_planned``.
    """
    identity = plan(repo, slug, base)
    root = Path(identity["repo"])
    if (
        _ref_commit(root, f"refs/heads/{identity['branch']}")
        or _branch_at(root, Path(identity["worktree"])) is not None
    ):
        raise WorkspaceUnavailable("The named experiment branch or worktree already exists")
    return create_planned(identity)


def _allowed(folder, name, limit):
    path = folder / name
    return safe_name(name) and not path.is_symlink() and path.is_file() and path.stat().st_size <= limit


def _untracked(folder, limit):
    names = git(folder, "ls-files", "--others", "--exclude-standard", "-z").decode().split("\0")
    safe, skipped = [], []
    for name in filter(None, names):
        (safe if _allowed(folder, name, limit) else skipped).append(name)
    return safe, skipped


def _add(folder, names):
    for start in range(0, len(names), 500):
        git(folder, "--literal-pathspecs", "add", "--", *names[start : start + 500])


def commit(worktree, message, max_untracked_mb=5):
    """Commit tracked edits and safe untracked files; return ``(head_sha, skipped)``.

    Untracked files are staged individually, so oversized files and excluded/sensitive
    paths stay untracked and are listed in ``skipped``. Tracked edits are always kept.
    """
    folder = _root(worktree)
    if not isinstance(message, str) or not message.strip():
        raise WorkspaceUnavailable("A commit message is required")
    if not isinstance(max_untracked_mb, (int, float)) or max_untracked_mb < 0:
        raise WorkspaceUnavailable("The untracked file limit must be a non-negative size in MiB")
    limit = max_untracked_mb * 1024 * 1024
    staged = git(folder, "diff", "--cached", "--no-renames", "--diff-filter=A", "--name-only", "-z")
    if any(not _allowed(folder, name, limit) for name in filter(None, staged.decode().split("\0"))):
        raise WorkspaceUnavailable("The index already contains a new file outside the commit boundary")
    safe, skipped = _untracked(folder, limit)
    git(folder, "--literal-pathspecs", "add", "-u")
    if safe:
        _add(folder, safe)
    if not any(git(folder, "diff", "--cached", "--name-only", "-z").decode().split("\0")):
        return git(folder, "rev-parse", "HEAD").decode().strip(), skipped
    git(
        folder,
        "-c",
        f"user.name={AUTHOR}",
        "-c",
        f"user.email={EMAIL}",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-verify",
        "-m",
        message,
    )
    return git(folder, "rev-parse", "HEAD").decode().strip(), skipped


def _extract(archive, destination, max_source_bytes=None):
    total = 0
    with tarfile.open(archive) as bundle:
        for member in bundle:
            parts = PurePosixPath(member.name).parts
            if not parts or member.name.startswith("/") or any(part in ("", ".", "..") for part in parts):
                raise WorkspaceUnavailable("The Git archive contains an unsafe path")
            path = destination.joinpath(*parts)
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
                path.chmod(stat.S_IMODE(member.mode) & 0o777)
            elif member.isreg():
                total += member.size
                if max_source_bytes is not None and total > max_source_bytes:
                    raise WorkspaceUnavailable("The Git archive source exceeds its size limit")
                path.parent.mkdir(parents=True, exist_ok=True)
                source = bundle.extractfile(member)
                if source is None:
                    raise WorkspaceUnavailable("The Git archive contains an unreadable file")
                with source, path.open("wb") as handle:
                    shutil.copyfileobj(source, handle)
                path.chmod(stat.S_IMODE(member.mode) & 0o777)
            else:
                raise WorkspaceUnavailable("The Git archive contains a link or special file")


def export(repo, sha, target, *, max_archive_bytes=None, max_source_bytes=None):
    """Extract exactly ``sha`` into an empty or absent local directory and return it.

    Optional archive/source limits bound remote source exports. Extraction happens in
    a sibling staging directory and is renamed into place only after validation.
    """
    root = _root(repo)
    commit_sha = _commit(root, sha)
    destination = Path(target).absolute()
    if destination.is_symlink():
        raise WorkspaceUnavailable("The export target cannot be a symlink")
    if destination.exists():
        if not destination.is_dir() or any(destination.iterdir()):
            raise WorkspaceUnavailable("The export target is already occupied; no files were overwritten")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=destination.parent) as staging:
        archive = Path(staging) / "source.tar"
        tree = Path(staging) / "tree"
        git(root, "archive", "--format=tar", "--output", str(archive), commit_sha)
        if max_archive_bytes is not None and archive.stat().st_size > max_archive_bytes:
            raise WorkspaceUnavailable("The Git archive exceeds its size limit")
        tree.mkdir()
        _extract(archive, tree, max_source_bytes=max_source_bytes)
        os.replace(tree, destination)
    return destination


def _pin_ref(ref):
    if not isinstance(ref, str) or not ref.startswith(PIN_PREFIX):
        raise WorkspaceUnavailable("Pinned commits must use a refs/et/ ref")
    parts = ref.split("/")
    if (
        len(parts) < 3
        or any(not _REF_COMPONENT.fullmatch(part) for part in parts)
        or any(part.endswith(".lock") for part in parts)
        or ".." in ref
        or "@{" in ref
    ):
        raise WorkspaceUnavailable("The pin ref is not a safe refs/et/ name")
    return ref


def pinned(repo, ref):
    """Return the commit a ``refs/et/`` pin names, or ``None`` when it is absent."""
    return _ref_commit(_root(repo), _pin_ref(ref))


def unpin(repo, ref, sha):
    """Delete a ``refs/et/`` pin only while it still names exactly ``sha``."""
    root = _root(repo)
    _pin_ref(ref)
    if _ref_commit(root, ref) != sha:
        raise WorkspaceUnavailable("The pin ref changed before it could be cleared")
    git(root, "update-ref", "-m", "clear unsaved job pin", "-d", ref, sha)


def pin(repo, sha, ref):
    """Keep ``sha`` reachable under a ``refs/et/`` ref and return that ref.

    Repeating a pin for the same commit is a no-op; an existing ref for another commit
    is a conflict, never a silent overwrite.
    """
    root = _root(repo)
    commit_sha = _commit(root, sha)
    _pin_ref(ref)
    current = _ref_commit(root, ref)
    if current == commit_sha:
        return ref
    if current:
        raise WorkspaceUnavailable("The pin ref already names a different commit")
    git(root, "update-ref", "-m", "pin experiment commit", ref, commit_sha, "")
    return ref
