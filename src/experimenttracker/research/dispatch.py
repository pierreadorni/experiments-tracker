"""C7 research turn dispatch: offer one saved v4 action to the existing agent pool.

The inert seam between the queued contract 4 action and a real managed turn. It takes
an existing pending ``phase='research'`` row, re-verifies the exact named worktree and
saved experiment thread after every await, records the dispatch intent with the exact
prompt hash, starts the turn and awaits a required completion callback. It never
queues or settles a turn; T4.1f owns terminal settlement and exact reconciliation, so
an uncertain start is never retried here. A turn the runtime confirms terminal without
a result (``TerminalTurnError``: interrupted, failed or an invalid end) is a known
outcome and goes to the callback like any result; only an unknown outcome is saved
uncertain. The saved live states keep pool accounting.
"""

import asyncio
import hashlib
import json
import logging
from pathlib import Path

from ..agent_pool import EXPERIMENT_PRIORITY, experiment_owner, role_for_phase
from ..codex_client import NeedsAttention, TerminalTurnError
from ..core import action_obligations
from ..maintenance import blocked
from ..quota import observed_denial
from ..stalls import HOLD, Unsent
from . import wakeups
from .checkpoints import latest_checkpoint
from .prompt import TurnEnd, with_checkpoint

log = logging.getLogger(__name__)

PHASE = "research"
MAX_ERROR = 1800
# Leave a fifth of the model window for the next wake and its tool results.
_CONTEXT_THRESHOLD_PERCENT = 80
_TERMINAL_PHASES = frozenset({"complete", "failed", "cancelled"})
# update_report only queues a version; the engine loop publishes it after the turn may
# already have ended. A done turn waits this long for that publication before settling.
_REPORT_IN_FLIGHT = ("queued", "building", "publishing")


def saved_prompt(action):
    """The saved prompt template, excluding private notebook Markdown."""
    if action.get("phase") != PHASE:
        raise ValueError("not a research action")
    text = action.get("input")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("a research action requires its saved prompt")
    return text


def _ends_done(result):
    """Whether a raw turn result claims ``done``; anything unparsable is left to settlement."""
    try:
        if isinstance(result, str):
            result = json.loads(result)
        return isinstance(result, dict) and result.get("status") == "done"
    except ValueError:
        return False


def _text(value, limit=MAX_ERROR):
    return " ".join(str(value).split())[:limit]


