"""Interrupted research turns are known failures that resume on their thread."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_autopilot_wakeups import member, settled_lead, updates
from test_research_dispatch import ScriptedAgent, research_setup, run_pass, saved_action, scripted
from test_research_readback import ReadbackAgent, intent, kinds
from test_research_settlement import setup as running_setup
from test_research_settlement import turn as turn_result

from experimenttracker import cli, maintenance
from experimenttracker.codex_client import NeedsAttention, TerminalTurnError
from experimenttracker.core import action_obligations
from experimenttracker.research import settlement, wakeups
from experimenttracker.research.session import follow_up_turn


class InterruptedAgent(ScriptedAgent):
    """A runtime whose first turn is interrupted by a quota hold while it runs."""

    def __init__(self, workflow, **kwargs):
        super().__init__(**kwargs)
        self.workflow = workflow
        self.turns = 0
        self.interrupts = []

    async def begin(self, thread_id, prompt, schema, **kwargs):
        await super().begin(thread_id, prompt, schema, **kwargs)
        self.turns += 1
        return f"turn-{self.turns}"

    async def interrupt(self, thread_id, turn_id):
        self.interrupts.append((thread_id, turn_id))

    async def finish(self, thread_id, turn_id):
        self.calls.append(("finish", thread_id, turn_id))
        if turn_id == "turn-1":
            # The quota refresh finds quota below the reserve during the turn.
            await self.workflow.agent_pool.interrupt_occupied("quota_hold")
            raise TerminalTurnError("turn interrupted: None")
        return self.result


class TerminalReadback(ReadbackAgent):
    """A readback whose saved turn may be terminal without a result, or unreadable."""

    def __init__(self, *, read_error=None, thread_error=None, **kwargs):
        super().__init__(**kwargs)
        self.read_error, self.thread_error = read_error, thread_error

    async def read_thread(self, thread_id):
        if self.thread_error is not None:
            raise self.thread_error
        return await super().read_thread(thread_id)

    async def read_turn(self, thread_id, turn_id, *, expected_prompt_hash=None):
        if self.read_error is not None:
            self.reads.append(("turn", thread_id, turn_id, expected_prompt_hash))
            raise self.read_error
        return await super().read_turn(thread_id, turn_id, expected_prompt_hash=expected_prompt_hash)


def uncertain_interrupted(store, action, *, interrupt_reason="quota_hold"):
    """The live shape: an interrupted turn the old dispatch catch-all saved uncertain."""
    with store.tx() as db:
        before = dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action["id"],)).fetchone())
        db.execute(
            "UPDATE agent_actions SET state='uncertain',error='turn interrupted: None',interrupt_reason=? "
            "WHERE id=?",
            (interrupt_reason, action["id"]),
        )
        action_obligations.sync_action(db, action["id"], before=before)
        db.execute("UPDATE experiments SET hold_reason='quota_hold' WHERE id=?", (action["experiment_id"],))
    return saved_action(store, action["id"])


def research_rows(store, eid):
    return store.rows(
        "SELECT * FROM agent_actions WHERE experiment_id=? AND phase='research' ORDER BY created_at,rowid",
        (eid,),
    )


@pytest.mark.asyncio
async def test_a_quota_interrupt_fails_the_turn_and_resumes_it_once_quota_is_admitted(
    runtime, tmp_path, monkeypatch
):
    store, _, _, workflow = runtime
    _, eid, _, first = research_setup(runtime, tmp_path, monkeypatch)
    agent = scripted(
        workflow,
        InterruptedAgent(workflow, result=turn_result("continue")),
    )

    await run_pass(workflow, workflow.research_dispatch)

    saved = saved_action(store, first["id"])
    assert (saved["state"], saved["error"], saved["turn_id"]) == (
        "failed",
        "turn interrupted: quota_hold",
        "turn-1",
    )
    assert agent.interrupts == [("thread-1", "turn-1")]
    assert store.experiment(eid)["hold_reason"] == "quota_hold"
    assert kinds(store, eid, "workspace_commit_intent") == []
    # A known outcome no longer blocks application updates.
    assert "agent work is active or uncertain" not in maintenance.blockers(workflow)

    continuation = follow_up_turn(store, eid)
    assert (continuation["state"], continuation["thread_id"]) == ("pending", "thread-1")
    assert (
        f"Research turn {first['id']} ended before its turn end (turn interrupted: quota_hold)"
        in continuation["input"]
    )
    assert follow_up_turn(store, eid) is None

    # Held quota keeps the continuation queued; nothing starts and the hold stays.
    denied = SimpleNamespace(admitted=False)
    with monkeypatch.context() as patch:
        patch.setattr(workflow.agent_pool, "quota", lambda **_kwargs: denied)
        await run_pass(workflow, workflow.research_dispatch)
    assert saved_action(store, continuation["id"])["state"] == "pending"
    assert agent.turns == 1

    await run_pass(workflow, workflow.research_dispatch)

    resumed = saved_action(store, continuation["id"])
    assert (resumed["state"], resumed["thread_id"], resumed["turn_id"]) == (
        "completed",
        "thread-1",
        "turn-2",
    )
    assert agent.sessions[-1][0] == "thread-1"
    assert "ended before its turn end" in agent.calls[-2][2]
    assert store.experiment(eid)["hold_reason"] is None
    assert [row["id"] for row in research_rows(store, eid)] == [first["id"], continuation["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["resolver", "operator"])
async def test_an_uncertain_interrupted_row_settles_failed_and_resumes(runtime, tmp_path, monkeypatch, path):
    store, eid, workflow, action = running_setup(runtime, tmp_path, monkeypatch)
    action = uncertain_interrupted(store, action)
    prompt_hash = intent(store, eid, action)
    agent = scripted(
        workflow,
        TerminalReadback(
            thread=[{"id": "turn-1", "status": "interrupted", "prompt_sha256": prompt_hash}],
            read_error=TerminalTurnError("turn interrupted: None"),
        ),
    )

    if path == "resolver":
        await workflow.resolver.resolve()
    else:
        receipt = await workflow.reconcile_action(action["id"])
        assert receipt["state"] == "failed"

    saved = saved_action(store, action["id"])
    assert (saved["state"], saved["error"], saved["thread_id"], saved["turn_id"]) == (
        "failed",
        "turn interrupted: quota_hold",
        "thread-1",
        "turn-1",
    )
    assert agent.calls == []
    assert kinds(store, eid, "workspace_commit_intent") == []
    assert workflow.agent_pool.lookup("agent_actions", action["id"]) is None
    assert "agent work is active or uncertain" not in maintenance.blockers(workflow)

    await workflow.prepare_research_turns()

    rows = research_rows(store, eid)
    assert [row["state"] for row in rows] == ["failed", "pending"]
    assert rows[1]["thread_id"] == "thread-1"
    assert "ended before its turn end (turn interrupted: quota_hold)" in rows[1]["input"]


@pytest.mark.asyncio
async def test_the_operator_command_reads_through_its_started_connection(
    runtime, tmp_path, monkeypatch, capsys
):
    store, eid, workflow, action = running_setup(runtime, tmp_path, monkeypatch)
    action = uncertain_interrupted(store, action)
    agent = TerminalReadback(read_error=TerminalTurnError("turn interrupted: None"))
    agent.start = AsyncMock()
    workflow.agent_pool.primary.agent = agent
    workflow.agent_pool.primary.agent_ready = False
    closed = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(cli, "runtime", lambda _config: (closed, closed, workflow))

    await cli.reconcile(workflow.config, action["id"], False)

    agent.start.assert_awaited_once()
    assert json.loads(capsys.readouterr().out)["state"] == "failed"
    assert saved_action(store, action["id"])["error"] == "turn interrupted: quota_hold"
    assert agent.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", ["in_progress", "unreadable_thread", "unreadable_turn"])
async def test_an_uncertain_row_with_an_unknown_readback_stays_uncertain(
    runtime, tmp_path, monkeypatch, unknown
):
    store, eid, workflow, action = running_setup(runtime, tmp_path, monkeypatch)
    action = uncertain_interrupted(store, action)
    prompt_hash = intent(store, eid, action)
    status = "interrupted" if unknown == "unreadable_turn" else "inProgress"
    scripted(
        workflow,
        TerminalReadback(
            thread=[{"id": "turn-1", "status": status, "prompt_sha256": prompt_hash}],
            thread_error=NeedsAttention("thread unreadable") if unknown == "unreadable_thread" else None,
            read_error=NeedsAttention("saved turn is unknown; operator reconciliation required"),
        ),
    )

    await workflow.resolver.resolve()
    with pytest.raises(NeedsAttention):
        await workflow.reconcile_action(action["id"])
    await workflow.prepare_research_turns()

    saved = saved_action(store, action["id"])
    assert (saved["state"], saved["error"]) == ("uncertain", "turn interrupted: None")
    assert [row["id"] for row in research_rows(store, eid)] == [action["id"]]


@pytest.mark.asyncio
async def test_a_completed_readback_of_a_saved_turn_still_adopts(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = running_setup(runtime, tmp_path, monkeypatch)
    action = uncertain_interrupted(store, action, interrupt_reason=None)
    prompt_hash = intent(store, eid, action)
    scripted(
        workflow,
        TerminalReadback(
            thread=[{"id": "turn-1", "status": "completed", "prompt_sha256": prompt_hash}],
            turns={("thread-1", "turn-1"): turn_result("continue")},
        ),
    )

    await workflow.resolver.resolve()

    saved = saved_action(store, action["id"])
    assert (saved["state"], saved["error"]) == ("completed", None)
    assert kinds(store, eid, "workspace_commit_intent", "workspace_commit_settled") == [
        "workspace_commit_intent",
        "workspace_commit_settled",
    ]
    continuation = follow_up_turn(store, eid)
    assert "ended before its turn end" not in continuation["input"]


def failed_turn(store, eid, *, error, interrupt_reason=None):
    """Append one settled failed research turn on the experiment's thread."""
    action_id = str(uuid4())
    with store.tx() as db:
        db.execute(
            "INSERT INTO agent_actions(id,experiment_id,phase,evidence_revision,state,thread_id,turn_id,input,"
            "error,interrupt_reason,created_at,updated_at) "
            "VALUES(?,?,'research',0,'failed','thread-1',?,'{}',?,?,"
            "(SELECT COALESCE(MAX(created_at),0)+1 FROM agent_actions),0)",
            (action_id, eid, f"turn-{action_id}", error, interrupt_reason),
        )
    return action_id


