"""Bounded local preparation of an approved research job source."""

import hashlib
import json
import os
import shlex
import shutil
import stat
from pathlib import Path
from uuid import uuid4

from pydantic import Field

from ..config import StrictModel
from ..engine import gitworkspace
from ..workspaces import WorkspaceUnavailable
from . import job_dependencies
from .admission import MAX_INPUT_BYTES, preflight
from .job_intent import PreparedJob


def stage_registered_inputs(workflow, experiment_id, request, root):
    """Copy admitted inputs and return their exact saved receipt identities."""
    inputs = {}
    if not request.inputs:
        return inputs
    input_root = root / "inputs"
    input_root.mkdir(mode=0o700)
    for input_id in request.inputs:
        receipt = workflow.store.one(
            "SELECT payload FROM events WHERE kind='research_result_registered' "
            "AND json_extract(payload,'$.request_id')=? AND experiment_id=? LIMIT 1",
            (str(input_id), experiment_id),
        )
        if receipt is None:
            raise ValueError("registered-result input receipt disappeared during preparation")
        item = json.loads(receipt["payload"])
        artifact = workflow.store.one(
            "SELECT size,sha256 FROM artifacts WHERE id=? AND experiment_id=?",
            (item["artifact_id"], experiment_id),
        )
        if artifact is None or item.get("name") != f"result-{input_id}.json":
            raise ValueError("registered-result artifact identity is invalid")
        base_root = Path(workflow.projects.base_root(experiment_id))
        source_result = base_root / item["name"]
        try:
            if source_result.resolve(strict=True).parent != base_root.resolve(strict=True):
                raise ValueError("registered-result artifact is outside its root")
            if not stat.S_ISREG(source_result.lstat().st_mode):
                raise ValueError("registered-result artifact must be a regular file")
            descriptor = os.open(source_result, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise ValueError("registered-result artifact is missing or not a regular file") from exc
        with os.fdopen(descriptor, "rb") as src:
            if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                raise ValueError("registered-result artifact must be a regular file")
            data = src.read(MAX_INPUT_BYTES + 1)
        if (
            len(data) != artifact["size"]
            or len(data) > MAX_INPUT_BYTES
            or hashlib.sha256(data).hexdigest() != artifact["sha256"]
        ):
            raise ValueError("registered immutable result changed")
        target = input_root / f"{input_id}.json"
        with target.open("xb") as dst:
            dst.write(data)
        target.chmod(0o444)
        inputs[str(input_id)] = str(target)
    return inputs


def verify_staged_inputs(workflow, experiment_id, request, root):
    """Recheck staged bytes against the current receipt before remote transport."""
    expected = {}
    for input_id in request.inputs:
        receipt = workflow.store.one(
            "SELECT payload FROM events WHERE kind='research_result_registered' "
            "AND json_extract(payload,'$.request_id')=? AND experiment_id=? LIMIT 1",
            (str(input_id), experiment_id),
        )
        if receipt is None:
            raise ValueError("registered-result input receipt disappeared during staging")
        item = json.loads(receipt["payload"])
        artifact = workflow.store.one(
            "SELECT size,sha256 FROM artifacts WHERE id=?", (item.get("artifact_id"),)
        )
        if (
            artifact is None
            or item.get("name") != f"result-{input_id}.json"
            or item.get("size") != artifact["size"]
            or item.get("sha256") != artifact["sha256"]
        ):
            raise ValueError("registered-result artifact identity is invalid")
        path = root / "inputs" / f"{input_id}.json"
        try:
            data = read_staged_input(path)
        except OSError as exc:
            raise ValueError("registered-result staged input is missing") from exc
        if len(data) != artifact["size"] or hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ValueError("registered-result staged input changed")
        expected[str(input_id)] = {"size": artifact["size"], "sha256": artifact["sha256"]}
    return expected


def read_staged_input(path):
    """Read bounded bytes without following a link or blocking on a FIFO."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("registered-result staged input is not a regular file")
        return stream.read(MAX_INPUT_BYTES + 1)


class PreparedSource(StrictModel):
    prepared: PreparedJob
    root: Path
    source: Path
    script: Path
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    execution: dict | None = None


# Top-level entries prepare() creates; anything else means the root was used.
_PREPARED_ENTRIES = frozenset({"source", "job.sh", "inputs"})


def _saved_intent_evidence(db, experiment_id, intent, root):
    """Any durable trace that this intent was saved, staged or sent."""
    transfers = [
        hashlib.sha256(f"{experiment_id}:{intent}:{suffix}".encode()).hexdigest()
        for suffix in ("c4-source", "c4-result")
    ]
    checks = (
        ("SELECT 1 FROM jobs WHERE intent_id=?", (intent,)),
        ("SELECT 1 FROM stages WHERE id=?", ("research-" + intent,)),
        ("SELECT 1 FROM events WHERE json_extract(payload,'$.intent_id')=? LIMIT 1", (intent,)),
        (
            "SELECT 1 FROM execution_transfers WHERE id IN (?,?) "
            "OR json_extract(payload,'$.layout.local_run')=? LIMIT 1",
            (*transfers, str(root)),
        ),
        ("SELECT 1 FROM obligations WHERE id LIKE ? LIMIT 1", (f"%:{intent}:%",)),
    )
    return any(db.execute(query, params).fetchone() for query, params in checks)


def discard_unsaved_preparation(workflow, experiment_id, intent):
    """Clear a refused preparation's root and pin when the intent was provably never saved.

    A refusal between preparation and ``job_intent.save`` leaves ``attempts/<intent>``
    and ``refs/et/jobs/<intent>`` behind without a job row; nothing is staged or sent
    before that row exists, so a retry of the same request may prepare afresh. Any
    saved trace of the intent, or a root holding files preparation does not create,
    keeps the root and pin untouched and refuses. Returns whether anything was cleared.
    """
    attempts = Path(workflow.projects.base_root(experiment_id)) / "attempts"
    root = attempts / intent
    commit = workflow.workspaces.job_pin(experiment_id, intent)
    occupied = root.exists() or root.is_symlink()
    if not occupied and commit is None:
        return False
    with workflow.store.tx() as db:
        if _saved_intent_evidence(db, experiment_id, intent, root):
            raise WorkspaceUnavailable("The job preparation root belongs to a saved job intent")
    if occupied:
        if (
            root.is_symlink()
            or not root.is_dir()
            or attempts.resolve() != attempts
            or not all(
                entry.name in _PREPARED_ENTRIES or entry.name.startswith(".export-")
                for entry in root.iterdir()
            )
        ):
            raise WorkspaceUnavailable(
                "The job preparation root is already occupied by files preparation does not create"
            )
        discarded = attempts / f".discarded-{intent}-{uuid4().hex}"
        root.rename(discarded)
        for folder, _, _ in os.walk(discarded):
            Path(folder).chmod(0o700)
        shutil.rmtree(discarded)
    if commit is not None:
        workflow.workspaces.unpin_job_commit(experiment_id, intent, commit)
    return True


def prepare(workflow, experiment_id, action, request, *, remote_source=False):
    """Commit, pin and export one approved source and create its argv-safe script."""
    request = preflight(workflow, experiment_id, action, request, remote_source=remote_source)
    intent = str(request.request_id)
    # Admission precedes all filesystem/Git effects, including path inspection.
    root = Path(workflow.projects.base_root(experiment_id)) / "attempts" / intent
    if intent in getattr(workflow, "submissions_in_flight", ()):
        # Only the dispatcher holding this intent's in-flight claim may clear what an
        # earlier refused preparation left before any intent was saved.
        discard_unsaved_preparation(workflow, experiment_id, intent)
    if root.exists() or root.is_symlink():
        raise WorkspaceUnavailable("The job preparation root is already occupied")
    branch = workflow.workspaces.branch(experiment_id)
    if not branch:
        raise WorkspaceUnavailable("The named research worktree is unavailable")
    worktree = workflow.workspaces.branch_checkout(experiment_id)
    if Path(branch["worktree"]) != Path(worktree):
        raise WorkspaceUnavailable("The named research worktree is unavailable")
    root.parent.mkdir(parents=True, exist_ok=True)
    if root.parent.resolve() != root.parent:
        raise WorkspaceUnavailable("The job preparation parent is not the exact saved path")
    root.mkdir(mode=0o700)
    committed = workflow.workspaces.commit_branch(
        experiment_id, "Prepare research job " + intent, adopt_agent_commits=True
    )
    commit = committed["commit"]
    workflow.workspaces.pin_job_commit(experiment_id, intent, commit)
    source = root / "source"
    script = root / "job.sh"
    gitworkspace.export(
        branch["repo"],
        commit,
        source,
        **(
            {"max_archive_bytes": 32 * 1024 * 1024, "max_source_bytes": 16 * 1024 * 1024}
            if remote_source
            else {}
        ),
    )
    inputs = stage_registered_inputs(workflow, experiment_id, request, root)
    if not remote_source:
        dependencies = job_dependencies.environment(
            workflow.store,
            experiment_id,
            request,
            route=job_dependencies.expected_route(workflow.store.experiment(experiment_id)),
        )
    else:
        dependencies = {}  # The staged remote wrapper exports remote dependency roots.
    exports = {
        "EXPERIMENT_ROOT": str(root),
        "EXPERIMENT_SOURCE": str(source),
        **(
            {"EXPERIMENT_INPUTS": json.dumps(inputs, sort_keys=True, separators=(",", ":"))} if inputs else {}
        ),
        **dependencies,
        "OMP_NUM_THREADS": str(request.resources.cpus_per_job),
        "OPENBLAS_NUM_THREADS": str(request.resources.cpus_per_job),
        "MKL_NUM_THREADS": str(request.resources.cpus_per_job),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    body = (
        "#!/bin/sh\nset -eu\n"
        + "".join(f"export {name}={shlex.quote(value)}\n" for name, value in exports.items())
        + f"cd {shlex.quote(str(source))}\n"
        + "exec "
        + shlex.join(request.command)
        + "\n"
    ).encode()
    with script.open("xb") as stream:
        stream.write(body)
    script.chmod(0o444)
    digest = hashlib.sha256(body).hexdigest()
    return PreparedSource(
        prepared=PreparedJob(commit=commit, script_hash=digest),
        root=root,
        source=source,
        script=script,
        commit=commit,
    )


async def prepare_remote(workflow, experiment_id, action, request):
    """Prepare the pinned C4 source and resolve its saved Jean Zay intent route.

    This deliberately stops before remote staging, scheduler preflight, or submission.
    """
    experiment = workflow.store.experiment(experiment_id)
    if experiment["contract"].get("execution", {}).get("context") != "jean-zay":
        raise ValueError("remote source preparation requires the saved Jean Zay context")
    request = preflight(workflow, experiment_id, action, request, remote_source=True)
    request_id = str(request.request_id)
    prepared = prepare(workflow, experiment_id, action, request, remote_source=True)
    experiment = dict(experiment)
    experiment["_attempt_id"] = request_id
    experiment["_attempt_root"] = str(prepared.root)
    scheduler = workflow.scheduler_for(experiment)
    layout = await scheduler.resolve()
    prepared.execution = {
        "context": "jean-zay",
        "settings": scheduler.settings.model_dump(),
        "layout": layout,
        "memory_allocation": (
            "cluster-assigned; --mem is not submitted; memory_mb_per_job is a planning estimate"
        ),
    }
    return prepared
