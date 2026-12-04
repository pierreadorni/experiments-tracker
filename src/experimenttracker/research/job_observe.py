"""Read-only scheduler observation for saved contract 4 research jobs.

This helper records exact scheduler outcomes and optional local previews. It
neither submits jobs nor advances the experiment graph. A successful job's declared
result is registered in the same transaction that saves it as complete.
"""

import asyncio
import json
import logging
from pathlib import Path

from .. import clock
from ..core import job_obligations
from ..progress import newer_progress, read_job_progress
from ..remote import TransferPending
from ..store import encode
from ..tfevents import read_previews
from ..tfevents import selection as tensorboard_selection
from . import result_tool, wakeups
from .remote_route import validate_remote_route

log = logging.getLogger(__name__)

_TERMINAL_BAD = frozenset(
    {
        "FAILED",
        "CANCELLED",
        "TIMEOUT",
        "OUT_OF_MEMORY",
        "NODE_FAIL",
        "PREEMPTED",
        "BOOT_FAIL",
        "DEADLINE",
        "REVOKED",
    }
)


def set_observation_error(store, job, error):
    """Publish a changed observation diagnostic for this exact active job."""
    if job["observation_error"] == error:
        return False
    with store.tx() as db:
        saved = job_obligations.locked_job(db, job, "state")
        if (
            saved is None
            or saved["state"] not in ("submitting", "submitted")
            or saved["observation_error"] == error
        ):
            return False
        changed = db.execute(
            "UPDATE jobs SET observation_error=? WHERE intent_id=? "
            "AND EXISTS (SELECT 1 FROM experiments WHERE id=jobs.experiment_id "
            "AND deleted_at IS NULL AND phase NOT IN ('complete','failed','cancelled') "
            "AND json_extract(contract,'$.execution_contract')=4)",
            (error, job["intent_id"]),
        )
        if not changed.rowcount:
            return False
        store.emit(db, job["experiment_id"], "job_observation_changed", {"intent_id": job["intent_id"]})
        return True


def record_observation_error(store, job, exc):
    """Classify failures without publishing exception contents or local paths."""
    if isinstance(exc, TimeoutError):
        message = "The job check timed out."
    elif isinstance(exc, OSError):
        message = "The executor could not access a resource needed to check this job."
    elif isinstance(exc, ValueError):
        message = "The executor could not validate the saved job information or its result delivery."
    else:
        message = "The executor could not finish checking this job."
    if set_observation_error(store, job, f"{message} The executor will retry the check."):
        log.warning("Job check failed for %s (%s)", job["intent_id"], type(exc).__name__)


def _record_active(workflow, job, observed):
    """Refresh the saved observation and publish changes without waking the agent."""
    store = workflow.store
    with store.tx() as db:
        saved = job_obligations.locked_job(db, job, "state", "observed_at", "scheduler_state")
        if saved is None or saved["scheduler_state"] == "COMPLETED":
            return
        started_at = getattr(observed, "started_at", None) or saved["started_at"]
        updated = db.execute(
            "UPDATE jobs SET scheduler_state=?,started_at=?,observed_at=? WHERE intent_id=? "
            "AND EXISTS (SELECT 1 FROM experiments WHERE id=jobs.experiment_id "
            "AND deleted_at IS NULL AND phase NOT IN ('complete','failed','cancelled'))",
            (observed.state, started_at, clock.now(), job["intent_id"]),
        )
        if updated.rowcount and (observed.state, started_at) != (
            saved["scheduler_state"],
            saved["started_at"],
        ):
            store.emit(
                db,
                job["experiment_id"],
                "job_observed",
                {"intent_id": job["intent_id"], "state": saved["state"], "scheduler_state": observed.state},
            )


def _dependency_error(store, job, observed):
    """Name the dependency that made Slurm cancel this job (kill-on-invalid-dep)."""
    if observed.state != "CANCELLED":
        return None
    request = json.loads(job.get("execution_manifest") or "{}").get("research_request") or {}
    if not request.get("depends_on"):
        return None
    contract = store.experiment(job["experiment_id"])["contract"] or {}
    if any(
        saved.get("intent_id") == job["intent_id"] for saved in contract.get("job_cancellations", {}).values()
    ):
        return None  # A requested cancellation keeps its own scheduler evidence.
    unfinished = None
    for intent in request.get("depends_on") or ():
        saved = store.one(
            "SELECT state FROM jobs WHERE intent_id=? AND experiment_id=?", (intent, job["experiment_id"])
        )
        state = saved["state"] if saved else None
        if state in ("failed", "cancelled"):
            outcome = "failed" if state == "failed" else "was cancelled"
            return f"dependency {intent} {outcome}; Slurm cancelled this dependent job"
        if state != "complete" and unfinished is None:
            unfinished = intent
    if unfinished is not None:
        return (
            f"dependency {unfinished} had not completed successfully when Slurm cancelled this "
            f"dependent job ({observed.state}: {observed.exit_code})"
        )
    return None


