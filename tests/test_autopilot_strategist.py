"""T5.11: fresh Strategist sessions decide an Autopilot run's direction and wake its lead."""

import json
from types import SimpleNamespace

import pytest
from test_autopilot_wakeups import member, settled_lead, updates
from test_iteration_autopilot import action as lead_action
from test_iteration_autopilot import command, tool

from experimenttracker import strategist
from experimenttracker.agent_pool import experiment_owner
from experimenttracker.autopilot_budget import WEEK
from experimenttracker.research import wakeups
from experimenttracker.research.session import follow_up_turn

NOTE = {
    "schema_version": 1,
    "note": "### 1. What we now know\nThe correction removes a pattern without a segmentation gain.",
    "decision": "branch",
    "directions": [
        {
            "id": "D1",
            "title": "Cross-crop correspondence",
            "kind": "task_change",
            "probe_gpu_hours": 0.5,
            "probe_days": 1,
            "rank": 1,
        }
    ],
    "first_brief": "Match the same ground patch across shifted crops, raw versus corrected.",
    "owner_questions": [],
}


def main_argument(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    clock.advance(WEEK)
    return service, run, lead, clock


def queued(service, run):
    with service.store.tx() as db:
        reason = strategist.due(db, run["id"])
        return reason, strategist.queue(service.store, db, run["id"], reason) if reason else None


def sessions(store, lead, state=None):
    return store.rows(
        "SELECT * FROM agent_actions WHERE experiment_id=? AND phase='strategist'"
        + (" AND state=?" if state else "")
        + " ORDER BY created_at",
        (lead, state) if state else (lead,),
    )


def test_a_session_saves_its_exact_prompt_from_the_ledger_and_reports(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    store = service.store
    identity = lead_action(service, run)
    tool(
        service,
        identity,
        "update_document",
        name="ledger",
        base_version=0,
        text="Unexplained: the FLAIR null.",
    )
    eid, _ = member(service, run)
    store.report_state(
        eid,
        store.working_report(
            eid,
            {"blocks": [{"kind": "paragraph", "text": "Pooled IoU fell by 0.3 points."}]},
            "report-request",
        ),
        "ready",
    )

    assert queued(service, run)[0] == "first session"
    (session,) = sessions(store, lead, "pending")
    saved = json.loads(session["input"])
    assert saved["model"] is None and saved["effort"] == "high" and saved["run_id"] == run["id"]
    assert "STRATEGIST SESSION" in saved["prompt"]
    assert "Subject: Synthetic software acceptance" in saved["prompt"]
    assert "RESEARCH LEDGER (kept by the Coordinator)\nUnexplained: the FLAIR null." in saved["prompt"]
    assert "Pooled IoU fell by 0.3 points." in saved["prompt"]
    assert "current phase: main_argument" in saved["prompt"]
    # One unsettled session at a time.
    assert queued(service, run) == (None, None)


def test_no_session_outside_main_argument_and_ablations_or_for_a_paused_run(runtime, monkeypatch):
    service, run, lead, clock = settled_lead(runtime, monkeypatch)
    assert queued(service, run) == (None, None)  # foundation
    clock.advance(int(9.5 * WEEK))
    assert queued(service, run) == (None, None)  # writing
    clock.advance(-int(8.5 * WEEK))
    command(service, "pause")
    assert queued(service, run) == (None, None)


def test_a_published_note_wakes_the_lead_and_the_next_session_needs_news(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    store = service.store
    queued(service, run)
    (session,) = sessions(store, lead)

    assert strategist.publish(store, session, NOTE) == 1
    note = service.document(run["id"], "strategy")
    assert note["author"] == "strategist" and note["action_id"] == session["id"]
    assert note["content"].startswith("### 1. What we now know")
    assert '"decision": "branch"' in note["content"]
    assert set(updates(store, lead)) == {"strategy:1"}
    clock.advance(60)
    prompt = follow_up_turn(store, lead)["input"]
    assert "Strategist note version 1 is ready" in prompt
    assert "Strategy note: version 1" in prompt
    assert "follow the latest note's decision and first brief" in prompt

    # Within the minimum interval nothing is due; afterwards only news or a week is.
    eid, _ = member(service, run)
    store.update(eid, phase="complete")
    assert queued(service, run) == (None, None)
    clock.advance(strategist.MIN_INTERVAL)
    assert queued(service, run)[0] == "a member experiment finished"


def test_a_quiet_run_reviews_weekly(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    queued(service, run)
    (session,) = sessions(service.store, lead)
    strategist.publish(service.store, session, NOTE)
    clock.advance(strategist.MIN_INTERVAL)
    assert queued(service, run) == (None, None)
    clock.advance(WEEK)
    assert queued(service, run)[0] == "weekly review"


def test_an_invalid_note_publishes_nothing(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    queued(service, run)
    (session,) = sessions(service.store, lead)
    with pytest.raises(ValueError):
        strategist.publish(service.store, session, {**NOTE, "decision": "stop"})
    assert sessions(service.store, lead)[0]["state"] == "pending"
    assert not updates(service.store, lead)


class StubAgent:
    resolved_model = "gpt-6.2-sol"
    models = [{"id": "gpt-6.2-sol", "reasoning_efforts": ["low", "medium", "high"]}]

    def __init__(self, result):
        self.result, self.calls = result, []

    async def session(self, thread_id, workspace, *, model=None, **_):
        self.calls.append(("session", thread_id, model))
        return "strategist-thread", model

    async def begin(self, thread_id, prompt, schema, *, effort="low", **_):
        self.calls.append(("begin", thread_id, effort, schema["title"]))
        return "strategist-turn"

    async def finish(self, thread_id, turn_id):
        return self.result


@pytest.mark.asyncio
async def test_dispatch_runs_a_fresh_thread_and_publishes(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    workflow = runtime[3]
    store = workflow.store

    async def no_refresh(slot=None):
        return None

    monkeypatch.setattr(workflow, "refresh_quota", no_refresh)
    monkeypatch.setattr(workflow.agent_pool, "quota", lambda **_: SimpleNamespace(admitted=True))
    queued(service, run)
    (session,) = sessions(store, lead)
    agent = StubAgent(NOTE)

    await workflow.dispatch_strategist(session, SimpleNamespace(agent=agent))

    assert agent.calls[0] == ("session", None, "gpt-6.2-sol")
    assert agent.calls[1] == ("begin", "strategist-thread", "high", "StrategyNote")
    saved = sessions(store, lead)[0]
    assert (saved["state"], saved["thread_id"], saved["turn_id"]) == (
        "completed",
        "strategist-thread",
        "strategist-turn",
    )
    assert service.document(run["id"], "strategy")["version"] == 1

    # A note that fails validation fails the session; nothing is published.
    clock.advance(WEEK)
    queued(service, run)
    second = sessions(store, lead, "pending")[0]
    await workflow.dispatch_strategist(second, SimpleNamespace(agent=StubAgent({"note": ""})))
    assert sessions(store, lead)[-1]["state"] == "failed"
    assert service.document(run["id"], "strategy")["version"] == 1


def test_a_session_and_the_leads_turns_never_overlap(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    workflow = runtime[3]
    queued(service, run)
    (session,) = sessions(service.store, lead)
    # A queued session waits for admission instead of being abandoned.
    assert service.store.one("SELECT owner,kind,state FROM obligations WHERE target=?", (session["id"],)) == {
        "owner": "backend",
        "kind": "agent_turn",
        "state": "open",
    }
    assert workflow.agent_pool.owner_free(experiment_owner(lead))
    with service.store.tx() as db:
        db.execute(
            "UPDATE agent_actions SET state='running',thread_id='t',turn_id='u' WHERE id=?", (session["id"],)
        )
    # While the session runs, the lead's next turn waits; its wakeups are still saved.
    assert not workflow.agent_pool.owner_free(experiment_owner(lead))
    with service.store.tx() as db:
        assert wakeups.project_update(service.store, db, run["id"], "message:x") is not None


@pytest.mark.asyncio
async def test_the_tick_queues_once_and_reads_back_a_lost_session_without_resending(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    workflow = runtime[3]
    store = workflow.store
    monkeypatch.setattr(type(workflow), "agent_ready", property(lambda self: True), raising=False)
    monkeypatch.setattr(workflow, "propose_agent", lambda *args, **kwargs: None)
    await workflow.advance_strategist()  # the synthetic demo never runs a Strategist
    assert not sessions(store, lead)
    monkeypatch.setattr(workflow.config, "mode", "live")
    await workflow.advance_strategist()
    await workflow.advance_strategist()
    (session,) = sessions(store, lead)
    assert session["state"] == "pending"

    with store.tx() as db:
        db.execute(
            "UPDATE agent_actions SET state='uncertain',thread_id='lost-thread',turn_id='lost-turn' WHERE id=?",
            (session["id"],),
        )
    reads = []

    class Reader:
        async def read_turn(self, thread_id, turn_id):
            reads.append((thread_id, turn_id))
            return NOTE

    monkeypatch.setattr(workflow.agent_pool, "read_slot", lambda reservation: SimpleNamespace(agent=Reader()))
    monkeypatch.setattr(
        workflow.agent_pool,
        "lookup",
        lambda table, identity: SimpleNamespace(slot=None, key=(table, identity)),
    )
    monkeypatch.setattr(workflow.agent_pool, "settle_row", lambda table, identity: None)
    await workflow.advance_strategist()
    assert reads == [("lost-thread", "lost-turn")]
    assert sessions(store, lead)[0]["state"] == "completed"
    assert service.document(run["id"], "strategy")["version"] == 1
