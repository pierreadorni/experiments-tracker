"""C7 turn-end settlement: one exact research turn, one saved outcome and commit.

``complete`` accepts only a saved contract 4 research action whose thread and turn
identities still match the caller's snapshot, validates the turn end against saved
evidence, commits the named worktree once with an action-specific message, then
settles the action and its existing obligation in one transaction. It never starts or
retries a turn or reads a contract 3 stage result. A valid ``done`` completes the
experiment and may queue C6 integration in the same transaction.
The commit reuses ``Workspaces.commit_branch`` and its intent/settled events: a
settled receipt is reused without a second commit; an unsettled intent is reconciled
from Git by ``commit_branch`` while it is the latest workspace event, and is otherwise
left for inspection; it is never replayed. An intent ``commit_branch`` abandoned
because Git proved it never committed is not a receipt. Terminal, cancelled and deleted experiments
settle their exact raw outcome without committing. A ``TerminalTurnError`` is the
runtime's confirmed terminal status of the exact turn (interrupted, failed or an
invalid end), so it settles as a known failure, never as uncertainty; an
interrupted turn's thread then resumes through ``session.follow_up_turn``.
"""

import asyncio
import functools
import json

from pydantic import ValidationError

from .. import autopilot_policy, strategist
from ..codex_client import NeedsAttention, TerminalTurnError
from ..core import action_obligations
from ..store import encode
from . import wakeups
from .prompt import TurnEnd, TurnEvidence, timer_delay, validate_turn_end

PHASE = "research"
_COMMIT_PREFIX = "Research turn "
_ACTIVE_JOB_STATES = ("submitting", "submitted", "agent")
_TERMINAL_PHASES = frozenset({"complete", "failed", "cancelled"})
_LIVE_STATES = frozenset({"dispatching", "running", "uncertain"})
_ADOPTING_STATES = frozenset({"dispatching", "uncertain"})
_WORKSPACE_EVENTS = ("workspace_commit_intent", "workspace_commit_settled")


def commit_message(action_id):
    return f"{_COMMIT_PREFIX}{action_id}"


def _saved_action(store, expected):
    current = store.one("SELECT * FROM agent_actions WHERE id=?", (expected["id"],))
    if current is None:
        raise NeedsAttention("saved research action disappeared before settlement")
    action_obligations.check_expected(current, expected)
    return current


def _contract_four(store, expected):
    try:
        experiment = store.experiment(expected["experiment_id"])
    except KeyError:
        raise NeedsAttention("saved research experiment disappeared before settlement") from None
    if (experiment["contract"] or {}).get("execution_contract") != 4:
        raise NeedsAttention("a saved contract 3 action is not a research turn")
    if experiment["thread_id"] != expected["thread_id"]:
        raise NeedsAttention("saved experiment thread differs from the research action")
    return experiment


def _terminal(experiment):
    return experiment["deleted_at"] is not None or experiment["phase"] in _TERMINAL_PHASES


def _turn_identity(action, recovered_turn_id):
    if action["phase"] != PHASE:
        raise NeedsAttention("saved action is not a research turn")
    if action["state"] not in _LIVE_STATES:
        raise NeedsAttention("saved research action is not live")
    if not action["thread_id"]:
        raise NeedsAttention("saved research action has no exact thread identity")
    saved = action["turn_id"]
    if recovered_turn_id is None:
        if not saved:
            raise NeedsAttention("saved research action has no exact turn identity")
        return saved
    if not isinstance(recovered_turn_id, str) or not recovered_turn_id.strip():
        raise NeedsAttention("a read-back turn identity must be a non-empty string")
    if saved is not None and saved != recovered_turn_id:
        raise NeedsAttention("read-back turn differs from the saved research turn")
    if saved is None:
        if action["state"] not in _ADOPTING_STATES:
            raise NeedsAttention("a running research action cannot adopt a different turn")
        return recovered_turn_id
    return saved


