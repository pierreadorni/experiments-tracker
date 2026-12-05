"""Owner attention: derivation, owner commands, the upgrade, push transitions and project counts."""

import json
from uuid import uuid4

from helpers import seed_saved_contract4
from test_gateway_client import publication_experiment
from test_projections import HEADERS, create, served  # noqa: F401 (fixture)
from test_relay_publish import Worker, relay_client

from experimenttracker import attention, clock
from experimenttracker.publish.commands import Services, dispatch
from experimenttracker.publish.projections import Projections
from experimenttracker.store import Store

QUESTION = {
    "id": "req-1",
    "method": "item/tool/requestUserInput",
    "params": {"questions": [{"id": "question", "question": "Which split?", "options": []}]},
    "expired": False,
}


def services(store):
    return Services(store, *(lambda: None,) * 4)


def send(store, eid, kind, origin="gateway", request_id=None, **payload):
    request_id = request_id or str(uuid4())
    body = {"schema_version": 1, "request_id": request_id, **payload}
    return dispatch(services(store), request_id, kind, f"experiment:{eid}", body, origin=origin)


def view(store, eid):
    return store.projection(eid)["attention"]


def ready_report(store, eid):
    version = store.working_report(eid, {"title": "Synthetic"}, str(uuid4()))
    store.report_state(eid, version, "ready")
    return version


def run(store, project="test-project"):
    identity, now = str(uuid4()), clock.now()
    with store.tx() as db:
        db.execute(
            "INSERT INTO autopilot_runs(id,project_id,status,created_at,updated_at) VALUES(?,?,?,?,?)",
            (identity, project, "active", now, now),
        )
    return identity


def test_owner_requests_count_and_orchestrator_requests_do_not(runtime):
    store = runtime[0]
    eid = seed_saved_contract4(store, "Synthetic attention brief.")
    assert view(store, eid) == {"needs_you": None, "unread_report": None, "muted": False}
    store.update(eid, pending_request={**QUESTION, "id": "req-0", "respondent": "orchestrator"})
    assert view(store, eid)["needs_you"] is None
    store.update(eid, pending_request=None)
    store.update(eid, pending_request=QUESTION)
    assert view(store, eid)["needs_you"] == {
        "kind": "question",
        "id": "request:req-1",
        "text": "Which split?",
        "acknowledgeable": False,
    }
    # A question is never acknowledged away; the refusal is itself a notice to acknowledge.
    refused = send(store, eid, "attention_ack", id="request:req-1")
    assert refused["state"] == "rejected" and "answered" in refused["error"]
    assert view(store, eid)["needs_you"]["id"] == "request:req-1"
    store.update(eid, pending_request={**QUESTION, "answer": "train"})
    rejected = view(store, eid)["needs_you"]
    assert rejected["kind"] == "command_rejected" and rejected["acknowledgeable"] is True


def test_priority_and_acknowledgement_of_stopped_items(runtime):
    store = runtime[0]
    eid = seed_saved_contract4(store, "Synthetic attention brief.")
    store.update(eid, hold_reason="submission_uncertain")
    hold = view(store, eid)["needs_you"]
    assert hold["kind"] == "hold" and hold["acknowledgeable"]
    # A repeated write of the same hold keeps its identity.
    with store.tx() as db:
        store.emit(db, eid, "state_changed", {"hold_reason": "submission_uncertain"})
    assert view(store, eid)["needs_you"]["id"] == hold["id"]
    store.update(eid, pending_request=QUESTION)
    assert view(store, eid)["needs_you"]["kind"] == "question"
    store.update(eid, pending_request=None)
    request_id = str(uuid4())
    assert send(store, eid, "attention_ack", request_id=request_id, id=hold["id"])["state"] == "applied"
    assert view(store, eid)["needs_you"] is None
    # A replay and a stale identity change nothing.
    assert send(store, eid, "attention_ack", request_id=request_id, id=hold["id"])["state"] == "applied"
    assert send(store, eid, "attention_ack", id="hold:gone:1")["state"] == "applied"
    assert store.one("SELECT COUNT(*) AS n FROM attention_acks")["n"] == 1
    # The hold returning after it cleared is a new item.
    store.update(eid, hold_reason=None)
    store.update(eid, hold_reason="submission_uncertain")
    again = view(store, eid)["needs_you"]
    assert again["kind"] == "hold" and again["id"] != hold["id"]
    store.update(eid, phase="failed", error="Diverged", hold_reason=None)
    failed = view(store, eid)["needs_you"]
    assert failed == {"kind": "failed", "id": failed["id"], "text": "Diverged", "acknowledgeable": True}
    assert send(store, eid, "attention_ack", origin="local", id=failed["id"])["state"] == "applied"
    assert view(store, eid)["needs_you"] is None


