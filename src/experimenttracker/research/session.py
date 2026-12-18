"""C7 research session: queue one bounded turn per experiment.

The helpers are inert. Each records one research action, its obligation and the queue
event in one transaction, and never starts a turn, creates a Codex thread or
dispatches work. A settled, failed or uncertain action still counts as the
experiment's one first turn, so a replay or a reopened store never queues another.

``follow_up_turn`` is the first wake source: the exact saved owner answer of a
contract 4 question. It queues one follow-up only after that answer's coalescing
window has closed and the preceding research turn has settled, binding the due
wakeup and clearing the saved request in that same transaction. The answer text goes
only into the bounded prompt, which the projection never publishes, and no answer
text is emitted in an event. The private checkpoint Markdown is deliberately not
inlined into the saved action input, so the saved action record carries neither
notebook text nor a copy of it.

A turn the runtime confirmed interrupted or failed (``wakeups.interrupted_turn``) is
also a settled predecessor: its thread resumes with one event line naming the
interruption, alongside any due evidence. The new turn is a fresh action with its own
prompt, never a replay of the interrupted one; tool calls carry request IDs, so a
call the interrupted turn already made is never applied twice. Dispatch admits it
only under fresh quota and while the experiment is not paused.
"""

import json
from uuid import uuid4

from .. import agent_conventions, autopilot_policy, clock
from ..core import action_obligations, job_obligations, request_obligations
from ..maintenance import blocked
from . import result_tool, wakeups
from .prompt import DEFERRED_CHECKPOINT, turn_prompt
from .tools import project_instructions

_TERMINAL_PHASES = frozenset({"complete", "failed", "cancelled"})
_RESEARCH_PHASE = "research"
_TERMINAL_ACTION_STATES = frozenset({"completed", "failed", "cancelled"})


def _owner_constraints(db, contract):
    """Return the project instructions saved now; each queued turn reads them afresh."""
    instructions = project_instructions(db, contract)
    return [instructions] if instructions.strip() else []


def _saved_experiment(db, eid):
    """The saved live, unpaused contract 4 experiment, or ``None`` for anything else."""
    row = db.execute(
        "SELECT id,brief,contract,phase,deleted_at,pause_agent,pending_request,evidence_revision,thread_id "
        "FROM experiments WHERE id=?",
        (eid,),
    ).fetchone()
    if row is None:
        return None
    experiment = dict(row)
    contract = json.loads(experiment["contract"])
    if (
        experiment["deleted_at"] is not None
        or experiment["phase"] in _TERMINAL_PHASES
        or experiment["pause_agent"]
        or contract.get("execution_contract") != 4
        or autopilot_policy.lead_hold(db, contract)
    ):
        return None
    experiment["contract"] = contract
    return experiment


def _settled_predecessor(db, experiment):
    """The latest saved research action when all earlier turns are terminal."""
    rows = db.execute(
        "SELECT id,state,result,error,thread_id,turn_id FROM agent_actions WHERE experiment_id=? AND phase=? "
        "ORDER BY created_at DESC,rowid DESC",
        (experiment["id"], _RESEARCH_PHASE),
    ).fetchall()
    if not rows:
        return None
    if any(row["state"] not in _TERMINAL_ACTION_STATES for row in rows[1:]):
        return None
    predecessor = dict(rows[0])
    pending = experiment["pending_request"]
    if wakeups.settled_answer_predecessor(predecessor, json.loads(pending) if pending else None):
        return predecessor
    return None


def _saved_answer(experiment, predecessor):
    """The answered request asked by the settled predecessor, or ``None``."""
    value = experiment["pending_request"]
    pending = json.loads(value) if value else None
    if not isinstance(pending, dict) or pending.get("action_id") != predecessor["id"]:
        return None
    if pending.get("rpc_id") is not None or pending.get("expired"):
        return None
    answer = pending.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        return None
    return pending, answer


