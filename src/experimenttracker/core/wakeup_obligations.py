"""Map saved controller wakeups to backend timer responsibility episodes.

Call ``sync_wakeup`` inside the transaction that mutates the wakeup. It records
only the persisted timer; it never dispatches a turn or changes dispatch intent.

``releases`` derives when a saved wakeup may start a turn from saved job state
alone. A successful terminal job waits for its batch, every job submitted by the
same research action, so one turn sees the batch; a failed or cancelled job, or a
successful job whose automatic result registration failed, is released at its own
coalesced due time. A deferred wakeup is not overdue: the active jobs of its batch
carry their own obligations.
"""

import json

from . import obligation_sources

JOB_TERMINAL = "job_terminal"
_TERMINAL_JOB_STATES = frozenset({"complete", "failed", "cancelled"})


def sync_wakeup(db, wakeup_id):
    """Synchronize one saved wakeup's timer obligation in its caller's transaction.

    A pending wakeup waits on a backend timer at its saved due time. Queueing its
    saved action (whose own obligation then covers the work) or completing it
    satisfies the timer; supersession or failure abandons it.
    """
    obligation_sources.require_transaction(db)
    wakeup = db.execute("SELECT * FROM agent_wakeups WHERE id=?", (wakeup_id,)).fetchone()
    if wakeup is None:
        raise ValueError(f"saved wakeup does not exist: {wakeup_id}")
    project_id = obligation_sources.source_project_id(db, wakeup["experiment_id"], "wakeup experiment")
    return obligation_sources.sync_episode(
        db,
        "wakeup",
        wakeup_id,
        state=wakeup["state"],
        live_states={"pending"},
        satisfied_states={"queued", "complete"},
        abandoned_states={"superseded", "failed"},
        experiment_id=wakeup["experiment_id"],
        project_id=project_id,
        kind="timer",
        owner="backend",
        wait=f"wakeup:{wakeup_id}",
        detail=f"reason={wakeup['reason']}",
        due_at=wakeup["due_at"],
    )


def _event(row):
    """The saved wakeup's event and source, or ``(None, None)`` for a free-text reason."""
    try:
        value = json.loads(row["reason"]) if row["reason"] else None
    except ValueError:
        return None, None
    if not isinstance(value, dict):
        return None, None
    return value.get("event"), value.get("source_id")


def releases(db, experiment_id, rows):
    """Map each saved wakeup ID to the time it may start a turn, or ``None`` while deferred.

    A successful terminal job is released when no job of its batch (same saved
    ``research_action_id``) is still active, at the latest coalesced due time of that
    batch's terminal-job wakeups, so the whole batch shares one window. Every other
    wakeup keeps its own saved due time. The read joins the caller's transaction.
    """
    rows = [dict(row) for row in rows]
    if not any(_event(row)[0] == JOB_TERMINAL for row in rows):
        return {row["id"]: row["due_at"] for row in rows}
    jobs = {
        job["intent_id"]: dict(job)
        for job in db.execute(
            "SELECT intent_id,state,error,json_extract(execution_manifest,'$.research_action_id') AS batch "
            "FROM jobs WHERE experiment_id=?",
            (experiment_id,),
        )
    }
    for job in jobs.values():
        job["batch"] = job["batch"] or job["intent_id"]
    open_batches = {job["batch"] for job in jobs.values() if job["state"] not in _TERMINAL_JOB_STATES}
    windows = {}
    for wakeup in db.execute(
        "SELECT due_at,CASE WHEN json_valid(reason) THEN json_extract(reason,'$.source_id') END AS source "
        "FROM agent_wakeups WHERE experiment_id=? "
        "AND CASE WHEN json_valid(reason) THEN json_extract(reason,'$.event') END=?",
        (experiment_id, JOB_TERMINAL),
    ):
        job = jobs.get(wakeup["source"])
        if job is not None:
            windows[job["batch"]] = max(windows.get(job["batch"], wakeup["due_at"]), wakeup["due_at"])
    released = {}
    for row in rows:
        event, source = _event(row)
        job = jobs.get(source) if event == JOB_TERMINAL else None
        if job is None or job["state"] != "complete" or job["error"]:
            released[row["id"]] = row["due_at"]
        elif job["batch"] in open_batches:
            released[row["id"]] = None
        else:
            released[row["id"]] = max(row["due_at"], windows.get(job["batch"], row["due_at"]))
    return released
