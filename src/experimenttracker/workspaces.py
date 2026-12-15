"""Executor-owned isolated checkouts, with an intent before Git changes state."""

import base64
import json
import os
import stat
import subprocess
import threading
from pathlib import Path
from uuid import uuid4

from . import agent_conventions, clock
from .projects import ProjectUnavailable
from .store import encode

LIMIT = 32 * 1024 * 1024
EXCLUDED = {
    ".git",
    ".experimenttracker",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".cache",
    ".pytest_cache",
    ".runtime",
    ".local",
    ".codex",
    ".aws",
    ".ssh",
    ".env",
    ".env.local",
    ".env.production",
}


class WorkspaceUnavailable(ProjectUnavailable):
    pass


_BRANCH_FIELDS = ("repo", "branch", "worktree", "base_commit", "head_commit")


def _branch_identity(row):
    return {field: row[field] for field in _BRANCH_FIELDS}


def _branch_lock(eid):
    """The exact worktree lock reason for one experiment's named branch."""
    return "experimenttracker:" + eid


def git(folder, *args, allow=(0,)):
    """Run Git in ``folder`` and return stdout; an exit status in ``allow`` is not an error.

    Stderr is never returned or logged (it can hold private remote values), but the
    failing subcommand and the kind of failure are named so a timeout is diagnosable.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1")
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(folder), *args],
            env=env,
            capture_output=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise WorkspaceUnavailable(
            f"The local Git operation timed out (git {_subcommand(args)}, 60 s); nothing after it "
            "ran. Retry once the filesystem responds; inspect the saved workspace intent if one was saved"
        ) from None
    except OSError as exc:
        raise WorkspaceUnavailable(
            f"The local Git operation could not start (git {_subcommand(args)}: "
            f"{exc.strerror or type(exc).__name__}); inspect the saved workspace intent before retrying"
        ) from None
    if result.returncode not in allow:
        # Git stderr can contain private remote/configuration values.
        raise WorkspaceUnavailable(
            f"Git could not establish the isolated checkout (git {_subcommand(args)} exited "
            f"{result.returncode}); inspect its saved workspace intent"
        )
    return result.stdout if result.returncode == 0 else b""


def _subcommand(args):
    """The Git subcommand name only: never paths, refs, messages or other arguments."""
    for arg in args:
        if arg == "-c":
            continue
        if not arg.startswith("-") and "=" not in arg:
            return arg
    return "?"


def safe_name(name):
    path = Path(name)
    if path.is_absolute() or not path.parts or any(part in ("..", *EXCLUDED) for part in path.parts):
        return False
    return True


def capture(source):
    try:
        toplevel = Path(git(source, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        head = git(source, "rev-parse", "HEAD").decode().strip()
    except WorkspaceUnavailable:
        raise WorkspaceUnavailable(
            "This imported project needs a Git repository with an initial commit for parallel worktree "
            "implementation. Initialize Git in the project folder and commit its source, or wait for its active runs to finish."
        ) from None
    if toplevel != source:
        raise WorkspaceUnavailable(
            "Worktree isolation requires the selected folder to be a Git repository root"
        )
    entries = git(source, "ls-files", "--stage", "-z").split(b"\0")
    for entry in filter(None, entries):
        metadata, _ = entry.split(b"\t", 1)
        if metadata.split()[0] in (b"120000", b"160000"):
            raise WorkspaceUnavailable(
                "Automatic worktrees require regular source files; resolve tracked symlinks/submodules first"
            )
    names = git(source, "diff", "--name-only", "HEAD", "-z").decode().split("\0")
    names += git(source, "ls-files", "--others", "--exclude-standard", "-z").decode().split("\0")
    tracked = set(filter(None, git(source, "ls-tree", "-r", "--name-only", "-z", head).decode().split("\0")))
    if any(not safe_name(name) for name in tracked):
        raise WorkspaceUnavailable(
            "Tracked credentials/runtime folders cannot enter an isolated checkout; keep them out of Git"
        )
    # The saved commit already owns clean tracked files. Only outstanding edits
    # need durable bytes; large committed research assets need no SQLite copy.
    files, external, size = {}, [], 0
    for name in sorted(set(filter(None, names))):
        if not safe_name(name):
            continue
        path = source / name
        if any(parent.is_symlink() for parent in [path, *path.parents] if parent != source):
            raise WorkspaceUnavailable("Source symlinks cannot be copied into a writable isolated checkout")
        if not path.exists():
            files[name] = None
            continue
        info = path.stat()
        if path.is_dir() and (path / ".git").exists():
            # Git reports an untracked embedded repository as a directory. Its
            # code remains explicit read-only input; never copy Git metadata or
            # silently give the agent write access to its original checkout.
            if Path(git(path, "rev-parse", "--show-toplevel").decode().strip()).resolve() != path:
                raise WorkspaceUnavailable("An embedded repository has an invalid source identity")
            external.append(name.rstrip("/"))
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT - size:
            raise WorkspaceUnavailable(
                "The source baseline exceeds the 32 MiB isolation limit or includes a special file"
            )
        content = path.read_bytes()
        size += len(content)
        if size > LIMIT:
            raise WorkspaceUnavailable("The source baseline exceeds the 32 MiB isolation limit")
        files[name] = {"bytes": base64.b64encode(content).decode(), "mode": stat.S_IMODE(info.st_mode)}
    for name, entry in files.items():
        path = source / name
        if entry is None:
            if path.exists():
                raise WorkspaceUnavailable("Project files changed while capturing their baseline")
        elif path.is_symlink() or path.read_bytes() != base64.b64decode(entry["bytes"]):
            raise WorkspaceUnavailable("Project files changed while capturing their baseline")
    current = git(source, "diff", "--name-only", "HEAD", "-z").decode().split("\0")
    current += git(source, "ls-files", "--others", "--exclude-standard", "-z").decode().split("\0")
    if {name.rstrip("/") for name in current if name and safe_name(name)} != set(files) | set(external):
        raise WorkspaceUnavailable("Project edits changed while capturing their baseline")
    # Never silently race a human edit/commit while capturing the baseline.
    if git(source, "rev-parse", "HEAD").decode().strip() != head:
        raise WorkspaceUnavailable(
            "Project HEAD changed while capturing the source baseline; try after edits settle"
        )
    return head, files, external


class Workspaces:
    def __init__(self, projects):
        self.projects, self.store = projects, projects.store
        # Commit intents whose caller is still running in this process. The executor
        # holds the single state-directory lock, so an intent absent here has no
        # caller left: Git alone then shows whether it committed.
        self._committing, self._committing_lock = set(), threading.Lock()

    def row(self, eid):
        return self.store.one("SELECT * FROM isolated_workspaces WHERE experiment_id=?", (eid,))

    @staticmethod
    def validate(row, expected_head=None, branch=None):
        target = Path(row["folder"])
        common = Path(row["common_dir"])
        if (
            common.is_symlink()
            or not common.is_dir()
            or (common.stat().st_dev, common.stat().st_ino) != (row["git_device"], row["git_inode"])
        ):
            raise WorkspaceUnavailable("The saved source Git repository identity changed")
        if target.is_symlink() or not target.is_dir():
            raise WorkspaceUnavailable("The saved isolated checkout is missing or replaced")
        if row["state"] == "ready" and (target.stat().st_dev, target.stat().st_ino) != (
            row["device"],
            row["inode"],
        ):
            raise WorkspaceUnavailable("The saved isolated checkout identity changed")
        entries = git(Path(row["source"]), "worktree", "list", "--porcelain").decode().split("\n\n")
        reason = "locked experimenttracker:" + row["experiment_id"]
        expected = "worktree " + str(target)
        if not any(expected in entry.splitlines() and reason in entry.splitlines() for entry in entries):
            raise WorkspaceUnavailable("The checkout does not match the exact saved Git worktree intent")
        actual_common = (target / git(target, "rev-parse", "--git-common-dir").decode().strip()).resolve()
        if actual_common != common:
            raise WorkspaceUnavailable("The isolated checkout belongs to a different Git repository")
        if branch is not None:
            attached = git(target, "rev-parse", "--abbrev-ref", "HEAD").decode().strip()
            if attached != branch:
                raise WorkspaceUnavailable("The adopted legacy checkout is not on its saved branch")
        if git(target, "rev-parse", "HEAD").decode().strip() != (expected_head or row["head"]):
            raise WorkspaceUnavailable(
                "The adopted legacy checkout HEAD differs from its saved branch"
                if branch is not None
                else "The isolated checkout HEAD differs from the saved baseline"
            )

    def checkout(self, eid):
        row, branch = self.row(eid), self.branch(eid)
        if row:
            if row["state"] != "ready":
                raise WorkspaceUnavailable("The saved workspace creation needs reconciliation")
            if branch and (branch["repo"], branch["worktree"]) == (row["source"], row["folder"]):
                return self.branch_checkout(eid)
            self.validate(row)
            return row["folder"]
        if branch:
            return self.branch_checkout(eid)
        workspace = self.projects.workspace(eid)
        return workspace["folder"] if workspace else None

    def branch(self, eid):
        return self.store.one("SELECT * FROM experiment_branches WHERE experiment_id=?", (eid,))

    def branch_checkout(self, eid):
        """The verified named-branch worktree; a missing, replaced or foreign one is refused."""
        from .engine import gitworkspace

        row = self.branch(eid)
        if not row:
            raise WorkspaceUnavailable("The saved experiment branch identity is missing")
        saved = self.row(eid)
        if saved and (saved["source"], saved["folder"]) == (row["repo"], row["worktree"]):
            # An adopted legacy checkout keeps its historical isolated row; verify only
            # the exact directory/common lock and the attached branch/head recorded since.
            self.validate(saved, expected_head=row["head_commit"], branch=row["branch"])
            return row["worktree"]
        return gitworkspace.verify(row["repo"], _branch_identity(row), lock=_branch_lock(eid))["worktree"]

    def saved_commit(self, eid):
        """The verified head of this experiment's saved branch, or None for other workspaces."""
        from .engine import gitworkspace

        row = self.branch(eid)
        if not row:
            return None
        return gitworkspace.verify(row["repo"], _branch_identity(row), lock=_branch_lock(eid))["head_commit"]

    def shared_runtime(self, eid, *, build=True):
        """The shared environment of an eligible named branch worktree, or None.

        Eligible means the worktree has dependency manifests or the project declares a
        fixed interpreter. Remote execution keeps its executor runtime, so it is never
        eligible. Without ``build`` the returned path may not exist yet; the prepare
        step publishes it before the agent turn uses it.
        """
        from .engine import envs

        exp = self.store.experiment(eid)
        if exp["contract"].get("execution", {}).get("context") == "jean-zay":
            return None
        row = self.branch(eid)
        if not row:
            return None
        project = self.store.projects.get(exp["contract"].get("project", {}).get("id", "test-project"))
        if not project:
            return None
        worktree = self.branch_checkout(eid)
        if not project.environment.python and envs.lock_hash(worktree) is None:
            return None
        return envs.env_for(project, worktree) if build else envs.runtime_for(project, worktree)

    def commit_branch(self, eid, message, *, adopt_agent_commits=False):
        """Commit the exact saved branch worktree and record its new head.

        Only the saved worktree is committed: a repair candidate's bytes/SHA never
        stand in for another branch tree. Repeating a request whose Git state already
        changed reconciles one matching child commit instead of failing silently.
        Agent-turn callers pass ``adopt_agent_commits``: an agent that committed on its
        own branch despite the conventions leaves linear commits on the saved head,
        which are adopted with the turn's remaining edits. Other callers, such as
        integration, refuse any commit the backend did not make.

        An unsettled intent that no caller in this process still holds (its Git step
        failed, or the executor restarted) is reconciled from Git: the same request
        commits under it, and another request's intent is recorded as abandoned
        when Git shows it never committed, so one failed commit cannot block the
        branch for good.
        """
        row = self.branch(eid)
        if not row:
            raise WorkspaceUnavailable("The saved experiment branch identity is missing")
        intent, pending, stale = self._commit_request(eid, row, message)
        try:
            if stale is not None:
                self._abandon(eid, row, stale)
            else:
                return self._commit_intent(eid, row, intent, pending, adopt_agent_commits)
        finally:
            self._release(intent["id"])
        return self.commit_branch(eid, message, adopt_agent_commits=adopt_agent_commits)

    def _commit_request(self, eid, row, message):
        """Save or find this request's intent and claim it for this caller."""
        stale, claimed = None, None
        try:
            with self.store.tx() as db:
                last = db.execute(
                    "SELECT kind,payload FROM events WHERE experiment_id=? "
                    "AND kind IN ('workspace_commit_intent','workspace_commit_settled') ORDER BY seq DESC LIMIT 1",
                    (eid,),
                ).fetchone()
                pending = last is not None and last["kind"] == "workspace_commit_intent"
                if pending:
                    intent = json.loads(last["payload"])
                    if intent["parent"] != row["head_commit"]:
                        raise WorkspaceUnavailable("An earlier workspace commit needs reconciliation")
                    if not self._claim(intent["id"]):
                        raise WorkspaceUnavailable("An earlier workspace commit is still running")
                    claimed = intent["id"]
                    if intent["message"] != message:
                        stale = intent
                else:
                    intent = {"parent": row["head_commit"], "message": message, "id": str(uuid4())}
                    self._claim(intent["id"])
                    claimed = intent["id"]
                    self.store.emit(db, eid, "workspace_commit_intent", intent)
        except BaseException:
            if claimed is not None:
                self._release(claimed)
            raise
        return intent, pending, stale

    def _claim(self, intent_id):
        with self._committing_lock:
            if intent_id in self._committing:
                return False
            self._committing.add(intent_id)
            return True

    def _release(self, intent_id):
        with self._committing_lock:
            self._committing.discard(intent_id)

    def _abandon(self, eid, row, intent):
        """Close another request's unsettled intent that Git proves never committed.

        Only called once no caller in this process holds the intent. A commit carrying
        its subject, or any other head, is left for inspection; it is never adopted for
        a different request.
        """
        from .engine import gitworkspace

        confirmed = gitworkspace.verify_commit(
            row["repo"],
            _branch_identity(row),
            f"{intent['message']} [et:{intent['id']}]",
            lock=_branch_lock(eid),
        )
        if confirmed["committed"] or confirmed["head_commit"] != row["head_commit"]:
            raise WorkspaceUnavailable("An earlier workspace commit needs reconciliation")
        with self.store.tx() as db:
            last = db.execute(
                "SELECT kind,payload FROM events WHERE experiment_id=? "
                "AND kind IN ('workspace_commit_intent','workspace_commit_settled') ORDER BY seq DESC LIMIT 1",
                (eid,),
            ).fetchone()
            if last["kind"] != "workspace_commit_intent" or json.loads(last["payload"])["id"] != intent["id"]:
                raise WorkspaceUnavailable("The saved workspace commit changed during reconciliation")
            self.store.emit(
                db,
                eid,
                "workspace_commit_settled",
                {"id": intent["id"], "commit": intent["parent"], "abandoned": True},
            )

    def _commit_intent(self, eid, row, intent, pending, adopt_agent_commits):
        from .engine import gitworkspace

        identity, message = _branch_identity(row), intent["message"]
        subject = f"{message} [et:{intent['id']}]"
        if pending:
            confirmed = gitworkspace.verify_commit(
                row["repo"],
                identity,
                subject,
                lock=_branch_lock(eid),
                adopt_agent_commits=adopt_agent_commits,
            )
            head, skipped = confirmed["head_commit"], []
            if not confirmed["committed"]:
                # No commit carries this request's subject and no caller still holds the
                # intent, so the earlier attempt never committed: committing is no replay.
                head, skipped = gitworkspace.commit(confirmed["worktree"], subject)
        else:
            confirmed = gitworkspace.verify(
                row["repo"], identity, lock=_branch_lock(eid), adopt_agent_commits=adopt_agent_commits
            )
            head, skipped = gitworkspace.commit(confirmed["worktree"], subject)
        with self.store.tx() as db:
            updated = db.execute(
                "UPDATE experiment_branches SET head_commit=?,updated_at=? WHERE experiment_id=? AND head_commit=?",
                (head, clock.now(), eid, row["head_commit"]),
            ).rowcount
            if updated != 1:
                raise WorkspaceUnavailable("The saved workspace head changed during commit")
            settled = {"id": intent["id"], "commit": head}
            if confirmed.get("agent_commits"):
                settled["agent_commits"] = confirmed["agent_commits"]
            self.store.emit(db, eid, "workspace_commit_settled", settled)
        return {
            "branch": row["branch"],
            "worktree": row["worktree"],
            "previous": row["head_commit"],
            "commit": head,
            "skipped": skipped,
            "agent_commits": confirmed.get("agent_commits", []),
        }

    def pin_job_commit(self, eid, intent_id, commit):
        """Pin one job's exact commit so later Git maintenance cannot drop it."""
        from .engine import gitworkspace

        row = self.branch(eid)
        if not row:
            raise WorkspaceUnavailable("The saved experiment branch identity is missing")
        identity = {**_branch_identity(row), "head_commit": commit}
        gitworkspace.verify(row["repo"], identity, lock=_branch_lock(eid))
        return gitworkspace.pin(row["repo"], commit, f"refs/et/jobs/{intent_id}")

    def job_pin(self, eid, intent_id):
        """The commit pinned for one job intent, or ``None``."""
        from .engine import gitworkspace

        row = self.branch(eid)
        if not row:
            return None
        return gitworkspace.pinned(row["repo"], f"refs/et/jobs/{intent_id}")

    def unpin_job_commit(self, eid, intent_id, commit):
        """Clear one job pin that still names ``commit``; callers prove nothing used it."""
        from .engine import gitworkspace

        row = self.branch(eid)
        if not row:
            raise WorkspaceUnavailable("The saved experiment branch identity is missing")
        gitworkspace.unpin(row["repo"], f"refs/et/jobs/{intent_id}", commit)

    def isolated(self, eid):
        """True when this experiment edits its own checkout instead of the project folder."""
        return bool(self.row(eid) or self.branch(eid))

    def record_branch(self, eid):
        """Plan and save the exact branch identity before Git changes state."""
        from .engine import gitworkspace

        workspace = self.projects.workspace(eid)
        if not workspace:
            raise WorkspaceUnavailable("Branch worktrees require a registered writable project")
        planned = gitworkspace.plan(workspace["folder"], eid)
        now = clock.now()
        with self.store.tx() as db:
            inserted = db.execute(
                "INSERT INTO experiment_branches(experiment_id,repo,branch,worktree,base_commit,head_commit,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,'active',?,?) ON CONFLICT(experiment_id) DO NOTHING",
                (eid, *(planned[field] for field in _BRANCH_FIELDS), now, now),
            ).rowcount
            if inserted:
                self.store.emit(
                    db,
                    eid,
                    "workspace_isolation_queued",
                    {"kind": "branch", "base_commit": planned["base_commit"]},
                )
                self.store.emit(db, eid, "workspace_creation_intent", {"kind": "branch"})
        return self.branch(eid)

    def ensure_branch(self, eid):
        """Create exactly the saved named branch once, then only verify it.

        Nothing is reset or adopted: a worktree created by an interrupted call is
        confirmed by its saved identity, and anything else raises for inspection.
        """
        from .engine import gitworkspace

        row = self.branch(eid) or self.record_branch(eid)
        identity = _branch_identity(row)
        ready = "SELECT 1 FROM events WHERE experiment_id=? AND kind='workspace_isolated'"
        if self.store.one(ready, (eid,)):
            return self.branch_checkout(eid)
        created = gitworkspace.create_planned(identity, lock=_branch_lock(eid))
        with self.store.tx() as db:
            if not db.execute(ready, (eid,)).fetchone():
                self.store.emit(
                    db, eid, "workspace_isolated", {"kind": "branch", "base_commit": row["base_commit"]}
                )
        return created["worktree"]

    def ensure(self, eid):
        row = self.row(eid)
        if row and row["state"] == "ready":
            self.validate(row)
            return
        if not row:
            workspace = self.projects.workspace(eid)
            if not workspace:
                raise WorkspaceUnavailable("Worktree isolation requires a registered writable project")
            source = Path(workspace["folder"])
            root = Path(workspace["root"])
            head, files, external = capture(source)
            common = (source / git(source, "rev-parse", "--git-common-dir").decode().strip()).resolve()
            git_info = common.stat()
            with self.store.tx() as db:
                db.execute(
                    "INSERT INTO isolated_workspaces(experiment_id,source,folder,head,baseline,common_dir,git_device,git_inode,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,'pending',?)",
                    (
                        eid,
                        str(source),
                        str(root / "checkout"),
                        head,
                        encode({"files": files, "read_only_repositories": external}),
                        str(common),
                        git_info.st_dev,
                        git_info.st_ino,
                        clock.now(),
                    ),
                )
                self.store.emit(
                    db, eid, "workspace_isolation_queued", {"kind": "worktree", "base_commit": head}
                )
            row = self.row(eid)
        target = Path(row["folder"])
        if row["state"] == "pending":
            if target.exists() or target.is_symlink():
                raise WorkspaceUnavailable(
                    "The intended checkout path is already occupied; no files were overwritten"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            with self.store.tx() as db:
                db.execute("UPDATE isolated_workspaces SET state='creating' WHERE experiment_id=?", (eid,))
                self.store.emit(db, eid, "workspace_creation_intent", {})
            git(
                Path(row["source"]),
                "worktree",
                "add",
                "--detach",
                "--lock",
                "--reason",
                "experimenttracker:" + eid,
                str(target),
                row["head"],
            )
        self.validate(self.row(eid))
        # A killed Git checkout may have registered its identity before writing
        # every committed file. Restore only this exact not-yet-dispatched target;
        # Git's index lock refuses concurrent checkout/reset work. Ready rows
        # return above, so agent edits are never reset.
        git(target, "reset", "--hard", row["head"])
        # Repeating an interrupted baseline overlay is deterministic. No agent
        # can dispatch until ready is committed; ready checkouts are never reset.
        baseline = json.loads(row["baseline"])
        files = baseline["files"] if "read_only_repositories" in baseline else baseline
        for name, entry in files.items():
            path = target / name
            if not safe_name(name) or any(
                part.is_symlink() for part in [path, *path.parents] if part != target
            ):
                raise WorkspaceUnavailable("The saved baseline path is unsafe")
            if entry is None:
                path.unlink(missing_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(entry["bytes"], validate=True))
            path.chmod(entry["mode"])
        info = target.stat()
        with self.store.tx() as db:
            db.execute(
                "UPDATE isolated_workspaces SET state='ready',device=?,inode=? WHERE experiment_id=?",
                (info.st_dev, info.st_ino, eid),
            )
            self.store.emit(db, eid, "workspace_isolated", {"kind": "worktree", "base_commit": row["head"]})


def git_available(folder):
    if not folder:
        return False
    try:
        return Path(git(folder, "rev-parse", "--show-toplevel").decode().strip()).resolve() == Path(
            folder
        ).resolve() and bool(git(folder, "rev-parse", "HEAD").strip())
    except (WorkspaceUnavailable, OSError, subprocess.TimeoutExpired):
        return False


def initialize_project(folder):
    """Only called for an exact tracker-created folder identity, never imports."""
    ignore = folder / ".gitignore"
    content = ".experimenttracker/\n.venv/\n.local/\n.env*\n__pycache__/\n.pytest_cache/\n.experimenttracker-project.json\n"
    if ignore.exists() and (ignore.is_symlink() or ignore.read_text() != content):
        raise WorkspaceUnavailable(
            "New project initialization found a different .gitignore; no files were overwritten"
        )
    ignore.write_text(content)
    if git_available(folder):
        return
    agents = folder / "AGENTS.md"
    template = agent_conventions.project_agents_template()
    try:
        with agents.open("x") as stream:
            stream.write(template)
    except FileExistsError:
        pass
    starter = not agents.is_symlink() and agents.is_file() and agents.read_bytes() == template.encode()
    git(folder, "init", "--initial-branch=main")
    git(folder, "add", "--", ".gitignore", *(("AGENTS.md",) if starter else ()))
    git(
        folder,
        "-c",
        "user.name=ExperimentTracker",
        "-c",
        "user.email=experimenttracker@localhost",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "Initialize ExperimentTracker project",
    )