def _answer_line(pending, answer):
    """One prompt line naming the saved question and its attributed answer."""
    if (pending.get("answer_source") or {}).get("kind") == "orchestrator":
        return f"Project orchestrator answer to request {pending['id']}: {answer}"
    questions = (pending.get("params") or {}).get("questions") or []
    question = questions[0].get("question") if questions else None
    subject = (
        question.strip() if isinstance(question, str) and question.strip() else f"request {pending['id']}"
    )
    return f"Owner answer to {subject}: {answer}"


def first_turn(store, eid):
    """Queue one initial research action for an active contract 4 experiment.

    Returns the saved pending action, or ``None`` when the experiment is missing,
    deleted, terminal, not exactly contract 4, or already has a first turn. The
    saved row keeps its thread and turn IDs empty until a real dispatch records
    them.
    """
    with store.tx() as db:
        row = db.execute(
            "SELECT id,brief,contract,phase,deleted_at,evidence_revision FROM experiments WHERE id=?",
            (eid,),
        ).fetchone()
        if row is None:
            return None
        experiment = dict(row)
        contract = json.loads(experiment["contract"])
        if (
            experiment["deleted_at"] is not None
            or experiment["phase"] in _TERMINAL_PHASES
            or contract.get("execution_contract") != 4
            or autopilot_policy.lead_hold(db, contract)
        ):
            return None
        experiment["contract"] = contract
        if db.execute(
            "SELECT 1 FROM agent_actions WHERE experiment_id=? AND phase=?", (eid, _RESEARCH_PHASE)
        ).fetchone():
            return None
        # A lead created at the T5.1e cutover starts from its seeded checkpoint.
        seeded = db.execute(
            "SELECT 1 FROM events WHERE experiment_id=? AND kind='research_checkpoint_saved'", (eid,)
        ).fetchone()
        return _queue(
            store,
            db,
            experiment,
            _owner_constraints(db, contract),
            checkpoint=DEFERRED_CHECKPOINT if seeded else None,
        )


def _queue(
    store,
    db,
    experiment,
    owner_constraints,
    events=(),
    checkpoint=None,
    thread_id=None,
    owner_approval=None,
    orchestrator_approval=None,
):
    """Save one pending research action for this experiment and return it."""
    eid = experiment["id"]
    action_id = str(uuid4())
    # A lead turn sees its run's bounded status and snapshots the run's control revision.
    lead = autopilot_policy.lead_run_id(experiment["contract"])
    control_revision = project_status = ledger = None
    guidance = ""
    if lead:
        control_revision = db.execute(
            "SELECT control_revision FROM autopilot_runs WHERE id=?", (lead,)
        ).fetchone()["control_revision"]
        project_status = autopilot_policy.project_status(db, lead)
        guidance, ledger = autopilot_policy.lead_context(db, lead)
    prompt = turn_prompt(
        brief=experiment["brief"],
        owner_constraints=owner_constraints,
        checkpoint=checkpoint,
        events=events,
        action_id=action_id,
        owner_approval=owner_approval,
        orchestrator_approval=orchestrator_approval,
        project_status=project_status,
        lead_guidance=guidance,
        ledger=ledger,
        # The backend commits a named branch worktree; an agent commit would block settlement.
        worktree_conventions=agent_conventions.worktree_conventions(
            bool(experiment["contract"].get("branch_workspace"))
        ),
    )
    now = clock.now()
    db.execute(
        "INSERT INTO agent_actions"
        "(id,experiment_id,phase,evidence_revision,state,thread_id,input,created_at,updated_at,"
        "autopilot_control_revision) VALUES(?,?,?,?,'pending',?,?,?,?,?)",
        (
            action_id,
            eid,
            _RESEARCH_PHASE,
            experiment["evidence_revision"],
            thread_id,
            prompt,
            now,
            now,
            control_revision,
        ),
    )
    action_obligations.sync_action(db, action_id)
    store.emit(db, eid, "agent_action_queued", {"phase": _RESEARCH_PHASE, "action_id": action_id})
    return dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action_id,)).fetchone())


