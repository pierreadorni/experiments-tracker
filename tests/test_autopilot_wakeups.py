"""T5.1d: run events wake the Autopilot lead with one debounced ``project_update``."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from helpers import seed_saved_contract4
from scenario import FakeClock
from test_iteration_autopilot import action as lead_action
from test_iteration_autopilot import activated, command, policy
from test_research_wakeups import saved_job

from experimenttracker.autopilot import Autopilot
from experimenttracker.autopilot_budget import WEEK
from experimenttracker.autopilot_policy import lead_id
from experimenttracker.research import settlement, wakeups
from experimenttracker.research.owner_tool import AskOwnerQuestion, ask_owner
from experimenttracker.research.session import first_turn, follow_up_turn
from experimenttracker.store import Conflict, Store, encode


def settled_lead(runtime, monkeypatch):
    """An active run whose lead finished one turn waiting for project updates."""
    service, run = activated(runtime, monkeypatch)
    store, lead = service.store, lead_id(run["id"])
    action = first_turn(store, lead)
    with store.tx() as db:
        db.execute("UPDATE experiments SET thread_id='lead-thread' WHERE id=?", (lead,))
        db.execute(
            "UPDATE agent_actions SET state='completed',thread_id='lead-thread',turn_id='lead-turn',result=? "
            "WHERE id=?",
            (encode({"status": "wait", "summary": "Waiting", "next": "member updates"}), action["id"]),
        )
    clock = FakeClock()
    clock.wall = 1_000_000
    clock.install(monkeypatch)
    return service, run, lead, clock


def member(service, run):
    """A member experiment with a running research turn."""
    store = service.store
    eid = seed_saved_contract4(store, "Synthetic member fixture")
    action_id = str(uuid4())
    with store.tx() as db:
        db.execute("UPDATE experiments SET thread_id='member-thread' WHERE id=?", (eid,))
        db.execute(
            "INSERT INTO autopilot_members VALUES(?,?,?,'question','exploration','test',0,1,0,NULL,'[]',?)",
            (eid, run["id"], "test-project", 1_000_000),
        )
        db.execute(
            "INSERT INTO agent_actions(id,experiment_id,phase,evidence_revision,state,thread_id,turn_id,input,"
            "created_at,updated_at) VALUES(?,?,'research',0,'running','member-thread','member-turn','{}',"
            "1000000,1000000)",
            (action_id, eid),
        )
    return eid, store.one("SELECT * FROM agent_actions WHERE id=?", (action_id,))


def updates(store, lead):
    return {
        json.loads(row["reason"])["source_id"]: row
        for row in store.rows(
            "SELECT * FROM agent_wakeups WHERE experiment_id=? AND json_extract(reason,'$.event')=?",
            (lead, wakeups.PROJECT_UPDATE),
        )
    }


def test_a_burst_of_member_events_costs_one_debounced_lead_turn(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    store = service.store
    approving, approving_action = member(service, run)
    failing, failing_action = member(service, run)
    request_id = str(uuid4())
    ask_owner(
        store,
        approving_action,
        AskOwnerQuestion(
            request_id=request_id, question="May it proceed?", kind="approval", objective="Run the CPU check."
        ),
    )
    clock.advance(20)
    settlement._settle(
        store, failing_action, turn_id="member-turn", state="failed", result=None, error="rejected end"
    )
    clock.advance(20)
    message = command(service, "message", text="Prefer the smaller synthetic comparison.")["request_id"]

    saved = updates(store, lead)
    assert set(saved) == {
        f"approval:{approving}:{request_id}",
        f"failed:{failing}:{failing_action['id']}",
        f"message:{message}",
    }
    # Every arrival shares the first arrival's window.
    assert {row["due_at"] for row in saved.values()} == {1_000_060}
    clock.advance(19)
    assert follow_up_turn(store, lead) is None
    clock.advance(1)
    action = follow_up_turn(store, lead)
    assert f"Member {approving} requests approval {request_id}" in action["input"]
    assert f"Member {failing} research turn {failing_action['id']} failed" in action["input"]
    assert "Owner message to the run: Prefer the smaller synthetic comparison." in action["input"]
    assert "You lead this project's Autopilot run" in action["input"]
    assert {row["action_id"] for row in updates(store, lead).values()} == {action["id"]}
    assert follow_up_turn(store, lead) is None
    assert len(store.rows("SELECT * FROM agent_actions WHERE experiment_id=?", (lead,))) == 2
    assert service.project_status(service.run(run_id=run["id"]))["messages"] == [
        "Prefer the smaller synthetic comparison."
    ]


def test_healthy_member_jobs_cost_no_lead_turn(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    store = service.store
    eid, _ = member(service, run)
    saved_job(store, eid, state="submitted")
    intent = saved_job(store, eid)
    wakeups.record(store, eid, wakeups.JOB_TERMINAL, intent)
    clock.advance(120)
    assert not updates(store, lead)
    assert follow_up_turn(store, lead) is None


@pytest.mark.parametrize("legacy_request", [False, True])
async def test_lead_answers_member_question_before_the_asking_turn_settles(
    runtime, monkeypatch, legacy_request
):
    service, run = activated(runtime, monkeypatch)
    store = service.store
    eid, asking_action = member(service, run)
    request_id = str(uuid4())
    question = AskOwnerQuestion(request_id=request_id, question="Which split?", options=["A", "B"])
    if legacy_request:
        with monkeypatch.context() as legacy:
            legacy.setattr("experimenttracker.research.owner_tool.route_member_request", lambda *_: None)
            ask_owner(store, asking_action, question)
        service.tick()
        service.tick()
    else:
        ask_owner(store, asking_action, question)
        assert not store.rows("SELECT * FROM inbox WHERE experiment_id=?", (eid,))
    assert set(updates(store, lead_id(run["id"]))) == {f"question:{eid}:{request_id}"}
    assert store.one(
        "SELECT owner FROM obligations WHERE experiment_id=? AND kind='owner_answer' AND state='open'", (eid,)
    ) == {"owner": "agent"}
    identity = lead_action(service, run)
    (pending,) = service.project_status(run)["pending_questions"]
    assert pending == {
        "experiment_id": eid,
        "question_request_id": request_id,
        "question": "Which split?",
        "options": ["A", "B"],
    }
    args = {
        "request_id": str(uuid4()),
        "experiment_id": eid,
        "question_request_id": request_id,
        "answer": "Use split B.",
    }
    with pytest.raises(Conflict, match="no longer pending"):
        service.invoke(identity, "answer_experiment_question", {**args, "question_request_id": str(uuid4())})
    result = service.invoke(identity, "answer_experiment_question", args)
    assert service.invoke(identity, "answer_experiment_question", args) == result
    assert service.project_status(run)["pending_questions"] == []
    with pytest.raises(Conflict, match="already has an answer"):
        store.command(
            uuid4(), "answer", {"pending_request_id": request_id, "answer": "Use split A."}, eid=eid
        )

    monkeypatch.setattr(settlement, "_commit", AsyncMock())
    saved = await settlement.complete(
        runtime[3], asking_action, {"status": "needs_owner", "summary": "Asked.", "next": "Use the answer."}
    )
    assert saved["state"] == "completed"
    follow_up = follow_up_turn(store, eid, now=1_000_060)
    assert f"Project orchestrator answer to request {request_id}: Use split B." in follow_up["input"]
    assert follow_up_turn(store, eid, now=1_000_060) is None


def test_a_calendar_boundary_wakes_once_per_policy_revision_across_restart(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    after_foundation = policy().start_at + WEEK + 1
    service.tick(after_foundation)
    service.tick(after_foundation + 1)
    Autopilot(Store(service.store.path)).tick(after_foundation + 2)
    first = {"phase:1:foundation", f"report:{policy().start_at + WEEK}"}
    assert set(updates(service.store, lead)) == first

    revised = policy().model_dump()
    revised["weekly_reserve"] = 30
    command(service, "revise", policy=revised)
    service.tick(after_foundation + 3)
    Autopilot(Store(service.store.path)).tick(after_foundation + 4)
    assert set(updates(service.store, lead)) == first | {"policy:2", "phase:2:foundation"}


def test_a_paused_runs_updates_stay_unconsumed_until_resume(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    store = service.store
    command(service, "pause")
    command(service, "message", text="Read this after the pause.")
    clock.advance(600)
    assert follow_up_turn(store, lead) is None
    assert [row["state"] for row in updates(store, lead).values()] == ["pending"]
    (shown,) = service.view("test-project")["messages"]
    assert json.loads(shown["document"])["text"] == "Read this after the pause."

    command(service, "resume")
    action = follow_up_turn(store, lead)
    assert "Read this after the pause." in action["input"]
    assert [row["state"] for row in updates(store, lead).values()] == ["queued"]

    # A stopped run records nothing for its lead.
    command(service, "stop")
    eid, _ = member(service, run)
    with store.tx() as db:
        assert wakeups.member_update(store, db, eid, f"complete:{eid}") is None
    assert len(updates(store, lead)) == 1


def settle_lead_done(service, run, lead, identity=None):
    """Settle one running lead turn that ends with ``done`` beside a ready report."""
    store = service.store
    if not store.rows("SELECT 1 FROM report_versions WHERE experiment_id=? AND state='ready'", (lead,)):
        store.report_state(lead, store.working_report(lead, "# Synthetic", str(uuid4())), "ready")
    if identity is None:
        identity = lead_action(service, run)
    turn = settlement.TurnEnd(
        status="done",
        summary="The first line of work ended.",
        next="Nothing further.",
        integrate={"value": False, "reason": "No branch changes."},
    )
    expected = store.one("SELECT * FROM agent_actions WHERE id=?", (identity,))
    settlement._settle(
        store,
        expected,
        turn_id="lead-turn",
        state="completed",
        result=encode(turn.model_dump()),
        error=None,
        turn=turn,
    )
    return identity


def test_a_lead_done_before_the_writing_phase_keeps_researching(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    store = service.store
    clock.advance(WEEK)
    first = settle_lead_done(service, run, lead)

    assert store.experiment(lead)["phase"] == "preparing"
    assert store.rows(
        "SELECT 1 FROM events WHERE experiment_id=? AND kind='autopilot_lead_done_refused'", (lead,)
    )
    assert set(updates(store, lead)) == {f"early_done:{first}"}
    clock.advance(60)
    action = follow_up_turn(store, lead)
    assert (
        f"Your turn {first} ended with done, but the run continues until its paper passes review"
        in action["input"]
    )
    with store.tx() as db:
        db.execute(
            "UPDATE agent_actions SET state='running',thread_id='lead-thread',turn_id='lead-turn' WHERE id=?",
            (action["id"],),
        )

    # A second done in a row waits for the next project event instead of waking itself.
    settle_lead_done(service, run, lead, action["id"])
    assert store.experiment(lead)["phase"] == "preparing"
    assert set(updates(store, lead)) == {f"early_done:{first}"}
    eid, _ = member(service, run)
    with store.tx() as db:
        assert wakeups.member_update(store, db, eid, f"complete:{eid}") is not None


def test_a_lead_done_at_the_handoff_completes_the_lead(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    clock.advance(10 * WEEK)
    settle_lead_done(service, run, lead)
    assert service.store.experiment(lead)["phase"] == "complete"
    assert not updates(service.store, lead)


def test_a_lead_completed_early_reopens_on_the_next_project_event(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    store = service.store
    with store.tx() as db:
        db.execute("UPDATE experiments SET phase='complete' WHERE id=?", (lead,))
    message = command(service, "message", text="Keep exploring.")["request_id"]

    assert store.experiment(lead)["phase"] == "preparing"
    assert set(updates(store, lead)) == {f"message:{message}"}
    clock.advance(60)
    assert "Owner message to the run: Keep exploring." in follow_up_turn(store, lead)["input"]

    # A finished run stays finished for its own events, and still hears its owner.
    with store.tx() as db:
        db.execute("UPDATE experiments SET phase='complete' WHERE id=?", (lead,))
    clock.advance(int(9.5 * WEEK))
    monkeypatch.setattr("experimenttracker.paper.accepted", lambda db, run_id: True)
    with store.tx() as db:
        assert wakeups.project_update(store, db, run["id"], "review:1") is None
    assert store.experiment(lead)["phase"] == "complete"
    command(service, "message", text="One more correction.")
    assert store.experiment(lead)["phase"] == "preparing"
    assert len(updates(store, lead)) == 2


def wake_lead(service, run, lead, clock):
    """Record one member completion and return the lead's resulting follow-up turn."""
    store = service.store
    eid, _ = member(service, run)
    with store.tx() as db:
        wakeups.member_update(store, db, eid, f"complete:{eid}")
    clock.advance(60)
    action = follow_up_turn(store, lead)
    with store.tx() as db:
        db.execute(
            "UPDATE agent_actions SET state='completed',thread_id='lead-thread',turn_id=? WHERE id=?",
            (f"turn-{action['id']}", action["id"]),
        )
    return action["input"]