def _publish_progress(workflow, job, sample):
    """Persist a strictly newer telemetry sample; it never wakes the agent."""
    previous = json.loads(job["progress"]) if job.get("progress") else None
    progress = newer_progress(previous, sample)
    if progress == previous:
        return
    with workflow.store.tx() as db:
        saved = job_obligations.locked_job(db, job, "state", "progress")
        if saved is None or saved["state"] != "submitted":
            return
        db.execute("UPDATE jobs SET progress=? WHERE intent_id=?", (encode(progress), job["intent_id"]))
        workflow.store.emit(db, job["experiment_id"], "job_progress", {"job_id": job["job_id"]})


async def _observe_local_progress(workflow, job, observed):
    if not job.get("execution_root"):
        return
    started_at = getattr(observed, "started_at", None) or job.get("started_at")
    sample = await asyncio.to_thread(
        read_job_progress,
        Path(job["execution_root"]),
        {**job, "started_at": started_at},
        now=clock.now(),
    )
    _publish_progress(workflow, job, sample)


def _settle_terminal(workflow, job, *, state, scheduler_state, exit_code, ended_at, error):
    """Persist scheduler-terminal evidence, its automatic result and its exact wake at once.

    The declared result file is read and copied before the transaction; its receipt,
    or the registration failure saved as the job's error, commits with the terminal
    state and the wakeup, so a saved complete job never lacks either outcome.
    """
    store = workflow.store
    automatic = None
    if state == "complete":
        automatic = result_tool.prepare_automatic(workflow, job)
    with store.tx() as db:
        before = job_obligations.locked_job(
            db, job, "state", "scheduler_state", "exit_code", "ended_at", "execution_manifest"
        )
        parent = db.execute(
            "SELECT phase,deleted_at FROM experiments WHERE id=?", (job["experiment_id"],)
        ).fetchone()
        if (
            before is None
            or before["state"] != "submitted"
            or parent is None
            or parent["deleted_at"] is not None
            or parent["phase"] in ("complete", "failed", "cancelled")
        ):
            return None
        db.execute(
            "UPDATE jobs SET state=?,scheduler_state=?,exit_code=?,observed_at=?,"
            "ended_at=COALESCE(?,ended_at),error=?,observation_error=NULL WHERE intent_id=?",
            (state, scheduler_state, exit_code, clock.now(), ended_at, error, job["intent_id"]),
        )
        job_obligations.sync_backend(db, job["intent_id"], before=before)
        result_tool.save_automatic(store, db, before, automatic)
        wakeups.record(store, job["experiment_id"], wakeups.JOB_TERMINAL, job["intent_id"], db=db)
        store.emit(
            db,
            job["experiment_id"],
            "job_observed",
            {"intent_id": job["intent_id"], "state": state, "scheduler_state": scheduler_state},
        )
    return store.one("SELECT * FROM jobs WHERE intent_id=?", (job["intent_id"],))


async def observe(workflow, experiment, job):
    """Observe a local contract 4 job; C3 remains outside this helper."""
    if (
        (experiment["contract"] or {}).get("execution_contract") != 4
        or experiment["id"] != job["experiment_id"]
        or job["state"] != "submitted"
        or not job["job_id"]
    ):
        return None
    store = workflow.store
    with store.tx() as db:
        if job_obligations.locked_job(db, job, "state") is None:
            return None
    observed = await workflow.scheduler_for(experiment, job).observe(job["job_id"])
    try:
        await _observe_tensorboard(workflow, job)
    except Exception as exc:
        log.debug("Optional job preview unavailable for %s (%s)", job["intent_id"], type(exc).__name__)
    if observed.state == "COMPLETED":
        if observed.exit_code is None:
            return None
        state = "complete" if observed.exit_code == "0:0" else "failed"
        error = None if state == "complete" else f"job exit {observed.exit_code}"
    elif observed.state in _TERMINAL_BAD:
        state = "failed"
        error = _dependency_error(store, job, observed) or f"{observed.state}: {observed.exit_code}"
    else:
        _record_active(workflow, job, observed)
        try:
            await _observe_local_progress(workflow, job, observed)
        except Exception as exc:
            log.debug("Optional job progress unavailable for %s (%s)", job["intent_id"], type(exc).__name__)
        return None

    return _settle_terminal(
        workflow,
        job,
        state=state,
        scheduler_state=observed.state,
        exit_code=observed.exit_code,
        ended_at=observed.ended_at,
        error=error,
    )


def _merge_tensorboard_preview(job, preview):
    previous = json.loads(job["tensorboard"]) if job.get("tensorboard") else None
    if previous:
        if not preview["image"]:
            preview["image"] = previous["image"]
        if preview["scalar"] and not preview["scalar"]["points"]:
            preview["scalar"] = previous["scalar"]
        preview["updated_at"] = max(preview["updated_at"], previous["updated_at"])
        if preview["image"]:
            preview["image_pending"] = False
    return previous, preview


