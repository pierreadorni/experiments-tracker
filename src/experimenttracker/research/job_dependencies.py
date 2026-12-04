"""Saved contract-4 job dependencies and their scheduler form.

A dependency names an earlier saved job intent of the same experiment and route.
A complete job needs no scheduler gate. An active job (saved ``submitted`` with an
exact scheduler ID) becomes a Slurm ``afterok`` gate, so a whole chain can be queued
in one turn. Each dependency must already be saved when the dependent job is
admitted, so dependencies always point backwards and cannot form a cycle.
"""

import json
from dataclasses import dataclass

ACTIVE = "submitted"
COMPLETE = "complete"


@dataclass(frozen=True)
class Dependency:
    intent_id: str
    state: str
    job_id: str | None
    root: str | None
    succeeded: bool


def _route(manifest):
    execution = manifest.get("execution") or {}
    return execution.get("context", "acacia"), (execution.get("layout") or {}).get("host")


def expected_route(experiment):
    """The route every dependency of a new job in this experiment must share."""
    execution = (experiment.get("contract") or {}).get("execution") or {}
    context = execution.get("context", "acacia")
    return context, execution.get("ssh_host") if context != "acacia" else None


def resolve(db, experiment_id, request, *, route):
    """Validate saved dependencies in ``db`` and return them in request order."""
    resolved = []
    for value in request.depends_on:
        intent = str(value)
        if intent == str(request.request_id):
            raise ValueError("a job cannot depend on itself")
        row = db.execute(
            "SELECT experiment_id,state,job_id,scheduler_state,exit_code,execution_root,execution_manifest "
            "FROM jobs WHERE intent_id=?",
            (intent,),
        ).fetchone()
        if row is None or row["experiment_id"] != experiment_id:
            raise ValueError(
                f"dependency {intent} is not a saved job of this experiment; depends_on names "
                "intent_ids returned by submit_job"
            )
        manifest = json.loads(row["execution_manifest"] or "{}")
        state = row["state"]
        if state == "submitting" or (state == ACTIVE and not row["job_id"]):
            raise ValueError(
                f"dependency {intent} has no exact scheduler job ID yet; wait until its "
                "submission outcome is saved, then request"
            )
        if state not in (ACTIVE, COMPLETE):
            raise ValueError(f"dependency {intent} is {state}; a job depending on it could never run")
        if _route(manifest) != route:
            raise ValueError(f"dependency {intent} ran on a different execution route")
        execution = manifest.get("execution") or {}
        root = (execution.get("layout") or {}).get("remote_run") if execution else row["execution_root"]
        # Saved successful accounting (a remote result still being delivered) already
        # satisfies afterok, and Slurm may have purged the finished job record.
        succeeded = state == COMPLETE or (row["scheduler_state"], row["exit_code"]) == ("COMPLETED", "0:0")
        resolved.append(Dependency(intent, state, row["job_id"], root, succeeded))
    return resolved


def scheduler_job_ids(dependencies):
    """Exact scheduler IDs that still gate a dependent job; succeeded jobs need none."""
    return [dependency.job_id for dependency in dependencies if not dependency.succeeded]


def environment(store, experiment_id, request, *, route):
    """The EXPERIMENT_DEPENDENCIES export: each dependency's output root, read by path.

    Dependency outputs are not copied or hashed; immutable inputs stay registered
    results. A job without dependencies exports nothing, keeping its script unchanged.
    """
    if not request.depends_on:
        return {}
    with store.tx() as db:
        dependencies = resolve(db, experiment_id, request, route=route)
    roots = {dependency.intent_id: dependency.root for dependency in dependencies if dependency.root}
    return {"EXPERIMENT_DEPENDENCIES": json.dumps(roots, sort_keys=True, separators=(",", ":"))}
