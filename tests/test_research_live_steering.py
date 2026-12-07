"""Contract-4 steering reaches the running turn, else the next one; a decline carries its reason."""

import json
from uuid import uuid4

import pytest
from test_research_dispatch import ScriptedAgent, research_setup, run_pass, saved_action, scripted
from test_research_follow_up import fake_clock
from test_research_settlement import setup as running_setup
from test_research_settlement import turn as turn_end

from experimenttracker.codex_client import RpcRejected
from experimenttracker.research.live_steering import message
from experimenttracker.research.session import follow_up_turn
from experimenttracker.research.settlement import complete
from experimenttracker.store import Conflict

TEXT = "Run the new jobs on Jean Zay, not acacia."
WAIT = turn_end("wait", next="timer:3600")


class SteeredAgent(ScriptedAgent):
    """A runtime whose running turn receives owner steering before it ends."""

    def __init__(self, workflow, *, steer_error=None, found=None, **kwargs):
        super().__init__(**kwargs)
        self.workflow, self.steer_error, self.found = workflow, steer_error, found
        self.steers, self.reads, self.during = [], [], None

    async def steer(self, thread_id, turn_id, text, *, client_id):
        self.steers.append((thread_id, turn_id, text, client_id))
        if self.steer_error is not None:
            raise self.steer_error

    async def steered(self, thread_id, turn_id, client_id):
        self.reads.append((thread_id, turn_id, client_id))
        return self.found

    async def finish(self, thread_id, turn_id):
        if self.during is not None:
            await self.during()
        return await super().finish(thread_id, turn_id)


def steering(store, eid):
    return store.one("SELECT * FROM steering WHERE experiment_id=?", (eid,))


def kinds(store, eid):
    return [
        row["kind"]
        for row in store.rows("SELECT kind FROM events WHERE experiment_id=? ORDER BY seq", (eid,))
    ]


def steer(store, eid):
    request_id = str(uuid4())
    store.command(request_id, "steer", {"text": TEXT, "mode": "later"}, eid=eid)
    return request_id