def test_report_seen_keeps_the_highest_version_and_replays(runtime):
    store = runtime[0]
    eid = seed_saved_contract4(store, "Synthetic attention brief.")
    for _ in range(3):
        ready_report(store, eid)
    assert view(store, eid)["unread_report"] == {"version": 3}
    request_id = str(uuid4())
    assert send(store, eid, "report_seen", request_id=request_id, version=2)["state"] == "applied"
    assert view(store, eid)["unread_report"] == {"version": 3}
    assert send(store, eid, "report_seen", version=3)["state"] == "applied"
    assert view(store, eid)["unread_report"] is None
    # Opening an older version never lowers the saved one; a replay is a no-op.
    assert send(store, eid, "report_seen", version=1)["state"] == "applied"
    assert send(store, eid, "report_seen", request_id=request_id, version=2)["state"] == "applied"
    assert store.one("SELECT report_seen FROM experiment_attention")["report_seen"] == 3
    # A version beyond any saved report cannot hide future ones.
    assert send(store, eid, "report_seen", version=99)["state"] == "applied"
    ready_report(store, eid)
    assert view(store, eid)["unread_report"] == {"version": 4}
    assert send(store, eid, "report_seen", version=0)["state"] == "rejected"
    # The same identity with another payload is refused.
    assert send(store, eid, "report_seen", request_id=request_id, version=4)["state"] == "rejected"


def test_mute_defaults_and_commands(runtime):
    store = runtime[0]
    owner = seed_saved_contract4(store, "Synthetic owner brief.")
    follow_up = seed_saved_contract4(store, "Synthetic Autopilot follow-up.")
    identity = run(store)
    with store.tx() as db:
        db.execute(
            "INSERT INTO autopilot_members VALUES(?,?,?,'question','exploration','test',0,1,0,NULL,'[]',?)",
            (follow_up, identity, "test-project", 1.0),
        )
    assert view(store, owner)["muted"] is False and view(store, follow_up)["muted"] is True
    assert send(store, follow_up, "notifications", muted=False)["state"] == "applied"
    assert view(store, follow_up)["muted"] is False
    assert send(store, owner, "notifications", muted=True)["state"] == "applied"
    assert view(store, owner)["muted"] is True
    assert send(store, owner, "notifications", muted="no")["state"] == "rejected"
    # Attention commands also apply to a cancelled experiment.
    with store.tx() as db:
        db.execute("UPDATE experiments SET phase='cancelled' WHERE id=?", (owner,))
    assert send(store, owner, "notifications", muted=False)["state"] == "applied"


def test_owner_commands_through_the_local_api(served):  # noqa: F811
    client, store, _ = served
    eid = create(client)
    request_id = str(uuid4())
    body = {
        "request_id": request_id,
        "kind": "notifications",
        "target": f"experiment:{eid}",
        "payload": {"schema_version": 1, "request_id": request_id, "muted": True},
    }
    for _ in range(2):
        receipt = client.post("/api/commands", json=body, headers=HEADERS).json()
        assert receipt["state"] == "applied", receipt
    built = client.get(f"/api/projections/experiment:{eid}", headers=HEADERS).json()
    assert built["document"]["attention"]["muted"] is True


