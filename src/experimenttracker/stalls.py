"""Tell the owner when an agent turn keeps failing to start.

A turn that fails before it is sent stays queued and is retried, which is right for a
passing fault and silent for a lasting one. After ``STALLED_SECONDS`` of failures the
owner is told once: Autopilot work gets a ``stalled`` run notice, which experiment mutes
do not silence, and any other experiment an owner-visible hold. Both clear by themselves
once the turn starts. Nothing here changes whether the turn is retried.
"""

from . import autopilot_policy, clock

STALLED_SECONDS = 1800
# A lasting fault costs one attempt a minute instead of one on every control pass.
RETRY_SLOWLY_AFTER = 5
RETRY_SECONDS = 60
# This many Strategist sessions in a row without a note.
STRATEGIST_FAILURES = 3
HOLD = "turn_not_starting"
KIND = "stalled"


class Unsent:
    """Consecutive failures to start each saved turn since this process started."""

    def __init__(self):
        self.failures = {}  # action id -> (first failure, count, latest failure)

    def waiting(self, action_id):
        _, count, last = self.failures.get(action_id, (0, 0, 0))
        return count >= RETRY_SLOWLY_AFTER and clock.now() - last < RETRY_SECONDS

    def started(self, action_id):
        self.failures.pop(action_id, None)

    def failed(self, store, action, error):
        now = clock.now()
        first, count, _ = self.failures.get(action["id"], (now, 0, now))
        self.failures[action["id"]] = (first, count + 1, now)
        if now - first >= STALLED_SECONDS:
            report(store, action, count + 1, now - first, error)


def _run_id(db, eid, contract):
    lead = autopilot_policy.lead_run_id(contract)
    if lead:
        return lead
    row = db.execute("SELECT run_id FROM autopilot_members WHERE experiment_id=?", (eid,)).fetchone()
    return row["run_id"] if row else None


def _notice(db, store, run_id, identity, text, now):
    from .autopilot import Autopilot

    if db.execute(
        "INSERT OR IGNORE INTO autopilot_notices VALUES(?,?,?,?,NULL,?)", (identity, run_id, KIND, text, now)
    ).rowcount:
        Autopilot(store).emit(db, run_id, "turn_stalled", {"notice": identity})


def report(store, action, attempts, seconds, error):
    """Say once that this saved turn has not started for a long time."""
    eid = action["experiment_id"]
    experiment = store.experiment(eid)
    with store.tx() as db:
        run_id = _run_id(db, eid, experiment["contract"])
        if run_id:
            who = (
                "The Autopilot lead"
                if autopilot_policy.lead_run_id(experiment["contract"])
                else f"Autopilot experiment {experiment.get('title') or eid[:8]}"
            )
            text = (
                f"{who} has made no progress for {seconds / 60:.0f} minutes: its next turn failed to start "
                f"{attempts} times. It is still being retried. Last error: {error[:300]}"
            )
            _notice(db, store, run_id, f"stalled:{action['id']}", text, clock.now())
        elif db.execute(
            "UPDATE experiments SET hold_reason=? WHERE id=? AND hold_reason IS NULL", (HOLD, eid)
        ).rowcount:
            store.emit(db, eid, "state_changed", {"hold_reason": HOLD})


def review(store, db, run_id, now):
    """Resolve notices whose turn started or is gone, and report a Strategist that keeps failing."""
    resolved = db.execute(
        "UPDATE autopilot_notices SET resolved_at=? WHERE run_id=? AND kind=? AND resolved_at IS NULL "
        "AND id LIKE 'stalled:%' AND NOT EXISTS (SELECT 1 FROM agent_actions a "
        "WHERE 'stalled:'||a.id=autopilot_notices.id AND a.state='pending')",
        (now, run_id, KIND),
    ).rowcount
    sessions = db.execute(
        "SELECT id,state,error FROM agent_actions WHERE experiment_id=? AND phase='strategist' "
        "AND state IN ('completed','failed') ORDER BY created_at DESC,rowid DESC LIMIT ?",
        (autopilot_policy.lead_id(run_id), STRATEGIST_FAILURES),
    ).fetchall()
    if sessions and sessions[0]["state"] == "completed":
        resolved += db.execute(
            "UPDATE autopilot_notices SET resolved_at=? WHERE run_id=? AND kind=? AND resolved_at IS NULL "
            "AND id LIKE 'strategist:%'",
            (now, run_id, KIND),
        ).rowcount
    elif len(sessions) == STRATEGIST_FAILURES and all(s["state"] == "failed" for s in sessions):
        # One open notice covers the whole streak, however long it gets.
        if not db.execute(
            "SELECT 1 FROM autopilot_notices WHERE run_id=? AND kind=? AND resolved_at IS NULL "
            "AND id LIKE 'strategist:%'",
            (run_id, KIND),
        ).fetchone():
            text = (
                f"The Autopilot Strategist failed {STRATEGIST_FAILURES} times in a row, so the run keeps "
                f"its last direction. It will be tried again. Last error: {(sessions[0]['error'] or '')[:300]}"
            )
            _notice(db, store, run_id, f"strategist:{sessions[0]['id']}", text, now)
    if resolved:
        from .autopilot import Autopilot

        Autopilot(store).emit(db, run_id, "turn_recovered")
