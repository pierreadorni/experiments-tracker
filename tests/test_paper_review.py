"""A run ends when a review of its rendered paper finds nothing blocking, not when the lead says so."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_autopilot_strategist import CONVERGE, at, boundaries, main_argument, queued, sessions
from test_autopilot_wakeups import settle_lead_done, updates
from test_iteration_autopilot import action as lead_action
from test_paper import fake_build

from experimenttracker import autopilot_policy, paper, strategist
from experimenttracker.codex_client import CodexAgent

BLOCKED = {
    **CONVERGE,
    "paper_verdict": "major_revision",
    "paper_blockers": ["No example images: render one crop pair and its two label maps."],
}
READY = {**CONVERGE, "paper_verdict": "ready"}


def writing(runtime, monkeypatch, tmp_path):
    """A run in its writing phase whose lead published one paper."""
    service, run, lead, clock = main_argument(runtime, monkeypatch)
    at(service, run, clock, boundaries(service, run)[1]["ablations"] + 60)
    monkeypatch.setattr(paper, "build", fake_build([]))
    publish_paper(service, run, tmp_path)
    return service, run, lead, clock


def publish_paper(service, run, tmp_path):
    identity = lead_action(service, run)
    service.publish_paper(identity, {"request_id": str(uuid4())}, tmp_path)
    with service.store.tx() as db:
        db.execute("UPDATE agent_actions SET state='completed' WHERE id=?", (identity,))


def judge(service, run, lead, note):
    reason, _ = queued(service, run)
    (session,) = sessions(service.store, lead, "pending")
    strategist.publish(service.store, session, note)
    return reason, json.loads(session["input"])


def may_finish(service, run):
    with service.store.tx() as db:
        return autopilot_policy.lead_may_finish(db, run["id"])


def test_done_submits_the_paper_and_only_a_ready_verdict_ends_the_run(runtime, monkeypatch, tmp_path):
    service, run, lead, clock = writing(runtime, monkeypatch, tmp_path)
    store = service.store
    judge(service, run, lead, BLOCKED)
    clock.advance(60)
    publish_paper(service, run, tmp_path)

    # Done on a version nobody judged asks for its review instead of waking the lead again.
    settle_lead_done(service, run, lead)
    assert store.experiment(lead)["phase"] == "preparing"
    assert not any(source.startswith("early_done") for source in updates(store, lead))
    assert queued(service, run) == (None, None)
    clock.advance(strategist.REVIEW_INTERVAL)
    reason, asked = judge(service, run, lead, BLOCKED)
    assert reason == "the lead submitted the paper for review" and asked["paper_version"] == 2

    # Done again without changing the judged version is refused and says so.
    clock.advance(60)
    refused = settle_lead_done(service, run, lead)
    assert f"early_done:{refused}" in updates(store, lead) and not may_finish(service, run)

    clock.advance(60)
    publish_paper(service, run, tmp_path)
    settle_lead_done(service, run, lead)
    clock.advance(strategist.REVIEW_INTERVAL)
    judge(service, run, lead, READY)
    assert may_finish(service, run)
    # An edit after the review is not covered by it.
    clock.advance(60)
    publish_paper(service, run, tmp_path)
    assert not may_finish(service, run)
    clock.advance(strategist.WRITING_INTERVAL)
    assert judge(service, run, lead, READY)[0] == "the paper draft changed"
    settle_lead_done(service, run, lead)
    assert store.experiment(lead)["phase"] == "complete"


def test_the_lead_and_the_owner_see_the_blocking_points(runtime, monkeypatch, tmp_path):
    service, run, lead, clock = writing(runtime, monkeypatch, tmp_path)
    judge(service, run, lead, BLOCKED)
    with service.store.tx() as db:
        guidance, _ = autopilot_policy.lead_context(db, run["id"])
        assert "1. No example images: render one crop pair" in guidance
        assert "version 1 is not ready, 1 blocking points" in autopilot_policy.project_status(db, run["id"])
        assert "Your blocking points for version 1:\n- No example images" in strategist.prompt(db, run["id"])
    review = service.view("test-project")["paper"]["review"]
    assert review == {
        "version": 1,
        "current": True,
        "verdict": "major_revision",
        "blockers": BLOCKED["paper_blockers"],
    }
    publish_paper(service, run, tmp_path)
    with service.store.tx() as db:
        assert "the newest version is not reviewed yet" in autopilot_policy.project_status(db, run["id"])


@pytest.mark.parametrize(
    "fields",
    [
        {"paper_verdict": "ready", "paper_blockers": ["Still broken."]},
        {"paper_verdict": "major_revision"},
        {"paper_blockers": ["No verdict."]},
    ],
)
def test_a_verdict_and_its_blocking_points_agree(fields):
    with pytest.raises(ValueError, match="blocking points"):
        strategist.StrategyNote.model_validate({**CONVERGE, **fields})


def test_a_note_without_a_verdict_never_ends_the_run(runtime, monkeypatch, tmp_path):
    service, run, lead, clock = writing(runtime, monkeypatch, tmp_path)
    judge(service, run, lead, CONVERGE)
    assert not may_finish(service, run)
    # The handoff ends the run whatever the review says.
    clock.advance(int(service.policy(service.run(run_id=run["id"])).handoff_at - strategist.clock.now()) + 1)
    assert may_finish(service, run)


@pytest.mark.asyncio
async def test_the_session_sees_the_rendered_pages(runtime, monkeypatch, tmp_path):
    service, run, lead, clock = writing(runtime, monkeypatch, tmp_path)
    workflow = runtime[3]
    queued(service, run)
    # The session was held while the lead published a newer version.
    publish_paper(service, run, tmp_path)
    (session,) = sessions(service.store, lead, "pending")
    sent = {}

    class Agent:
        resolved_model = "model"
        models = []

        async def session(self, *args, **kwargs):
            return "thread", "model"

        async def begin(self, thread_id, prompt, schema, **options):
            sent.update(options, prompt=prompt)
            return "turn"

        async def finish(self, thread_id, turn_id):
            return READY

    async def fresh(slot):
        pass

    monkeypatch.setattr(workflow, "refresh_quota", fresh)
    monkeypatch.setattr(workflow.agent_pool, "quota", lambda **_: SimpleNamespace(admitted=True))
    await workflow.dispatch_strategist(session, SimpleNamespace(agent=Agent()))
    newest = service.store.one("SELECT path FROM autopilot_files ORDER BY rowid DESC LIMIT 1")["path"]
    assert sent["images"] == [newest.replace("paper.pdf", f"page-{n}.png") for n in (1, 2)]
    assert "Its 2 pages are attached as images." in sent["prompt"]
    assert service.latest_paper(run["id"])["review"]["version"] == 2


@pytest.mark.asyncio
async def test_images_are_sent_as_local_image_inputs(config):
    agent = CodexAgent(config.codex, config.state_dir)
    calls = []

    async def rpc(method, params):
        calls.append(params)
        return {"turn": {"id": "turn"}}

    monkey = SimpleNamespace(rpc=rpc)
    agent.server = monkey
    await agent.begin(
        "thread", "Look.", strategist.StrategyNote.model_json_schema(), images=["/p/page-1.png"]
    )
    assert calls[0]["input"] == [
        {"type": "text", "text": "Look."},
        {"type": "localImage", "path": "/p/page-1.png", "detail": "high"},
    ]
    assert {"paper_verdict", "paper_blockers"} <= set(calls[0]["outputSchema"]["required"])