async def test_upgrade_keeps_history_quiet(config, runtime, tmp_path):
    store = runtime[0]
    old = seed_saved_contract4(store, "Synthetic historical brief.")
    ready_report(store, old)
    ready_report(store, old)
    store.update(old, phase="failed", error="Old failure")
    send(store, old, "unknown_kind")  # an old refusal notice
    member = seed_saved_contract4(store, "Synthetic Autopilot member.")
    held = seed_saved_contract4(store, "Synthetic held brief.")
    store.update(held, hold_reason="agent_dispatch_uncertain")
    identity = run(store)
    with store.tx() as db:
        db.execute(
            "INSERT INTO autopilot_members VALUES(?,?,?,'question','exploration','test',0,1,0,NULL,'[]',?)",
            (member, identity, "test-project", 1.0),
        )
        db.execute("DROP TABLE attention_acks")
        db.execute("DROP TABLE experiment_attention")
        db.execute("DELETE FROM schema_version WHERE version>=28")
    before = {r["id"]: r for r in store.rows("SELECT id,revision,updated_at FROM experiments")}
    migrated = Store(store.path)
    try:
        assert migrated.one("SELECT MAX(version) AS version FROM schema_version")["version"] == 28
        # Saved history is untouched by the migration itself.
        for row in migrated.rows("SELECT id,revision,updated_at FROM experiments"):
            assert dict(row) == dict(before[row["id"]])
        assert view(migrated, old) == {"needs_you": None, "unread_report": None, "muted": False}
        assert view(migrated, member)["muted"] is False
        # A live hold is current, not history.
        assert view(migrated, held)["needs_you"]["kind"] == "hold"
        # What was active at the upgrade counts as announced: the live hold does not push.
        assert attention.announced(migrated, old) == []
        assert attention.announced(migrated, held) == [view(migrated, held)["needs_you"]["id"]]
        assert attention.announced(migrated, seed_saved_contract4(migrated, "Synthetic new brief.")) == []
        assert migrated.rows("PRAGMA foreign_key_check") == []
        worker = Worker()
        client = relay_client(config, migrated, tmp_path, worker)
        await client.publish_relay()
        # Every live view republished once with `attention`, without looking like new activity.
        for row in migrated.rows("SELECT id,revision,updated_at FROM experiments"):
            if row["id"] not in before:
                continue  # created after the upgrade
            assert row["revision"] == before[row["id"]]["revision"] + 1
            assert row["updated_at"] == before[row["id"]]["updated_at"]
        assert attention.republish(migrated) == []  # only once
        assert "notify" not in worker.projections[f"experiment:{held}"]["body"]
        assert "attention" in worker.projections[f"experiment:{old}"]["document"]
        # A report that arrives after the upgrade pushes.
        ready_report(migrated, old)
        assert view(migrated, old)["unread_report"] == {"version": 3}
        await client.publish_relay()
        assert worker.projections[f"experiment:{old}"]["body"]["notify"]["body"] == "Report v3 ready"
        await client.close()
    finally:
        migrated.close()