def test_repeated_unrequested_runtime_failures_stop_resuming(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = running_setup(runtime, tmp_path, monkeypatch)
    workflow._action_state(action["id"], "completed", result=turn_result("continue"))

    def resumes():
        with store.tx() as db:
            return wakeups.resumes_interrupted(db, eid)

    assert not resumes()
    failed_turn(store, eid, error="research turn end rejected: no report")
    assert not resumes()
    for _ in range(wakeups.MAX_UNREQUESTED_INTERRUPTIONS):
        failed_turn(store, eid, error="turn failed: model error")
        assert resumes()
        # A requested interruption never counts against the bound.
        failed_turn(store, eid, error="turn interrupted: quota_hold", interrupt_reason="quota_hold")
        assert resumes()
    failed_turn(store, eid, error="turn timeout; interrupted")
    assert not resumes()
    assert follow_up_turn(store, eid) is None


def test_only_a_member_interruption_that_stops_resuming_wakes_the_lead(runtime, monkeypatch):
    service, run, lead, _clock = settled_lead(runtime, monkeypatch)
    store = service.store
    resuming, resuming_action = member(service, run)
    exhausted, exhausted_action = member(service, run)
    cancelled, cancelled_action = member(service, run)
    store.update(cancelled, phase="cancelled")
    for _ in range(wakeups.MAX_UNREQUESTED_INTERRUPTIONS):
        with store.tx() as db:
            db.execute(
                "INSERT INTO agent_actions(id,experiment_id,phase,evidence_revision,state,thread_id,turn_id,"
                "input,error,created_at,updated_at) VALUES(?,?,'research',0,'failed','member-thread',?,'{}',"
                "'turn failed: model error',0,0)",
                (str(uuid4()), exhausted, str(uuid4())),
            )
    with store.tx() as db:
        db.execute(
            "UPDATE agent_actions SET interrupt_reason='quota_hold' WHERE id=?", (resuming_action["id"],)
        )
    resuming_action = saved_action(store, resuming_action["id"])

    for action in (resuming_action, exhausted_action, cancelled_action):
        settlement._settle(
            store,
            action,
            turn_id="member-turn",
            state="failed",
            result=None,
            error=settlement.terminal_error(action, TerminalTurnError("turn failed: model error")),
        )

    assert saved_action(store, exhausted_action["id"])["error"] == "turn failed: model error"
    assert set(updates(store, lead)) == {f"failed:{exhausted}:{exhausted_action['id']}"}
    continuation = follow_up_turn(store, resuming)
    assert continuation["thread_id"] == "member-thread"
    assert "ended before its turn end (turn failed: model error)" in continuation["input"]
    assert follow_up_turn(store, exhausted) is None
    assert follow_up_turn(store, cancelled) is None