@pytest.mark.asyncio
async def test_steering_is_added_once_to_the_exact_running_turn(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    _, eid, _, first = research_setup(runtime, tmp_path, monkeypatch)
    agent = scripted(workflow, SteeredAgent(workflow, result=WAIT))
    saved = {}

    async def during():
        saved["id"] = steer(store, eid)
        await workflow.live_steering.advance()
        await workflow.live_steering.advance()

    agent.during = during
    await run_pass(workflow, workflow.research_dispatch)

    assert agent.steers == [("thread-1", "turn-1", message(TEXT), saved["id"])]
    row = steering(store, eid)
    assert (row["state"], row["thread_id"], row["turn_id"]) == ("applied", "thread-1", "turn-1")
    assert {"steering_delivery_intent", "steering_applied"} <= set(kinds(store, eid))
    assert saved_action(store, first["id"])["state"] == "completed"
    # The running turn already has it, so no follow-up repeats it.
    assert follow_up_turn(store, eid) is None


@pytest.mark.asyncio
async def test_a_refused_steer_waits_for_the_next_turn_and_is_not_offered_again(
    runtime, tmp_path, monkeypatch
):
    store, _, _, workflow = runtime
    _, eid, _, _ = research_setup(runtime, tmp_path, monkeypatch)
    agent = scripted(
        workflow,
        SteeredAgent(workflow, steer_error=RpcRejected("no active turn"), result=WAIT),
    )

    async def during():
        steer(store, eid)
        await workflow.live_steering.advance()
        await workflow.live_steering.advance()

    agent.during = during
    await run_pass(workflow, workflow.research_dispatch)

    assert len(agent.steers) == 1
    row = steering(store, eid)
    assert (row["state"], row["turn_id"]) == ("pending", "turn-1")
    assert "steering_delivery_refused" in kinds(store, eid)
    follow_up = follow_up_turn(store, eid)
    assert f"Owner steering: {TEXT}" in follow_up["input"]
    assert steering(store, eid)["state"] == "applied"


@pytest.mark.asyncio
@pytest.mark.parametrize(("found", "state"), [(None, "delivering"), (True, "applied"), (False, "pending")])
async def test_an_uncertain_steer_is_reconciled_from_the_saved_turn_never_resent(
    runtime, tmp_path, monkeypatch, found, state
):
    store, _, _, workflow = runtime
    _, eid, _, _ = research_setup(runtime, tmp_path, monkeypatch)
    agent = scripted(
        workflow, SteeredAgent(workflow, steer_error=TimeoutError("lost"), found=found, result=WAIT)
    )
    saved = {}

    async def during():
        saved["id"] = steer(store, eid)
        await workflow.live_steering.advance()
        assert steering(store, eid)["state"] == "delivering"

    agent.during = during
    await run_pass(workflow, workflow.research_dispatch)
    await workflow.live_steering.advance()

    assert len(agent.steers) == 1
    assert agent.reads == [("thread-1", "turn-1", saved["id"])]
    assert steering(store, eid)["state"] == state
    follow_up = follow_up_turn(store, eid)
    assert (follow_up is not None and TEXT in follow_up["input"]) == (state == "pending")


@pytest.mark.asyncio
async def test_steering_without_a_live_turn_stays_for_the_next_turn(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    _, eid, _, _ = research_setup(runtime, tmp_path, monkeypatch)
    agent = scripted(workflow, SteeredAgent(workflow, result=WAIT))
    steer(store, eid)

    await workflow.live_steering.advance()

    assert agent.steers == []
    assert (steering(store, eid)["state"], steering(store, eid)["turn_id"]) == ("pending", None)


async def ask_approval(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = running_setup(runtime, tmp_path, monkeypatch)
    request_id = str(uuid4())
    await workflow.controller.call(
        eid,
        "ask_owner",
        {
            "request_id": request_id,
            "question": "Approve running the new jobs?",
            "kind": "approval",
            "objective": "Train the follow-up on acacia",
        },
    )
    await complete(workflow, action, turn_end("needs_owner"))
    workflow.agent_pool.settle_row("agent_actions", action["id"])
    return store, eid, request_id


@pytest.mark.asyncio
async def test_a_declined_approval_carries_the_owner_reason_into_the_next_turn(
    runtime, tmp_path, monkeypatch
):
    now = fake_clock(monkeypatch)
    store, eid, request_id = await ask_approval(runtime, tmp_path, monkeypatch)
    store.command(
        uuid4(),
        "answer",
        {"pending_request_id": request_id, "answer": "decline", "reason": f"  {TEXT} "},
        eid=eid,
    )
    assert store.experiment(eid)["pending_request"]["answer_reason"] == TEXT

    now.advance(60)
    action = follow_up_turn(store, eid)

    decision = json.loads(action["input"].split("\nOWNER APPROVAL DECISION\n", 1)[1].splitlines()[0])
    assert decision["answer"] == "decline"
    assert f"Owner reason for declining approval {request_id}: {TEXT}" in action["input"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "reason"), [("accept", TEXT), ("cancel", TEXT), ("decline", "   "), ("decline", "é" * 501)]
)
async def test_only_a_declined_research_approval_takes_a_bounded_reason(
    runtime, tmp_path, monkeypatch, answer, reason
):
    store, eid, request_id = await ask_approval(runtime, tmp_path, monkeypatch)
    with pytest.raises((Conflict, ValueError)):
        store.command(
            uuid4(), "answer", {"pending_request_id": request_id, "answer": answer, "reason": reason}, eid=eid
        )
    assert "answer" not in store.experiment(eid)["pending_request"]


@pytest.mark.asyncio
async def test_steering_resumes_a_done_turn_rejected_before_its_report_published(
    runtime, tmp_path, monkeypatch
):
    """Older releases settled done before update_report published; steering closes it out."""
    store, eid, workflow, action = running_setup(runtime, tmp_path, monkeypatch)
    settled = await complete(workflow, action, turn_end("done"))
    workflow.agent_pool.settle_row("agent_actions", action["id"])
    assert (settled["state"], settled["error"]) == (
        "failed",
        "research turn end rejected: done needs a published report",
    )
    # Without new evidence the saved done result queues nothing, so it cannot loop.
    assert follow_up_turn(store, eid) is None

    steer(store, eid)
    follow_up = follow_up_turn(store, eid)

    assert follow_up["state"] == "pending"
    assert f"Owner steering: {TEXT}" in follow_up["input"]
    assert "ended done before its report had published" in follow_up["input"]
    assert steering(store, eid)["state"] == "applied"