def _continue_turn(store, db, experiment, predecessor):
    """Queue from a settled result, never from the presence of unrelated wakeups."""
    if (
        experiment["pending_request"]
        or not predecessor["turn_id"]
        or not predecessor["thread_id"]
        or predecessor["thread_id"] != experiment["thread_id"]
    ):
        return None
    try:
        result = json.loads(predecessor["result"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(result, dict) or result.get("status") != "continue":
        return None
    return _queue(
        store,
        db,
        experiment,
        _owner_constraints(db, experiment["contract"]),
        checkpoint=DEFERRED_CHECKPOINT,
        thread_id=predecessor["thread_id"],
    )


def _automatic_result(db, eid, intent_id, job):
    """How a successful job's declared result was registered, for its event line."""
    if job["state"] != "complete":
        return ""
    if job["error"]:
        return f"; {job['error']}"
    receipt = result_tool.automatic_receipt(db, eid, intent_id)
    if receipt is None:
        return ""
    return f"; result {receipt['source']} registered automatically as request_id {receipt['request_id']}"


def _job_events(db, experiment, predecessor, due):
    thread = predecessor["thread_id"]
    # A turn proven never started has no turn identity, but its thread is intact.
    started = predecessor["turn_id"] or wakeups.not_started_turn(predecessor)
    if not started or not thread or thread != experiment["thread_id"]:
        return [], []
    events, bind = [], []
    for item in due:
        if item["event"] == wakeups.RESEARCH_TIMER:
            if item["source_id"] != predecessor["id"]:
                continue
            events.append(f"Timer due for completed research action {predecessor['id']}")
            bind.append(item["wakeup_id"])
            continue
        if item["event"] == wakeups.PROJECT_UPDATE:
            lead = autopilot_policy.lead_run_id(experiment["contract"])
            if lead:
                events.append(autopilot_policy.update_line(db, lead, item["source_id"]))
                bind.append(item["wakeup_id"])
            continue
        if item["event"] != wakeups.JOB_TERMINAL:
            continue
        job = db.execute(
            "SELECT state,exit_code,job_id,scheduler_state,error FROM jobs WHERE experiment_id=? "
            "AND intent_id=? AND state IN ('complete','failed','cancelled')",
            (experiment["id"], item["source_id"]),
        ).fetchone()
        if job is None:
            continue
        if job["job_id"] is not None:
            line = f"Job {item['source_id']}: {job['state']} (exit {job['exit_code'] or 'unknown'})"
            events.append(line + _automatic_result(db, experiment["id"], item["source_id"], job))
        elif job_obligations.not_submitted(job):
            events.append(f"Job {item['source_id']}: confirmed not submitted after accounting lag")
        else:
            continue
        bind.append(item["wakeup_id"])
    return events, bind


def _interruption_line(predecessor):
    """One prompt line naming the interrupted turn and its saved terminal error."""
    return (
        f"Research turn {predecessor['id']} ended before its turn end ({predecessor['error'][:200]}). "
        "Resume its work on this thread. Check saved state (job_status, the worktree) before "
        "repeating a tool call; a request_id already used is never applied twice."
    )


def follow_up_turn(store, eid, *, now=None):
    """Queue from a settled decision or due evidence; bind each consumed wake atomically."""
    now = clock.now() if now is None else now
    due = wakeups.due(store, eid, now=now)
    with store.tx() as db:
        if blocked(store):
            return None
        # The C3 blocked-phase resume flow is independent of the maintenance hold;
        # never use a C4 answer to bypass its saved blocked action.
        if db.execute(
            "SELECT 1 FROM experiments WHERE id=? AND hold_reason LIKE '%resume_blocked%'", (eid,)
        ).fetchone():
            return None
        experiment = _saved_experiment(db, eid)
        if experiment is None:
            return None
        predecessor = _settled_predecessor(db, experiment)
        if predecessor is None:
            return None
        events, bind = _job_events(db, experiment, predecessor, due)
        pending = owner_approval = orchestrator_approval = None
        if experiment["pending_request"]:
            answered = _saved_answer(experiment, predecessor)
            if answered is None:
                return None
            pending, answer = answered
            source = pending.get("answer_source") or {}
            event_kind = (
                wakeups.ORCHESTRATOR_APPROVAL
                if source.get("kind") == "orchestrator" and pending.get("kind") == "approval"
                else wakeups.OWNER_REQUEST_ANSWERED
            )
            answer_ids = [
                item["wakeup_id"]
                for item in due
                if item["event"] == event_kind and item["source_id"] == pending["id"]
            ]
            if not answer_ids:
                return None
            bind.extend(answer_ids)
            objective = (pending.get("params") or {}).get("objective")
            if source.get("kind") == "orchestrator" and pending.get("kind") == "approval":
                from .autopilot_approval import approved as orchestrator_approved

                if orchestrator_approved(store, eid, pending["id"], objective, db=db) is not None:
                    orchestrator_approval = (pending["id"], objective)
                else:
                    events.append(
                        "The saved project-orchestrator approval is no longer current. "
                        "Do not treat it as authorization; request a new approval for this objective."
                    )
            elif pending.get("kind") == "approval" and isinstance(objective, str):
                owner_approval = (pending["id"], objective, answer)
                if answer == "decline" and pending.get("answer_reason"):
                    events.append(
                        f"Owner reason for declining approval {pending['id']}: {pending['answer_reason']}"
                    )
            else:
                events.append(_answer_line(pending, answer))
        guidance = None
        # Reserve the bounded prompt's event budget for already-due wake evidence.
        if (
            not bind
            and predecessor["turn_id"]
            and predecessor["thread_id"]
            and (predecessor["thread_id"] == experiment["thread_id"])
        ):
            guidance = db.execute(
                "SELECT request_id,text FROM steering WHERE experiment_id=? AND mode='later' AND state='pending' "
                "ORDER BY created_at,rowid LIMIT 1",
                (eid,),
            ).fetchone()
        # New evidence always resumes an interrupted thread; on its own, the
        # interruption resumes only within the bound on repeated runtime failures.
        interrupted = wakeups.interrupted_turn(predecessor)
        if not bind and not guidance and not (interrupted and wakeups.resumes_interrupted(db, eid)):
            return _continue_turn(store, db, experiment, predecessor)
        if guidance:
            events.append(f"Owner steering: {guidance['text']}")
        if interrupted:
            events.append(_interruption_line(predecessor))
        if wakeups.unpublished_report_turn(predecessor):
            events.append(
                f"Research turn {predecessor['id']} ended done before its report had published, so "
                "the experiment was not closed. Check the saved report and results before repeating "
                "any work; end done once a report is published."
            )
        if wakeups.unresolved_done_turn(predecessor):
            events.append(
                f"Research turn {predecessor['id']} ended done while a job or owner decision was "
                "still unresolved, so the experiment was not closed. Check job_status and the saved "
                "report before repeating any work; end done once nothing is unresolved."
            )
        if wakeups.not_started_turn(predecessor):
            # Only new evidence resumes the thread; the absent turn's prompt is never copied.
            events.append(
                f"Research turn {predecessor['id']} was never started as its own turn. Check saved "
                "state (project_status, the ledger, job_status) before repeating its work."
            )
        action = _queue(
            store,
            db,
            experiment,
            _owner_constraints(db, experiment["contract"]),
            events=events,
            checkpoint=DEFERRED_CHECKPOINT,
            thread_id=experiment["thread_id"],
            owner_approval=owner_approval,
            orchestrator_approval=orchestrator_approval,
        )
        wakeups.consume(store, eid, bind, action["id"], db=db, now=now)
        wakeups.supersede_timer(db, eid, predecessor["id"])
        if guidance:
            db.execute(
                "UPDATE steering SET state='applied',applied_at=? WHERE request_id=? AND state='pending'",
                (now, guidance["request_id"]),
            )
            store.emit(db, eid, "steering_applied", {"request_ids": [guidance["request_id"]]})
        if pending is not None:
            db.execute("UPDATE experiments SET pending_request=NULL WHERE id=?", (eid,))
            request_obligations.sync_request(db, eid, before=pending)
        return action
