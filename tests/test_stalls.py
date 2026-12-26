"""A turn that keeps failing to start is reported to the owner once, and clears by itself."""

import pytest
from test_autopilot_strategist import NOTE, main_argument, queued, sessions
from test_autopilot_wakeups import member
from test_research_dispatch import (
    ScriptedAgent,
    completion,
    research_setup,
    run_pass,
    saved_action,
    scripted,
)

from experimenttracker import stalls, strategist
from experimenttracker.publish.notifications import autopilot_notification
from experimenttracker.research.dispatch import ResearchDispatch


class Broken(ScriptedAgent):
    async def session(self, *args, **kwargs):
        self.sessions.append(args)
        raise RuntimeError("the reader task is dead")


@pytest.mark.asyncio
async def test_a_turn_that_never_starts_is_retried_slowly_and_shown_to_the_owner(
    runtime, tmp_path, monkeypatch
):
    store, _, _, workflow = runtime
    _, eid, _, action = research_setup(runtime, tmp_path, monkeypatch)
    now = [1_000_000.0]
    monkeypatch.setattr(stalls.clock, "now", lambda: now[0])
    agent = scripted(workflow, Broken())
    dispatcher = ResearchDispatch(workflow, completion([]))

    for _ in range(20):
        await run_pass(workflow, dispatcher)
    assert len(agent.sessions) == stalls.RETRY_SLOWLY_AFTER
    assert store.experiment(eid)["hold_reason"] is None
    while now[0] < 1_000_000 + stalls.STALLED_SECONDS:
        now[0] += stalls.RETRY_SECONDS
        await run_pass(workflow, dispatcher)
    assert store.experiment(eid)["hold_reason"] == stalls.HOLD
    assert saved_action(store, action["id"])["state"] == "pending"

    scripted(workflow, ScriptedAgent(result={"status": "wait", "summary": "s", "next": "n"}))
    now[0] += stalls.RETRY_SECONDS
    await run_pass(workflow, dispatcher)
    assert saved_action(store, action["id"])["state"] == "running"
    assert store.experiment(eid)["hold_reason"] is None and not dispatcher.unsent.failures


def test_a_stalled_run_is_told_once_until_the_turn_starts(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    store = service.store
    eid, action = member(service, run)
    with store.tx() as db:
        db.execute("UPDATE agent_actions SET state='pending' WHERE id=?", (action["id"],))
    stalls.report(store, action, 31, 1860, "the reader task is dead")
    stalls.report(store, action, 32, 1920, "the reader task is dead")
    service.tick()
    view = service.view("test-project")
    (notice,) = view["notices"]
    assert notice["kind"] == "stalled" and notice["resolved_at"] is None
    assert "made no progress for 31 minutes" in notice["text"] and "reader task" in notice["text"]
    # Experiment mutes do not silence it.
    assert "made no progress" in autopilot_notification("test-project", view)["body"]
    assert store.experiment(eid)["hold_reason"] is None

    with store.tx() as db:
        db.execute("UPDATE agent_actions SET state='running' WHERE id=?", (action["id"],))
    service.tick()
    view = service.view("test-project")
    assert view["notices"][0]["resolved_at"] and not autopilot_notification("test-project", view)


def test_a_strategist_that_keeps_failing_is_reported_and_tried_again(runtime, monkeypatch):
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    store = service.store
    queued(service, run)
    for attempt in range(stalls.STRATEGIST_FAILURES + 1):
        (session,) = sessions(store, lead, "pending")
        with store.tx() as db:
            db.execute(
                "UPDATE agent_actions SET state='failed',error='model unavailable' WHERE id=?",
                (session["id"],),
            )
        service.tick()
        assert len(service.view("test-project")["notices"]) == int(attempt + 1 >= stalls.STRATEGIST_FAILURES)
        assert queued(service, run) == (None, None)
        clock.advance(strategist.MIN_INTERVAL)
        # The news that queued it is still unanswered, so no new event is needed.
        assert queued(service, run)[0] == "the last session failed"
    (session,) = sessions(store, lead, "pending")
    strategist.publish(store, session, NOTE)
    service.tick()
    (notice,) = service.view("test-project")["notices"]
    assert "failed 3 times in a row" in notice["text"] and notice["resolved_at"]
