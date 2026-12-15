"""Zip the remote source snapshot of each finished Jean Zay job (C4).

Every Jean Zay job receives its own copy of the committed source under
``<remote_run>/c4-source``. That copy is read only while the job is staged and sent,
yet it holds hundreds of files, and Jean Zay's WORK quota limits the file count. Once
a job is final, this pass replaces the folder with one verified, read-only
``c4-source.zip`` beside the job's logs: the code stays readable with ``unzip``,
nothing is discarded.

A job is archived only when it is complete or failed, its result has been delivered
(``complete`` is saved after delivery), no unfinished job of the experiment depends on
it, and its saved route validates. The remote step is idempotent: an interrupted run
finishes deleting a folder whose verified zip already exists and never zips a folder
that was partly deleted. Each outcome is saved as a ``remote_source_archived`` event;
a failure is retried later and never blocks the engine.
"""

import json
import logging

from .. import clock
from .remote_route import validate_remote_route

log = logging.getLogger(__name__)

EVENT = "remote_source_archived"
BATCH = 20  # Job folders per SSH call
GRACE_SECONDS = 120  # After the final state is saved, so a dependent request can land first
RETRY_SECONDS = 900  # After a failed attempt
TIMEOUT_SECONDS = 600
_FINAL = ("complete", "failed")
_UNFINISHED = ("submitting", "submitted", "agent")

# Each argument is one exact run folder; one result line per folder on stdout.
ARCHIVE_SCRIPT = r"""
for run in "$@"; do
  (
    set -eu
    cd "$run" 2>/dev/null || { echo "absent	$run"; exit 0; }
    if [ ! -d c4-source ]; then
      if [ -f c4-source.zip ]; then echo "archived	$run"; else echo "absent	$run"; fi
      exit 0
    fi
    count=$(find c4-source | wc -l)
    if [ -f c4-source.zip ] && unzip -tq c4-source.zip >/dev/null 2>&1 \
       && [ "$(unzip -Z1 c4-source.zip | wc -l)" -ge "$count" ]; then
      # An interrupted run already verified this zip: finish removing the folder.
      rm -rf c4-source
      echo "archived	$run"; exit 0
    fi
    rm -f .c4-source.zip.tmp
    zip -rqyX .c4-source.zip.tmp c4-source >&2  # zip reports errors on stdout
    unzip -tq .c4-source.zip.tmp >/dev/null
    if [ "$(unzip -Z1 .c4-source.zip.tmp | wc -l)" != "$count" ]; then
      rm -f .c4-source.zip.tmp; exit 3
    fi
    chmod 0440 .c4-source.zip.tmp
    mv -f .c4-source.zip.tmp c4-source.zip
    rm -rf c4-source
    echo "archived	$run"
  ) || { rm -f "$run/.c4-source.zip.tmp" 2>/dev/null; echo "failed	$run"; }
done
"""


def _archived(workflow):
    """Intents with a saved outcome, read once per process and kept current by ``_record``."""
    if workflow.archived_sources is None:
        workflow.archived_sources = {
            json.loads(row["payload"]).get("intent_id")
            for row in workflow.store.rows("SELECT payload FROM events WHERE kind=?", (EVENT,))
        }
    return workflow.archived_sources


def _depended_on(store, experiment_id):
    """Intents an unfinished job of this experiment names in ``depends_on``."""
    needed = set()
    for row in store.rows(
        f"SELECT execution_manifest FROM jobs WHERE experiment_id=? AND state IN ({','.join('?' * len(_UNFINISHED))})",
        (experiment_id, *_UNFINISHED),
    ):
        request = json.loads(row["execution_manifest"] or "{}").get("research_request") or {}
        needed.update(str(intent) for intent in request.get("depends_on") or ())
    return needed


def candidates(workflow, now, *, limit=BATCH):
    """Final Jean Zay jobs whose source snapshot may be zipped, with their exact run folder."""
    store = workflow.store
    retry_at = workflow.archive_retry_at
    archived = _archived(workflow)
    found, per_experiment = [], {}
    for job in store.rows(
        "SELECT * FROM jobs WHERE state IN (?,?) AND execution_manifest LIKE '%\"jean-zay\"%' "
        "ORDER BY observed_at",
        _FINAL,
    ):
        if len(found) >= limit:
            break
        intent = job["intent_id"]
        if (
            intent in archived
            or retry_at.get(intent, 0) > now
            or (job["observed_at"] or 0) > now - GRACE_SECONDS
        ):
            continue
        eid = job["experiment_id"]
        if eid not in per_experiment:
            try:
                experiment = store.experiment(eid)
            except KeyError:
                experiment = None
            per_experiment[eid] = (experiment, _depended_on(store, eid) if experiment else set())
        experiment, needed = per_experiment[eid]
        if experiment is None or intent in needed:
            continue
        execution = json.loads(job["execution_manifest"] or "{}").get("execution")
        try:
            _, layout = validate_remote_route(experiment, intent, execution, job["execution_root"])
        except ValueError:
            continue
        found.append((experiment, job, layout))
    return found


def _record(workflow, job, outcome):
    store = workflow.store
    with store.tx() as db:
        store.emit(
            db,
            job["experiment_id"],
            EVENT,
            {"intent_id": job["intent_id"], "outcome": outcome},
            touch=False,
        )
    _archived(workflow).add(job["intent_id"])


async def archive_finished_sources(workflow, now=None):
    """One bounded pass: zip up to ``BATCH`` finished jobs' sources, one SSH call per host."""
    now = clock.now() if now is None else now
    found = candidates(workflow, now)
    by_host = {}
    for experiment, job, layout in found:
        by_host.setdefault(layout["host"], []).append((experiment, job, layout))
    archived = 0
    for entries in by_host.values():
        experiment, job, _ = entries[0]
        scheduler = workflow.scheduler_for(experiment, job)
        runs = {layout["remote_run"]: job for _, job, layout in entries}
        try:
            output = await scheduler.remote_command(
                "sh", "-c", ARCHIVE_SCRIPT, "sh", *runs, timeout=TIMEOUT_SECONDS
            )
        except Exception as exc:
            log.warning("remote source archive failed for %d job(s): %s", len(runs), str(exc)[:300])
            for job in runs.values():
                workflow.archive_retry_at[job["intent_id"]] = now + RETRY_SECONDS
            continue
        reported = {}
        for line in output.splitlines():
            status, _, run = line.partition("\t")
            if run in runs:
                reported[run] = status
        for run, job in runs.items():
            status = reported.get(run)
            if status in ("archived", "absent"):
                _record(workflow, job, status)
                workflow.archive_retry_at.pop(job["intent_id"], None)
                archived += status == "archived"
            else:
                log.warning("remote source archive failed for job %s", job["intent_id"])
                workflow.archive_retry_at[job["intent_id"]] = now + RETRY_SECONDS
    return archived