class ResearchDispatch:
    """Start one saved research turn per eligible pending row.

    ``complete(action, result)`` is the required async handoff: it receives the
    exact saved running action and the raw turn outcome, and the caller owns
    everything after that. Nothing is settled here.
    """

    report_wait_seconds = 600
    report_poll_seconds = 1.0

    def __init__(self, workflow, complete):
        if not callable(complete):
            raise TypeError("research dispatch requires a completion callback")
        self.workflow = workflow
        self.store = workflow.store
        self.complete = complete
        self.unsent = Unsent()

    async def advance(self):
        """Offer every eligible pending research row; the pool owns selection."""
        for action in self.store.rows(
            "SELECT * FROM agent_actions WHERE phase=? AND state='pending' ORDER BY created_at,rowid",
            (PHASE,),
        ):
            try:
                if blocked(self.store) or self._live(action["experiment_id"]) is None:
                    continue
                if self.unsent.waiting(action["id"]):
                    continue
                # A turn that fresh quota refuses would claim its connection on every pass
                # only to stop at the dispatch gate, starving any turn bound to the same
                # connection. An unread quota is left to dispatch, which refreshes it first.
                if observed_denial(self.workflow.agent_pool.quota(eid=action["experiment_id"])):
                    self._hold_for_quota(action["experiment_id"])
                    continue
                self.workflow.propose_agent(
                    lambda slot, action=action: self.dispatch(slot, action),
                    role=role_for_phase(PHASE),
                    source_table="agent_actions",
                    row=action,
                    owner=experiment_owner(action["experiment_id"]),
                    priority=EXPERIMENT_PRIORITY,
                    any_lane=True,
                )
            except Exception as exc:
                # One unreadable experiment must not stop the pass or another role.
                log.warning("research dispatch unavailable for %s: %s", action["id"], _text(exc))

    def _hold_for_quota(self, eid):
        """Show a quota-held turn as held; dispatch clears it once quota admits the turn."""
        with self.store.tx() as db:
            changed = db.execute(
                "UPDATE experiments SET hold_reason='quota_hold' WHERE id=? AND hold_reason IS NULL",
                (eid,),
            ).rowcount
            if changed:
                self.store.emit(db, eid, "state_changed", {"hold_reason": "quota_hold"})

    def _experiment(self, eid):
        """The saved live contract 4 experiment, or None; terminal work is never offered."""
        try:
            experiment = self.store.experiment(eid)
        except KeyError:
            return None
        if (
            experiment["deleted_at"] is not None
            or experiment["phase"] in _TERMINAL_PHASES
            or (experiment["contract"] or {}).get("execution_contract") != 4
        ):
            return None
        return experiment

    async def _await_report(self, eid, result):
        """Let a done turn's queued report finish publishing before settlement checks it.

        ``update_report`` only queues a version and the engine loop publishes it, often
        just after the turn ends. Settling at once would reject the done turn for want
        of a published report and strand a finished experiment. Only a version already
        in flight is awaited, so a done turn that never reported still fails at once.
        """
        if not _ends_done(result):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.report_wait_seconds
        while True:
            exp = self.store.one("SELECT phase,deleted_at FROM experiments WHERE id=?", (eid,))
            if exp is None or exp["deleted_at"] is not None or exp["phase"] in _TERMINAL_PHASES:
                return
            states = {
                row["state"]
                for row in self.store.rows("SELECT state FROM report_versions WHERE experiment_id=?", (eid,))
            }
            if "ready" in states or not states & set(_REPORT_IN_FLIGHT):
                return
            if loop.time() >= deadline:
                log.warning("research turn for %s ended done before its report published", eid)
                return
            await asyncio.sleep(self.report_poll_seconds)

    def _live(self, eid):
        """The saved live experiment that is not paused or held by Autopilot, or None.

        A held Autopilot member (deferred, paused or out of scope) would only have its
        turn interrupted at once, and that requested interruption queues a follow-up,
        so starting it would loop. Its saved row waits until the hold lifts.
        """
        experiment = self._experiment(eid)
        if experiment is None or experiment["pause_agent"]:
            return None
        if self.workflow.research.service.authority(eid, PHASE, PHASE):
            return None
        return experiment

    def _unchanged(self, expected):
        """Re-read one saved action and refuse a row that moved after an await."""
        current = self.store.one("SELECT * FROM agent_actions WHERE id=?", (expected["id"],))
        if current is None:
            raise NeedsAttention("saved research action disappeared")
        action_obligations.check_expected(current, expected)
        return current

    @staticmethod
    def _thread(action, experiment):
        """The saved experiment thread to resume, refusing a different saved action thread."""
        if action["thread_id"] and experiment["thread_id"] and action["thread_id"] != experiment["thread_id"]:
            raise NeedsAttention("saved research action and experiment thread identities differ")
        return action["thread_id"] or experiment["thread_id"]

    def _context_full(self, eid, thread_id):
        # Use the latest settled research turn on this thread. Thread totals
        # count repeated inputs across calls and are not context occupancy.
        row = self.store.one(
            "SELECT usage.payload FROM agent_actions AS action LEFT JOIN agent_usage AS usage "
            "ON usage.action_id=action.id AND usage.thread_id=action.thread_id AND usage.turn_id=action.turn_id "
            "WHERE action.experiment_id=? AND action.phase=? AND action.thread_id=? AND action.state='completed' "
            "ORDER BY action.created_at DESC,action.rowid DESC LIMIT 1",
            (eid, PHASE, thread_id),
        )
        if row is None or row["payload"] is None:
            return False
        counters = json.loads(row["payload"])
        size = counters.get("model_context_window")
        last = counters.get("last_request", {}).get("totalTokens")
        return (
            type(size) is int
            and size > 0
            and type(last) is int
            and last * 100 >= size * _CONTEXT_THRESHOLD_PERCENT
        )

    async def dispatch(self, slot, action):
        """Start one saved research turn after every gate, then hand back its raw outcome."""
        expected = dict(action)
        eid = action["experiment_id"]
        private_prompt = False
        try:
            prompt = saved_prompt(action)
            await self.workflow.refresh_quota(slot)
            if blocked(self.store) or not self.workflow.agent_pool.quota(eid=eid).admitted:
                return
            if self._live(eid) is None:
                return
            # No shared or main-checkout fallback: only the named worktree is verified.
            workspace = Path(
                await self.workflow.finish_threaded(self.workflow.workspaces.branch_checkout, eid)
            )
            # Checkout runs Git, so re-read the row, pause and thread before a session.
            expected = self._unchanged(expected)
            experiment = self._live(eid)
            if experiment is None:
                return
            thread_id = self._thread(expected, experiment)
            saved_thread = experiment["thread_id"]
            # A follow-up, or a first turn seeded at the T5.1e cutover, fills its checkpoint.
            checkpoint = latest_checkpoint(self.store, eid)
            markdown = checkpoint["markdown"] if checkpoint else None
            seeded = False
            if thread_id is not None or markdown:
                rendered = with_checkpoint(prompt, markdown)
                seeded = bool(markdown and rendered != prompt)
                prompt = rendered
            # Never drop the old session when there is no checkpoint to carry forward.
            rotate = seeded and thread_id is not None and self._context_full(eid, thread_id)
            target = None if rotate else thread_id
            runtime_config = self.workflow.controller.session_config(eid)
            session_options = {"runtime_config": runtime_config} if runtime_config else {}
            resumed, _model = await slot.agent.session(target, workspace, writable=True, **session_options)
            if not resumed or (target is not None and resumed != target):
                raise NeedsAttention("the session did not return the expected research thread")
            if rotate and resumed == thread_id:
                raise NeedsAttention("research rotation did not return a new thread")
            self.workflow.agent_pool.remember_research_thread(slot, resumed)
            # The session is another await, so verify the exact worktree and thread again.
            if (
                Path(await self.workflow.finish_threaded(self.workflow.workspaces.branch_checkout, eid))
                != workspace
            ):
                raise NeedsAttention("the saved research worktree changed during the session")
            if blocked(self.store) or not self.workflow.agent_pool.quota(eid=eid).admitted:
                return
            expected = self._unchanged(expected)
            experiment = self._live(eid)
            if experiment is None:
                return
            if experiment["thread_id"] != saved_thread:
                raise NeedsAttention("the saved experiment thread changed during dispatch")
            with self.store.tx() as db:
                expected = action_obligations.expected_saved(db, expected)
                experiment = self._live(eid)
                if experiment is None or experiment["thread_id"] != saved_thread:
                    return
                expected = action_obligations.transition(
                    db,
                    action["id"],
                    action_obligations.dispatch_changes(resumed),
                    expected=expected,
                )
                db.execute("UPDATE experiments SET thread_id=? WHERE id=?", (resumed, eid))
                if experiment["hold_reason"] in ("quota_hold", HOLD) or (
                    experiment["hold_reason"] == "agent_dispatch_uncertain"
                    and experiment["error"] == wakeups.NOT_STARTED
                ):
                    # Quota admitted this turn, or a proven-absent turn's thread resumed:
                    # the earlier hold no longer applies.
                    db.execute("UPDATE experiments SET hold_reason=NULL WHERE id=?", (eid,))
                    self.store.emit(db, eid, "state_changed", {"hold_reason": None})
                self.store.emit(
                    db,
                    eid,
                    "agent_dispatch_intent",
                    {
                        "action_id": action["id"],
                        "phase": PHASE,
                        "thread_id": resumed,
                        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                        **({"rotated_from_thread_id": thread_id} if rotate else {}),
                    },
                )
            self.unsent.started(action["id"])
            private_prompt = seeded
            turn_id = await slot.agent.begin(
                resumed, prompt, TurnEnd.model_json_schema(), workspace=workspace
            )
            with self.store.tx() as db:
                expected = action_obligations.transition(
                    db, action["id"], action_obligations.turn_changes(turn_id), expected=expected
                )
                self.store.emit(
                    db, eid, "agent_turn_started", {"action_id": action["id"], "turn_id": turn_id}
                )
            try:
                result = await slot.agent.finish(resumed, turn_id)
            except TerminalTurnError as exc:
                # The exact turn is confirmed terminal, e.g. interrupted for a quota hold:
                # settlement records a known failure instead of an uncertain outcome.
                result = exc
            await self._await_report(eid, result)
            saved = self.store.one("SELECT * FROM agent_actions WHERE id=?", (action["id"],))
            if saved is None:
                raise NeedsAttention("saved research action disappeared before completion")
            # The callback sees the exact action this turn belongs to, never a row
            # that a later owner settled or superseded while the turn ran.
            action_obligations.check_expected(saved, expected, compare_result=True)
            await self.complete(saved, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The saved row may later be overwritten by readback; keep the cause in the log.
            log.warning("research dispatch of action %s raised %s: %s", action["id"], type(exc).__name__, exc)
            current = self.store.one("SELECT * FROM agent_actions WHERE id=?", (action["id"],))
            if current is None or current["state"] not in ("pending", "dispatching", "running"):
                return
            # An unsent prerequisite keeps the row queued for a later pass; a turn
            # whose response was lost is durably uncertain and is never retried here.
            state = "uncertain" if current["state"] in ("dispatching", "running") else "pending"
            # A runtime exception can include the supplied input; never persist it
            # when it may quote private notebook text.
            error = (
                "Research dispatch with a private checkpoint needs inspection"
                if private_prompt
                else _text(exc)
            )
            self.workflow._action_state(action["id"], state, error=error, expected=current)
            if state == "pending":
                self.unsent.failed(self.store, action, error)