def _request_evidence(db, experiment, action_id):
    """A request may be answered while its asking turn is still settling."""
    pending = experiment["pending_request"]
    if not (
        isinstance(pending, dict)
        and isinstance(pending.get("id"), str)
        and pending["id"]
        and not pending.get("expired")
    ):
        return False
    row = db.execute(
        "SELECT state FROM obligations WHERE experiment_id=? AND owner IN ('owner','agent') "
        "AND kind IN ('owner_answer','owner_approval') AND target=? "
        "AND state IN ('open','satisfied') LIMIT 1",
        (experiment["id"], f"{experiment['id']}:{pending['id']}"),
    ).fetchone()
    if row is None:
        return False
    if not pending.get("answer"):
        return row["state"] == "open"
    return (
        row["state"] == "satisfied"
        and pending.get("rpc_id") is None
        and pending.get("action_id") == action_id
    )


def _active_job(db, eid):
    return db.execute(
        "SELECT 1 FROM jobs WHERE experiment_id=? AND state IN (?,?,?) LIMIT 1",
        (eid, *_ACTIVE_JOB_STATES),
    ).fetchone()


def _evidence(db, experiment, action_id, *, timer=False):
    """Observe the saved conditions C7 requires, including an explicitly parsed timer."""
    eid = experiment["id"]
    active = _active_job(db, eid)
    question = _request_evidence(db, experiment, action_id)
    report = db.execute(
        "SELECT 1 FROM report_versions WHERE experiment_id=? AND state='ready' LIMIT 1", (eid,)
    ).fetchone()
    return TurnEvidence(
        active_jobs=1 if active else 0,
        pending_answers=1 if question else 0,
        open_ask_owner=question,
        published_report=report is not None,
        validated_timer=timer,
    )


def _validate_saved_end(db, turn, experiment, action_id):
    delay = timer_delay(turn.next)
    if delay is not None and turn.status != "wait":
        raise ValueError("timer is valid only with status wait")
    evidence = _evidence(db, experiment, action_id, timer=delay is not None)
    validate_turn_end(turn, evidence)
    if turn.status == "done" and (
        evidence.active_jobs
        or (experiment["pending_request"] and not experiment["pending_request"].get("answer"))
    ):
        raise ValueError("done research turn cannot complete with unresolved jobs or owner decisions")


def _turn_end(raw_result):
    if isinstance(raw_result, dict):
        return TurnEnd.model_validate(raw_result)
    if isinstance(raw_result, str):
        return TurnEnd.model_validate_json(raw_result)
    raise ValueError("a research turn end must be an object or JSON object text")


def _raw_result(raw_result):
    if isinstance(raw_result, str):
        return raw_result
    try:
        return encode(raw_result)
    except (TypeError, ValueError):
        return str(raw_result)


def _commit_receipt(store, eid, message):
    """Return the one settled commit for this action, or ``None`` when ``commit_branch`` decides.

    ``None`` means no commit was attempted, or this action's unsettled intent is still the
    latest workspace event, which ``commit_branch`` reconciles from Git: it adopts the
    exact backend commit, commits on top of agent commits that prove the earlier
    attempt never committed, and refuses anything else.
    """
    intents, settled, last = {}, {}, None
    for row in store.rows(
        "SELECT kind,payload FROM events WHERE experiment_id=? AND kind IN (?,?) ORDER BY seq",
        (eid, *_WORKSPACE_EVENTS),
    ):
        payload = json.loads(row["payload"])
        last = payload["id"] if row["kind"] == "workspace_commit_intent" else None
        if row["kind"] == "workspace_commit_intent":
            intents[payload["id"]] = payload
        else:
            settled.setdefault(payload["id"], []).append(payload)
    # An abandoned intent provably never committed; it is no receipt of this action.
    abandoned = {key for key, rows in settled.items() if any(row.get("abandoned") for row in rows)}
    matches = [
        payload
        for key, payload in intents.items()
        if payload.get("message") == message and key not in abandoned
    ]
    if len(matches) > 1:
        raise NeedsAttention("multiple workspace commit receipts exist for the research action")
    if not matches:
        return None
    receipts = settled.get(matches[0]["id"], [])
    if len(receipts) > 1:
        raise NeedsAttention("multiple settled workspace receipts exist for the research action")
    if receipts:
        return receipts[0]["commit"]
    if last == matches[0]["id"]:
        return None
    raise NeedsAttention("the research turn's workspace commit outcome needs inspection")


async def _commit(workflow, eid, action_id):
    message = commit_message(action_id)
    receipt = _commit_receipt(workflow.store, eid, message)
    if receipt is not None:
        return receipt
    # commit_branch records its workspace intent and runs Git; keep the wait off the loop.
    outcome = await workflow.finish_threaded(
        functools.partial(workflow.workspaces.commit_branch, adopt_agent_commits=True), eid, message
    )
    return outcome["commit"]


