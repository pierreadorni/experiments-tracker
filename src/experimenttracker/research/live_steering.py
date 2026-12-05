"""Deliver saved contract 4 steering into the exact research turn that is running.

A saved ``later`` steering row normally waits for the next turn
(``session.follow_up_turn``), which also starts one when the thread is idle. While a
turn runs on a live connection, the row is offered to that turn with ``turn/steer``:

- the target thread and turn are saved with state ``delivering`` before the call;
- a confirmed delivery marks the row ``applied``;
- a refusal (the turn ended first, or the runtime cannot steer) returns the row to
  ``pending`` with its attempted turn kept, so it is never offered to that turn again
  and the next turn carries it instead;
- an uncertain call stays ``delivering`` and is reconciled by reading the saved turn
  for the steering ``request_id`` saved as the message's client identity. It returns to
  ``pending`` only when that turn has ended without it; it is never sent twice.
"""

import logging

from .. import clock
from ..codex_client import RpcRejected
from ..maintenance import blocked

log = logging.getLogger(__name__)

PHASE = "research"
# Sent as the turn's next user message; the steering text itself is at most 1000 bytes.
PREFIX = "Owner steering, sent while this turn was running: "


def message(text):
    return PREFIX + text


class LiveSteering:
    def __init__(self, workflow):
        self.workflow = workflow
        self.store = workflow.store

    async def advance(self):
        """Reconcile uncertain deliveries, then offer pending rows to running turns."""
        if blocked(self.store):
            return
        for row in self.store.rows(
            "SELECT * FROM steering WHERE state='delivering' ORDER BY created_at,rowid"
        ):
            try:
                await self._reconcile(row)
            except Exception as exc:
                log.warning("steering %s stays uncertain: %s", row["request_id"], str(exc)[:300])
        for row in self.store.rows(
            "SELECT s.* FROM steering s JOIN experiments e ON e.id=s.experiment_id "
            "WHERE s.mode='later' AND s.state='pending' AND e.deleted_at IS NULL "
            "AND e.phase NOT IN ('complete','failed','cancelled') "
            "AND json_extract(e.contract,'$.execution_contract') IS 4 "
            "ORDER BY s.created_at,s.rowid"
        ):
            try:
                await self._deliver(row)
            except Exception as exc:
                log.warning("steering %s delivery unavailable: %s", row["request_id"], str(exc)[:300])

    def _running(self, eid):
        """The exact running research turn on the experiment's saved thread, or None."""
        experiment = self.store.one("SELECT thread_id,pause_agent FROM experiments WHERE id=?", (eid,))
        action = self.store.one(
            "SELECT * FROM agent_actions WHERE experiment_id=? AND phase=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (eid, PHASE),
        )
        if (
            experiment is None
            or experiment["pause_agent"]
            or action is None
            or action["state"] != "running"
            or not action["thread_id"]
            or not action["turn_id"]
            or action["thread_id"] != experiment["thread_id"]
        ):
            return None
        return action

    async def _deliver(self, row):
        action = self._running(row["experiment_id"])
        # One offer per turn: a refused row waits for the next turn instead.
        if action is None or row["turn_id"] == action["turn_id"]:
            return
        pool = self.workflow.agent_pool
        reservation = pool.lookup("agent_actions", action["id"])
        slot = pool.live_slot(reservation) if reservation else None
        steer = getattr(slot.agent, "steer", None) if slot else None
        if slot is None or not slot.agent_ready or steer is None:
            return
        thread_id, turn_id = action["thread_id"], action["turn_id"]
        with self.store.tx() as db:
            current = db.execute(
                "SELECT state FROM agent_actions WHERE id=? AND thread_id=? AND turn_id=?",
                (action["id"], thread_id, turn_id),
            ).fetchone()
            if current is None or current["state"] != "running":
                return
            changed = db.execute(
                "UPDATE steering SET state='delivering',thread_id=?,turn_id=? "
                "WHERE request_id=? AND state='pending' AND mode='later'",
                (thread_id, turn_id, row["request_id"]),
            ).rowcount
            if not changed:
                return
            self.store.emit(
                db,
                row["experiment_id"],
                "steering_delivery_intent",
                {"request_id": row["request_id"], "action_id": action["id"], "turn_id": turn_id},
            )
        row = {**dict(row), "thread_id": thread_id, "turn_id": turn_id}
        try:
            await steer(thread_id, turn_id, message(row["text"]), client_id=row["request_id"])
        except RpcRejected as exc:
            self._settle(row, applied=False, reason=str(exc)[:300])
            return
        # Any other failure leaves the saved intent uncertain for reconciliation.
        self._settle(row, applied=True)

    async def _reconcile(self, row):
        pool = self.workflow.agent_pool
        slot = next((slot for slot in pool.slots if slot.agent_ready), None)
        steered = getattr(slot.agent, "steered", None) if slot else None
        if steered is None:
            return
        found = await steered(row["thread_id"], row["turn_id"], row["request_id"])
        if found is None:
            return
        self._settle(row, applied=found, reason=None if found else "the turn ended before delivery")

    def _settle(self, row, *, applied, reason=None):
        """Record the saved delivery outcome once; a later turn carries an undelivered row."""
        now = clock.now()
        with self.store.tx() as db:
            if applied:
                changed = db.execute(
                    "UPDATE steering SET state='applied',applied_at=? WHERE request_id=? AND state='delivering'",
                    (now, row["request_id"]),
                ).rowcount
                kind, payload = (
                    "steering_applied",
                    {"request_ids": [row["request_id"]], "turn_id": row["turn_id"], "live": True},
                )
            else:
                changed = db.execute(
                    "UPDATE steering SET state='pending' WHERE request_id=? AND state='delivering'",
                    (row["request_id"],),
                ).rowcount
                kind, payload = (
                    "steering_delivery_refused",
                    {"request_id": row["request_id"], "turn_id": row["turn_id"], "reason": reason},
                )
            if changed:
                self.store.emit(db, row["experiment_id"], kind, payload)