def _publish_tensorboard(workflow, job, preview):
    previous, preview = _merge_tensorboard_preview(job, preview)
    if preview == previous:
        return
    with workflow.store.tx() as db:
        saved = job_obligations.locked_job(db, job, "state", "execution_manifest", "tensorboard")
        if saved is None:
            return
        db.execute("UPDATE jobs SET tensorboard=? WHERE intent_id=?", (encode(preview), job["intent_id"]))
        workflow.store.emit(db, job["experiment_id"], "job_progress", {"job_id": job["job_id"]})


async def _observe_tensorboard(workflow, job):
    """Persist an optional bounded local C4 preview without creating a wake."""
    manifest = json.loads(job.get("execution_manifest") or "{}")
    if not tensorboard_selection(manifest, job["stage_id"]) or not job.get("execution_root"):
        return
    if manifest.get("execution", {}).get("context", "acacia") != "acacia":
        return
    preview = await asyncio.to_thread(read_previews, Path(job["execution_root"]), job, manifest)
    if preview is not None:
        _publish_tensorboard(workflow, job, preview)


async def observe_remote(workflow, experiment, job):
    """Settle one exact saved remote C4 job after accounting and result delivery."""
    if (
        experiment["contract"].get("execution_contract") != 4
        or experiment["id"] != job["experiment_id"]
        or job["state"] != "submitted"
        or not job["job_id"]
    ):
        return None
    store = workflow.store
    manifest = json.loads(job.get("execution_manifest") or "{}")
    if experiment["contract"].get("execution", {}).get("context") == "jean-zay":
        validate_remote_route(
            experiment, job["intent_id"], manifest.get("execution"), job.get("execution_root")
        )
    scheduler = workflow.scheduler_for(experiment, job)

    async def deliver(saved):
        try:
            await scheduler.fetch_result(saved)
        except TransferPending:
            return None
        return _settle_terminal(
            workflow,
            saved,
            state="complete",
            scheduler_state="COMPLETED",
            exit_code="0:0",
            ended_at=saved["ended_at"],
            error=None,
        )

    # A restart resumes delivery only from durable successful accounting. It must
    # not ask the scheduler again after that evidence has been saved.
    if job["scheduler_state"] == "COMPLETED" and job["exit_code"] == "0:0" and job["ended_at"] is not None:
        return await deliver(job)

    observed = await scheduler.observe(job["job_id"])
    if manifest.get("execution", {}).get("context") == "jean-zay" and observed.state in {
        "PENDING",
        "CONFIGURING",
        "RUNNING",
        "SUSPENDED",
        "COMPLETING",
    }:
        try:
            preview = await scheduler.fetch_event_preview(job)
            if preview is not None:
                _publish_tensorboard(workflow, job, preview)
        except Exception as exc:
            log.debug("Optional job preview unavailable for %s (%s)", job["intent_id"], type(exc).__name__)
        try:
            started_at = getattr(observed, "started_at", None) or job.get("started_at")
            sample = await scheduler.fetch_progress({**job, "started_at": started_at}, now=clock.now())
        except Exception as exc:
            log.debug("Optional job progress unavailable for %s (%s)", job["intent_id"], type(exc).__name__)
        else:
            _publish_progress(workflow, job, sample)
    if observed.state == "COMPLETED" and observed.exit_code == "0:0":
        # Accounting may expose the exit status before its terminal timestamp.
        if observed.ended_at is None:
            return None
        with store.tx() as db:
            before = job_obligations.locked_job(db, job, "state", "scheduler_state", "exit_code")
            parent = db.execute(
                "SELECT phase,deleted_at FROM experiments WHERE id=?", (job["experiment_id"],)
            ).fetchone()
            if (
                before is None
                or before["state"] != "submitted"
                or parent is None
                or parent["deleted_at"] is not None
                or parent["phase"] in ("complete", "failed", "cancelled")
            ):
                return None
            db.execute(
                "UPDATE jobs SET scheduler_state='COMPLETED',exit_code='0:0',observed_at=?,"
                "started_at=COALESCE(?,started_at),ended_at=?,error=NULL WHERE intent_id=?",
                (clock.now(), getattr(observed, "started_at", None), observed.ended_at, job["intent_id"]),
            )
            job_obligations.sync_backend(db, job["intent_id"], before=before)
        saved = store.one("SELECT * FROM jobs WHERE intent_id=?", (job["intent_id"],))
        return await deliver(saved)

    if observed.state == "COMPLETED" and observed.exit_code is None:
        return None
    if observed.state == "COMPLETED" or observed.state in _TERMINAL_BAD:
        error = (
            f"job exit {observed.exit_code}"
            if observed.state == "COMPLETED"
            else _dependency_error(store, job, observed) or f"{observed.state}: {observed.exit_code}"
        )
        return _settle_terminal(
            workflow,
            job,
            state="failed",
            scheduler_state=observed.state,
            exit_code=observed.exit_code,
            ended_at=observed.ended_at,
            error=error,
        )
    _record_active(workflow, job, observed)
    return None