def _save_turn_identity(store, expected, turn_id):
    """Persist a read-back turn even though the Git outcome still needs inspection."""
    with store.tx() as db:
        current = action_obligations.expected_saved(db, expected)
        action_obligations.transition(
            db, expected["id"], {"turn_id": turn_id}, before=current, expected=expected
        )
        store.emit(
            db,
            expected["experiment_id"],
            "agent_action_changed",
            {"action_id": expected["id"], "state": current["state"]},
        )


def terminal_error(action, exc):
    """The saved error of a confirmed terminal turn, naming an interruption we requested."""
    message = " ".join(str(exc).split())
    reason = action.get("interrupt_reason")
    if reason and message.startswith("turn interrupted:"):
        return f"turn interrupted: {reason}"
    return message[:1800]


def _experiment_in_tx(db, eid):
    row = db.execute(
        "SELECT id,phase,deleted_at,thread_id,pending_request FROM experiments WHERE id=?", (eid,)
    ).fetchone()
    if row is None:
        raise NeedsAttention("saved research experiment disappeared during settlement")
    experiment = dict(row)
    experiment["pending_request"] = (
        json.loads(experiment["pending_request"]) if experiment["pending_request"] else None
    )
    return experiment


def _lead_failure(db, eid, action_id):
    """Whether a just-failed turn is a failure the Autopilot lead acts on.

    An interrupted turn that resumes on its thread, or that ended with its own
    terminal experiment, is not; any other failed turn is.
    """
    row = db.execute(
        "SELECT state,error,thread_id,turn_id FROM agent_actions WHERE id=?", (action_id,)
    ).fetchone()
    if not wakeups.interrupted_turn(row):
        return True
    return not _terminal(_experiment_in_tx(db, eid)) and not wakeups.resumes_interrupted(db, eid)


def _early_lead_done(store, db, expected):
    """Keep an Autopilot lead working when it ends with ``done`` before its run may finish.

    The turn stays completed and the lead stays in research. While the paper is being
    written, ``done`` on an unreviewed version asks for its review, whose note wakes the
    lead. Otherwise it is woken once; a second ``done`` in a row waits for the next event.
    """
    eid = expected["experiment_id"]
    row = db.execute(
        "SELECT json_extract(contract,'$.autopilot_lead.run_id') AS run_id FROM experiments WHERE id=?",
        (eid,),
    ).fetchone()
    if row is None or row["run_id"] is None or autopilot_policy.lead_may_finish(db, row["run_id"]):
        return False
    store.emit(db, eid, "autopilot_lead_done_refused", {"action_id": expected["id"]})
    if strategist.awaiting_review(db, row["run_id"]):
        return True
    previous = db.execute(
        "SELECT result FROM agent_actions WHERE experiment_id=? AND id!=? AND phase='research' AND state='completed' "
        # A Strategist note in between is new work, so the next done is not a repeat.
        "AND created_at>COALESCE((SELECT MAX(updated_at) FROM agent_actions WHERE experiment_id=? "
        "AND phase='strategist' AND state='completed'),0) ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (eid, expected["id"], eid),
    ).fetchone()
    if not (previous and json.loads(previous["result"] or "{}").get("status") == "done"):
        wakeups.project_update(store, db, row["run_id"], f"early_done:{expected['id']}")
    return True