async def test_push_only_on_entry_into_attention(config, runtime, tmp_path, monkeypatch):
    store = runtime[0]
    eid = publication_experiment(store)
    key = f"experiment:{eid}"
    worker = Worker()
    client = relay_client(config, store, tmp_path, worker)

    async def publish():
        await client.publish_relay()
        return worker.projections[key]["body"].get("notify")

    assert await publish() is None  # the first publication is a silent baseline
    store.update(eid, pending_request=QUESTION)
    notify = await publish()
    assert notify["body"] == "Question: Which split?" and notify["targets"] == [key, "all"]
    assert notify["url"].endswith(f"experiment={eid}&focus=question")
    store.update(eid, hold_reason="quota_hold")  # progress never notifies
    assert await publish() is None
    ready_report(store, eid)
    notify = await publish()
    assert notify["body"] == "Report v1 ready" and notify["url"].endswith("&report=1")
    store.update(eid, pending_request={**QUESTION, "answer": "train"})  # leaving attention is quiet
    assert await publish() is None
    # A lost local save resends the same entry, which the Worker's fingerprint drops.
    store.update(eid, hold_reason="submission_uncertain")
    original = attention.save_announced
    monkeypatch.setattr(attention, "save_announced", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    entering = (await publish())["fingerprint"]
    monkeypatch.setattr(attention, "save_announced", original)
    store.update(eid, error="progress text")
    client.relay_key_retry_at.clear()
    assert (await publish())["fingerprint"] == entering
    # A muted experiment never notifies, and unmuting does not replay what it missed.
    send(store, eid, "notifications", muted=True)
    assert await publish() is None
    store.update(eid, phase="failed", error="Diverged")
    assert await publish() is None
    send(store, eid, "notifications", muted=False)
    assert await publish() is None
    await client.close()


async def test_new_experiment_pushes_what_already_needs_the_owner(config, runtime, tmp_path):
    store = runtime[0]
    eid = publication_experiment(store)
    # The question text carries an executor-local path; the push must not.
    local = f"{config.state_dir}/experiments/{eid}/split.csv"
    store.update(
        eid, pending_request={**QUESTION, "params": {"questions": [{"id": "q", "question": f"Use {local}?"}]}}
    )
    worker = Worker()
    client = relay_client(config, store, tmp_path, worker)
    await client.publish_relay()
    notify = worker.projections[f"experiment:{eid}"]["body"]["notify"]
    assert notify["body"] == "Question: Use <local>/experiments/" + eid + "/split.csv?"
    assert str(config.state_dir) not in json.dumps(worker.projections[f"experiment:{eid}"]["body"])
    await client.close()


def test_owner_bookkeeping_does_not_move_last_updated(runtime):
    store = runtime[0]
    eid = seed_saved_contract4(store, "Synthetic sort brief.")
    ready_report(store, eid)
    before = store.one("SELECT revision,updated_at FROM experiments WHERE id=?", (eid,))
    send(store, eid, "report_seen", version=1)
    send(store, eid, "notifications", muted=True)
    after = store.one("SELECT revision,updated_at FROM experiments WHERE id=?", (eid,))
    assert after["revision"] == before["revision"] + 2  # the view still republishes
    assert after["updated_at"] == before["updated_at"]


def test_project_counts(runtime):
    store = runtime[0]
    asking = seed_saved_contract4(store, "Synthetic asking brief.")
    store.update(asking, pending_request=QUESTION)
    reported = seed_saved_contract4(store, "Synthetic reported brief.")
    ready_report(store, reported)
    seed_saved_contract4(store, "Synthetic quiet brief.")
    deleted = seed_saved_contract4(store, "Synthetic deleted brief.")
    store.update(deleted, phase="failed")
    with store.tx() as db:
        db.execute("UPDATE experiments SET deleted_at=1 WHERE id=?", (deleted,))
    identity = run(store)
    now = clock.now()
    with store.tx() as db:
        for kind, resolved in (
            ("researcher_input", None),
            ("handoff", None),
            ("handoff", now),
            ("budget", None),
        ):
            db.execute(
                "INSERT INTO autopilot_notices VALUES(?,?,?,?,?,?)",
                (str(uuid4()), identity, kind, "Synthetic notice", resolved, now),
            )
    catalog = [{"id": "test-project", "name": "Test"}, {"id": "other", "name": "Other"}]
    document = Projections(store, catalog=catalog).build("projects")["document"]
    assert [p["attention"] for p in document["projects"]] == [
        {"needs_you": 1, "unread_reports": 1, "autopilot_notices": 2},
        {"needs_you": 0, "unread_reports": 0, "autopilot_notices": 0},
    ]