def test_each_lead_turn_opens_with_its_phase_guidance_and_ledger(runtime, monkeypatch):
    from test_iteration_autopilot import tool

    from experimenttracker.research.prompt import MAX_LEDGER_BYTES

    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    clock.advance(WEEK)
    prompt = wake_lead(service, run, lead, clock)
    assert "Main-argument phase: explore until a claim holds." in prompt
    assert "Keep the research ledger current with update_document name 'ledger'" in prompt
    assert "RESEARCH LEDGER\nno ledger saved yet" in prompt
    assert "Open experiments: 1 of 2 (the lead is not counted)" in prompt

    identity = lead_action(service, run)
    ledger = "Claim: none yet.\nUnexplained: the null on the first task.\n" + "x" * MAX_LEDGER_BYTES
    tool(service, identity, "update_document", name="ledger", base_version=0, text=ledger)
    with service.store.tx() as db:
        db.execute("UPDATE agent_actions SET state='completed' WHERE id=?", (identity,))
    prompt = wake_lead(service, run, lead, clock)
    assert "RESEARCH LEDGER\nClaim: none yet.\nUnexplained: the null on the first task." in prompt
    assert "[truncated] Read the full ledger with project_status document='ledger'." in prompt

    clock.advance(int(8.5 * WEEK))
    prompt = wake_lead(service, run, lead, clock)
    assert "Writing phase: the work left is the paper, not new questions." in prompt
    assert "start the next most informative question" not in prompt
    assert "Paper: no draft yet" in prompt and "publish_paper" in prompt
    assert "Main-argument phase" not in prompt


def test_a_lead_turn_proven_never_started_resumes_its_thread_on_the_next_event(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    store = service.store
    absent = lead_action(service, run)
    with store.tx() as db:
        db.execute(
            "UPDATE agent_actions SET state='failed',error='turn_not_started',turn_id=NULL WHERE id=?",
            (absent,),
        )
        db.execute(
            "UPDATE experiments SET hold_reason='agent_dispatch_uncertain',error='turn_not_started' WHERE id=?",
            (lead,),
        )
    # Without new evidence nothing is replayed.
    clock.advance(600)
    assert follow_up_turn(store, lead) is None

    command(service, "message", text="Continue from the strategy note.")
    clock.advance(60)
    action = follow_up_turn(store, lead)
    assert f"Research turn {absent} was never started as its own turn." in action["input"]
    assert "Owner message to the run: Continue from the strategy note." in action["input"]
    assert action["thread_id"] == "lead-thread"