def _settle(store, expected, *, turn_id, state, result, error, turn=None):
    changes = {"state": state, "result": result, "error": error}
    if turn_id != expected["turn_id"]:
        changes["turn_id"] = turn_id
    with store.tx() as db:
        current = action_obligations.expected_saved(db, expected)
        if turn is not None:
            experiment = _experiment_in_tx(db, expected["experiment_id"])
            # Git awaited after validation: recheck the live experiment and its evidence.
            if not _terminal(experiment):
                if experiment["thread_id"] != expected["thread_id"]:
                    raise NeedsAttention("saved experiment thread changed during the turn commit")
                try:
                    _validate_saved_end(db, turn, experiment, expected["id"])
                except ValueError as exc:
                    raise NeedsAttention(
                        f"saved research evidence changed during the turn commit: {exc}"
                    ) from None
        action_obligations.transition(db, expected["id"], changes, before=current, expected=expected)
        if turn is not None and turn.status == "wait":
            delay = timer_delay(turn.next)
            if delay is not None and not _terminal(experiment) and _active_job(db, experiment["id"]):
                # An active job's terminal wake already resumes this turn; a timer would
                # only spend a turn early. Keep the accepted result and say it was ignored.
                store.emit(
                    db,
                    expected["experiment_id"],
                    "research_timer_ignored",
                    {"action_id": expected["id"], "delay": delay, "reason": "active_job"},
                )
            elif delay is not None and not _terminal(experiment):
                wakeups.record(
                    store,
                    expected["experiment_id"],
                    wakeups.RESEARCH_TIMER,
                    expected["id"],
                    delay=delay,
                    db=db,
                )
        eid = expected["experiment_id"]
        if state == "failed" and _lead_failure(db, eid, expected["id"]):
            # A failed member turn needs its Autopilot lead; any other experiment is skipped.
            wakeups.member_update(store, db, eid, f"failed:{eid}:{expected['id']}")
        if (
            turn is not None
            and turn.status == "done"
            and not _terminal(experiment)
            and not _early_lead_done(store, db, expected)
        ):
            db.execute(
                "UPDATE experiments SET phase='complete' WHERE id=? AND phase NOT IN ('cancelled','complete','failed') AND deleted_at IS NULL",
                (eid,),
            )
            store.emit(db, eid, "state_changed", {"phase": "complete"})
            wakeups.member_update(store, db, eid, f"complete:{eid}")
            if turn.integrate is not None and turn.integrate.value:
                store.request_completion_integration(expected["experiment_id"], _db=db)
        store.emit(
            db,
            expected["experiment_id"],
            "agent_action_changed",
            {"action_id": expected["id"], "state": state},
        )
    return store.one("SELECT * FROM agent_actions WHERE id=?", (expected["id"],))


async def complete(workflow, expected_action, raw_result, *, recovered_turn_id=None):
    """Settle one exact saved research turn and return its saved action row.

    A changed row, non-contract 4 experiment, different experiment thread or different
    read-back turn refuses before any effect. Invalid evidence, or a ``TerminalTurnError``
    raw outcome, settles the action as failed without a commit and keeps its thread and
    turn. A terminal, cancelled or deleted experiment saves its exact raw outcome
    without committing. A valid live result is committed, rechecked in the final
    transaction and settled atomically; Git runs in a worker thread.
    """
    store = workflow.store
    expected = _saved_action(store, expected_action)
    experiment = _contract_four(store, expected)
    turn_id = _turn_identity(expected, recovered_turn_id)
    if isinstance(raw_result, TerminalTurnError):
        # The runtime confirmed this exact turn ended without a result: a known failure.
        return _settle(
            store,
            expected,
            turn_id=turn_id,
            state="failed",
            result=None,
            error=terminal_error(expected, raw_result),
        )
    try:
        turn = _turn_end(raw_result)
    except (ValidationError, ValueError, TypeError) as exc:
        return _settle(
            store,
            expected,
            turn_id=turn_id,
            state="failed",
            result=_raw_result(raw_result),
            error=f"research turn end rejected: {exc}",
        )
    if _terminal(experiment):
        return _settle(
            store,
            expected,
            turn_id=turn_id,
            state="completed",
            result=_raw_result(raw_result),
            error=None,
        )
    try:
        with store.tx() as db:
            _validate_saved_end(db, turn, _experiment_in_tx(db, experiment["id"]), expected["id"])
    except ValueError as exc:
        return _settle(
            store,
            expected,
            turn_id=turn_id,
            state="failed",
            result=_raw_result(raw_result),
            error=f"research turn end rejected: {exc}",
        )
    try:
        await _commit(workflow, expected["experiment_id"], expected["id"])
    except (Exception, asyncio.CancelledError):
        if turn_id != expected["turn_id"]:
            _save_turn_identity(store, expected, turn_id)
        raise
    # Git and the receipt check awaited; refuse a row that moved while they ran.
    return _settle(
        store,
        expected,
        turn_id=turn_id,
        state="completed",
        result=encode(turn.model_dump()),
        error=None,
        turn=turn,
    )
