"""C7 turn-end settlement: exact identity, evidence, one commit and one obligation (T4.1f-1)."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from test_projects import register

from experimenttracker.codex_client import NeedsAttention
from experimenttracker.core import action_obligations
from experimenttracker.engine import gitworkspace
from experimenttracker.research.session import first_turn
from experimenttracker.research.settlement import commit_message, complete
from experimenttracker.workspaces import WorkspaceUnavailable, git, initialize_project

BRIEF = "Compare two toy optimizers under one fixed compute budget."
COMMIT_KINDS = ("workspace_commit_intent", "workspace_commit_settled")


def setup(runtime, tmp_path, monkeypatch):
    """A live contract 4 experiment with one saved running research turn."""
    store, _, _, workflow = runtime
    source = register(workflow.config, store, tmp_path)
    workflow.config.projects[-1].research_loop = True
    initialize_project(source)
    (source / "shared.py").write_text("value = 1\n")
    git(source, "add", "--", "shared.py")
    git(source, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-m", "Source")
    workflow.projects.reload()
    monkeypatch.setattr(gitworkspace, "_today", lambda: "20260101")
    eid = store.command(
        uuid4(),
        "create",
        {
            "brief": BRIEF,
            "recipe_id": "agent_experiment_v1",
            "project_id": "anyup-rs",
            "execution_contract": 4,
        },
    )["experiment_id"]
    workflow.workspaces.ensure_branch(eid)
    action = first_turn(store, eid)
    with store.tx() as db:
        before = dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action["id"],)).fetchone())
        db.execute(
            "UPDATE agent_actions SET state='running',thread_id='thread-1',turn_id='turn-1',attempts=1 "
            "WHERE id=?",
            (action["id"],),
        )
        db.execute("UPDATE experiments SET thread_id='thread-1' WHERE id=?", (eid,))
        action_obligations.sync_action(db, action["id"], before=before)
    return store, eid, workflow, store.one("SELECT * FROM agent_actions WHERE id=?", (action["id"],))


def turn(status, **extra):
    value = {"status": status, "summary": "Measured the first condition.", "next": "Continue the comparison."}
    if status == "done":
        value["integrate"] = {"value": True, "reason": "The report supports the comparison."}
    value.update(extra)
    return value


def branch_head(workflow, eid):
    return workflow.workspaces.branch(eid)["head_commit"]


def events(store, eid, kinds=COMMIT_KINDS):
    return store.rows(
        f"SELECT kind,payload FROM events WHERE experiment_id=? AND kind IN ({','.join('?' * len(kinds))}) "
        "ORDER BY seq",
        (eid, *kinds),
    )


def saved(store, action):
    return store.one("SELECT * FROM agent_actions WHERE id=?", (action["id"],))


def add_job(store, eid):
    intent = str(uuid4())
    stage = "research-" + intent
    with store.tx() as db:
        db.execute("INSERT INTO stages(experiment_id,id,updated_at) VALUES(?,?,0)", (eid, stage))
        db.execute(
            "INSERT INTO jobs(intent_id,experiment_id,stage_id,attempt,state,job_id,script_hash,resources,"
            "snapshot_hash,created_at) VALUES(?,?,?,99,'submitted','synthetic','source','{}','snapshot',0)",
            (intent, eid, stage),
        )


def ask_owner(store, eid, *, expired=False):
    store.update(
        eid,
        pending_request={
            "id": "question",
            "method": "item/tool/requestUserInput",
            "params": {"questions": [{"id": "dataset", "question": "Which dataset?"}]},
            "expired": expired,
        },
    )


@pytest.mark.asyncio
async def test_a_valid_turn_is_committed_once_and_settles_its_saved_obligation(
    runtime, tmp_path, monkeypatch
):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    (worktree / "notes.md").write_text("first measurement\n")
    before_head = branch_head(workflow, eid)
    before_stages = store.rows("SELECT * FROM stages WHERE experiment_id=? ORDER BY id", (eid,))

    settled = await complete(workflow, action, turn("continue"))

    assert (settled["state"], settled["thread_id"], settled["turn_id"]) == (
        "completed",
        "thread-1",
        "turn-1",
    )
    assert json.loads(settled["result"])["status"] == "continue"
    assert (
        store.one("SELECT state FROM obligations WHERE target=? ORDER BY rowid DESC", (action["id"],))[
            "state"
        ]
        == "satisfied"
    )
    assert store.rows("SELECT * FROM stages WHERE experiment_id=? ORDER BY id", (eid,)) == before_stages
    rows = events(store, eid)
    assert [row["kind"] for row in rows] == ["workspace_commit_intent", "workspace_commit_settled"]
    commit = json.loads(rows[1]["payload"])["commit"]
    assert commit == branch_head(workflow, eid) != before_head
    assert git(worktree, "show", f"{commit}:notes.md").decode() == "first measurement\n"
    assert commit_message(action["id"]) in git(worktree, "log", "-1", "--format=%s", commit).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "prepare"),
    [
        ("wait", lambda store, eid: add_job(store, eid)),
        ("needs_owner", lambda store, eid: ask_owner(store, eid)),
        (
            "done",
            lambda store, eid: store.report_state(
                eid, store.working_report(eid, "# Result", str(uuid4())), "ready"
            ),
        ),
    ],
)
async def test_valid_turn_ends_need_real_saved_evidence(runtime, tmp_path, monkeypatch, status, prepare):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    prepare(store, eid)

    assert (await complete(workflow, action, turn(status)))["state"] == "completed"
    assert (store.experiment(eid)["phase"] == "complete") == (status == "done")


@pytest.mark.asyncio
async def test_a_timer_beside_an_active_job_is_ignored_and_the_turn_accepted(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    add_job(store, eid)

    settled = await complete(workflow, action, turn("wait", next="timer:600"))

    assert settled["state"] == "completed"
    assert json.loads(settled["result"])["next"] == "timer:600"
    # The job's terminal wake resumes the experiment; no timer wakeup is saved.
    assert store.rows("SELECT * FROM agent_wakeups WHERE experiment_id=?", (eid,)) == []
    ignored = events(store, eid, ("research_timer_ignored",))
    assert [json.loads(row["payload"]) for row in ignored] == [
        {"action_id": action["id"], "delay": 600, "reason": "active_job"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["opt_in", "opt_out", "dont_merge", "already_queued"])
async def test_done_routes_integration_through_the_existing_queue(runtime, tmp_path, monkeypatch, case):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    store.report_state(eid, store.working_report(eid, "# Result", str(uuid4())), "ready")
    branch = workflow.workspaces.branch(eid)
    base = git(Path(branch["repo"]), "rev-parse", "HEAD")
    (Path(branch["worktree"]) / "keep.md").write_text("new research code\n")
    if case == "dont_merge":
        store.command(uuid4(), "dont_merge", {"value": True}, eid=eid)
    if case == "already_queued":
        store.command(uuid4(), "integrate", {"reason": "Owner request."}, eid=eid)
    outcome = turn("done", integrate={"value": case != "opt_out", "reason": "Keep the code."})

    assert (await complete(workflow, action, outcome))["state"] == "completed"
    assert store.experiment(eid)["phase"] == "complete"
    assert git(Path(branch["repo"]), "rev-parse", "HEAD") == base
    assert store.request_completion_integration(eid) is None
    commands = store.rows(
        "SELECT origin,payload FROM commands WHERE kind='integrate' AND experiment_id=?", (eid,)
    )
    queued = store.rows("SELECT detail FROM obligations WHERE kind='integration' AND experiment_id=?", (eid,))
    if case in {"opt_in", "already_queued"}:
        origin, reason = ("agent", "Keep the code.") if case == "opt_in" else ("local", "Owner request.")
        assert [(row["origin"], json.loads(row["payload"])) for row in commands] == [
            (origin, {"reason": reason})
        ]
        request = json.loads(queued[0]["detail"])
        assert len(queued) == 1 and request["stage"] == "queued"
        assert request["request"]["branch"] == branch["branch"]
        assert git(Path(branch["worktree"]), "show", "HEAD:keep.md") == b"new research code\n"
    else:
        assert commands == queued == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unresolved", [add_job, ask_owner])
async def test_done_refuses_unresolved_work_before_committing(runtime, tmp_path, monkeypatch, unresolved):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    store.report_state(eid, store.working_report(eid, "# Result", str(uuid4())), "ready")
    unresolved(store, eid)
    rejected = await complete(workflow, action, turn("done"))
    assert rejected["state"] == "failed"
    assert "unresolved jobs or owner decisions" in rejected["error"]
    assert store.experiment(eid)["phase"] != "complete"
    assert events(store, eid) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("wait", "wait needs"),
        ("needs_owner", "open ask_owner"),
        ("done", "published report"),
    ],
)
async def test_invalid_turn_end_keeps_the_returned_identity_without_a_commit(
    runtime, tmp_path, monkeypatch, status, reason
):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    (worktree / "uncommitted.md").write_text("rejected edit\n")
    before_head = branch_head(workflow, eid)

    rejected = await complete(workflow, action, turn(status))

    assert rejected["state"] == "failed"
    assert (rejected["thread_id"], rejected["turn_id"]) == ("thread-1", "turn-1")
    assert reason in rejected["error"]
    assert json.loads(rejected["result"])["status"] == status
    assert events(store, eid) == []
    assert branch_head(workflow, eid) == before_head


@pytest.mark.asyncio
async def test_a_persisted_settled_receipt_is_reused_and_later_edits_stay_uncommitted(
    runtime, tmp_path, monkeypatch
):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    (worktree / "first.md").write_text("committed\n")
    receipt = workflow.workspaces.commit_branch(eid, commit_message(action["id"]))["commit"]
    (worktree / "later.md").write_text("must stay local\n")

    def refuse(*_args, **_kwargs):
        raise AssertionError("a settled receipt must not call commit_branch again")

    monkeypatch.setattr(workflow.workspaces, "commit_branch", refuse)
    settled = await complete(workflow, action, turn("continue"))

    assert settled["state"] == "completed"
    assert branch_head(workflow, eid) == receipt
    assert git(worktree, "show", f"{receipt}:first.md").decode() == "committed\n"
    committed = git(worktree, "ls-tree", "--name-only", receipt).decode().splitlines()
    assert "first.md" in committed and "later.md" not in committed
    assert (worktree / "later.md").read_text() == "must stay local\n"


@pytest.mark.asyncio
async def test_an_unheld_commit_intent_that_never_committed_is_committed_once(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    before_head = branch_head(workflow, eid)
    intent = {"parent": before_head, "message": commit_message(action["id"]), "id": str(uuid4())}
    with store.tx() as db:
        store.emit(db, eid, "workspace_commit_intent", intent)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    (worktree / "late.md").write_text("measured\n")

    # No caller holds the intent and Git shows no commit, so the attempt never committed.
    settled = await complete(workflow, action, turn("continue"))

    head = branch_head(workflow, eid)
    assert settled["state"] == "completed" and head != before_head
    assert git(worktree, "log", "-1", "--format=%s", head).decode().strip() == (
        f"{intent['message']} [et:{intent['id']}]"
    )
    assert [json.loads(row["payload"]) for row in events(store, eid)] == [
        intent,
        {"id": intent["id"], "commit": head},
    ]


@pytest.mark.asyncio
async def test_an_intent_still_held_by_its_caller_is_never_replayed(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    before_head = branch_head(workflow, eid)
    intent = {"parent": before_head, "message": commit_message(action["id"]), "id": str(uuid4())}
    with store.tx() as db:
        store.emit(db, eid, "workspace_commit_intent", intent)
    workflow.workspaces._claim(intent["id"])

    with pytest.raises(WorkspaceUnavailable, match="still running"):
        await complete(workflow, action, turn("continue"))

    assert saved(store, action)["state"] == "running"
    assert branch_head(workflow, eid) == before_head
    assert [json.loads(row["payload"]) for row in events(store, eid)] == [intent]


@pytest.mark.asyncio
async def test_a_failed_job_commit_intent_is_abandoned_before_the_turn_commits(
    runtime, tmp_path, monkeypatch
):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    before_head = branch_head(workflow, eid)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    (worktree / "result.md").write_text("measured\n")

    def git_fails(*_args, **_kwargs):
        raise WorkspaceUnavailable("Git could not establish the isolated checkout")

    with monkeypatch.context() as patch:
        patch.setattr(gitworkspace, "commit", git_fails)
        with pytest.raises(WorkspaceUnavailable, match="isolated checkout"):
            workflow.workspaces.commit_branch(eid, "Prepare research job j1", adopt_agent_commits=True)
    stale = json.loads(events(store, eid)[-1]["payload"])
    assert stale["message"] == "Prepare research job j1"

    settled = await complete(workflow, action, turn("continue"))

    head = branch_head(workflow, eid)
    assert settled["state"] == "completed" and head != before_head
    assert git(worktree, "show", f"{head}:result.md").decode() == "measured\n"
    payloads = [json.loads(row["payload"]) for row in events(store, eid)]
    assert payloads[:2] == [stale, {"id": stale["id"], "commit": before_head, "abandoned": True}]
    assert payloads[2]["message"] == commit_message(action["id"])
    assert payloads[3] == {"id": payloads[2]["id"], "commit": head}


@pytest.mark.asyncio
async def test_an_abandoned_turn_intent_is_no_receipt(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    before_head = branch_head(workflow, eid)
    abandoned = {"parent": before_head, "message": commit_message(action["id"]), "id": str(uuid4())}
    with store.tx() as db:
        store.emit(db, eid, "workspace_commit_intent", abandoned)
        store.emit(
            db,
            eid,
            "workspace_commit_settled",
            {"id": abandoned["id"], "commit": before_head, "abandoned": True},
        )
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    (worktree / "result.md").write_text("measured\n")

    settled = await complete(workflow, action, turn("continue"))

    head = branch_head(workflow, eid)
    assert settled["state"] == "completed" and head != before_head
    assert git(worktree, "show", f"{head}:result.md").decode() == "measured\n"


@pytest.mark.asyncio
async def test_a_stale_expected_action_fails_closed_before_any_effect(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    with store.tx() as db:
        db.execute("UPDATE agent_actions SET state='superseded' WHERE id=?", (action["id"],))

    def refuse(*_args, **_kwargs):
        raise AssertionError("a stale row must not commit")

    monkeypatch.setattr(workflow.workspaces, "commit_branch", refuse)
    with pytest.raises(NeedsAttention, match="changed during reconciliation"):
        await complete(workflow, action, turn("continue"))

    assert saved(store, action)["state"] == "superseded"
    assert events(store, eid) == []


@pytest.mark.asyncio
async def test_a_row_changed_while_git_awaited_is_not_settled(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    real = workflow.workspaces.commit_branch

    def supersede_during_commit(*args, **kwargs):
        outcome = real(*args, **kwargs)
        with store.tx() as db:
            db.execute("UPDATE agent_actions SET state='superseded' WHERE id=?", (action["id"],))
        return outcome

    monkeypatch.setattr(workflow.workspaces, "commit_branch", supersede_during_commit)
    with pytest.raises(NeedsAttention, match="changed during reconciliation"):
        await complete(workflow, action, turn("continue"))

    assert saved(store, action)["state"] == "superseded"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", [("phase", "cancelled"), ("phase", "complete"), ("phase", "failed"), ("deleted_at", 1.0)]
)
async def test_terminal_cancelled_or_deleted_runs_save_the_outcome_without_committing(
    runtime, tmp_path, monkeypatch, field
):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    before_head = branch_head(workflow, eid)
    with store.tx() as db:
        db.execute(f"UPDATE experiments SET {field[0]}=? WHERE id=?", (field[1], eid))

    settled = await complete(workflow, action, turn("continue"))

    assert settled["state"] == "completed"
    assert json.loads(settled["result"]) == turn("continue")
    assert branch_head(workflow, eid) == before_head
    assert events(store, eid) == []
    assert store.experiment(eid)[field[0]] == field[1]


@pytest.mark.asyncio
async def test_read_back_adopts_the_exact_turn_a_lost_start_left_unknown(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    with store.tx() as db:
        before = dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action["id"],)).fetchone())
        db.execute("UPDATE agent_actions SET state='uncertain',turn_id=NULL WHERE id=?", (action["id"],))
        action_obligations.sync_action(db, action["id"], before=before)
    expected = saved(store, action)

    settled = await complete(workflow, expected, turn("continue"), recovered_turn_id="turn-9")

    assert (settled["state"], settled["turn_id"], settled["thread_id"]) == (
        "completed",
        "turn-9",
        "thread-1",
    )


@pytest.mark.asyncio
async def test_a_different_read_back_turn_or_contract_is_refused(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    with pytest.raises(NeedsAttention, match="differs from the saved"):
        await complete(workflow, action, turn("continue"), recovered_turn_id="turn-2")

    contract = store.experiment(eid)["contract"]
    contract["execution_contract"] = 3
    with store.tx() as db:
        db.execute("UPDATE experiments SET contract=? WHERE id=?", (json.dumps(contract), eid))
    with pytest.raises(NeedsAttention, match="contract 3 action"):
        await complete(workflow, action, turn("continue"))

    assert saved(store, action)["state"] == "running"
    assert events(store, eid) == []


@pytest.mark.asyncio
async def test_a_different_saved_experiment_thread_refuses_before_git(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    with store.tx() as db:
        db.execute("UPDATE experiments SET thread_id='thread-2' WHERE id=?", (eid,))

    def refuse(*_args, **_kwargs):
        raise AssertionError("a mismatched experiment thread must not commit")

    monkeypatch.setattr(workflow.workspaces, "commit_branch", refuse)
    with pytest.raises(NeedsAttention, match="thread differs"):
        await complete(workflow, action, turn("continue"))

    assert saved(store, action)["state"] == "running"
    assert events(store, eid) == []


@pytest.mark.asyncio
async def test_a_pending_request_without_an_open_owner_obligation_is_not_evidence(
    runtime, tmp_path, monkeypatch
):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    ask_owner(store, eid)
    with store.tx() as db:
        db.execute("DELETE FROM obligations WHERE experiment_id=? AND id LIKE 'request:%'", (eid,))

    rejected = await complete(workflow, action, turn("needs_owner"))

    assert rejected["state"] == "failed"
    assert "open ask_owner" in rejected["error"]


@pytest.mark.asyncio
async def test_multiple_action_commit_receipts_fail_closed(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    workflow.workspaces.commit_branch(eid, commit_message(action["id"]))
    before_head = branch_head(workflow, eid)
    with store.tx() as db:
        store.emit(
            db,
            eid,
            "workspace_commit_intent",
            {"parent": before_head, "message": commit_message(action["id"]), "id": str(uuid4())},
        )

    def refuse(*_args, **_kwargs):
        raise AssertionError("duplicate receipts must not commit")

    monkeypatch.setattr(workflow.workspaces, "commit_branch", refuse)
    with pytest.raises(NeedsAttention, match="multiple workspace commit receipts"):
        await complete(workflow, action, turn("continue"))

    current = saved(store, action)
    assert (current["state"], current["turn_id"]) == ("running", "turn-1")
    assert branch_head(workflow, eid) == before_head


@pytest.mark.asyncio
async def test_an_uncertain_git_outcome_keeps_the_adopted_read_back_turn(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    before_head = branch_head(workflow, eid)
    with store.tx() as db:
        before = dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action["id"],)).fetchone())
        db.execute("UPDATE agent_actions SET state='uncertain',turn_id=NULL WHERE id=?", (action["id"],))
        action_obligations.sync_action(db, action["id"], before=before)
        store.emit(
            db,
            eid,
            "workspace_commit_intent",
            {"parent": before_head, "message": commit_message(action["id"]), "id": str(uuid4())},
        )

    workflow.workspaces._claim(json.loads(events(store, eid)[-1]["payload"])["id"])
    with pytest.raises(WorkspaceUnavailable, match="still running"):
        await complete(workflow, saved(store, action), turn("continue"), recovered_turn_id="turn-9")

    current = saved(store, action)
    assert (current["state"], current["turn_id"]) == ("uncertain", "turn-9")


@pytest.mark.asyncio
async def test_evidence_is_rechecked_after_git_before_settlement(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    store.report_state(eid, store.working_report(eid, "# Result", str(uuid4())), "ready")
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    (worktree / "recheck.md").write_text("measured\n")
    before_head = branch_head(workflow, eid)
    real = workflow.workspaces.commit_branch

    def drop_report(*args, **kwargs):
        outcome = real(*args, **kwargs)
        with store.tx() as db:
            db.execute("DELETE FROM report_versions WHERE experiment_id=?", (eid,))
        return outcome

    monkeypatch.setattr(workflow.workspaces, "commit_branch", drop_report)
    with pytest.raises(NeedsAttention, match="evidence changed"):
        await complete(workflow, action, turn("done"))

    assert saved(store, action)["state"] == "running"
    assert branch_head(workflow, eid) != before_head


def agent_commit(worktree, name, text):
    """Commit as an agent would with the repository's own identity, not the backend's."""
    (worktree / name).write_text(text)
    git(worktree, "add", "--", name)
    git(
        worktree,
        "-c",
        "user.name=Researcher",
        "-c",
        "user.email=researcher@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-verify",
        "-m",
        f"Add {name}",
    )
    return git(worktree, "rev-parse", "HEAD").decode().strip()


@pytest.mark.asyncio
async def test_agent_commits_are_adopted_with_the_turns_remaining_edits(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    before_head = branch_head(workflow, eid)
    first = agent_commit(worktree, "one.py", "one\n")
    second = agent_commit(worktree, "two.py", "two\n")
    (worktree / "later.py").write_text("uncommitted\n")

    settled = await complete(workflow, action, turn("continue"))

    assert settled["state"] == "completed"
    head = branch_head(workflow, eid)
    assert git(worktree, "rev-parse", f"{head}^").decode().strip() == second
    assert git(worktree, "show", f"{head}:later.py").decode() == "uncommitted\n"
    assert git(worktree, "status", "--porcelain") == b""
    receipt = json.loads(events(store, eid)[-1]["payload"])
    assert receipt["commit"] == head
    assert receipt["agent_commits"] == [first, second]
    assert before_head != head


@pytest.mark.asyncio
async def test_an_unsettled_intent_over_agent_commits_settles_on_readback(runtime, tmp_path, monkeypatch):
    """The 2026-12-10 incident: the agent committed, the backend commit refused, readback looped."""
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    before_head = branch_head(workflow, eid)
    intent = {"parent": before_head, "message": commit_message(action["id"]), "id": str(uuid4())}
    with store.tx() as db:
        store.emit(db, eid, "workspace_commit_intent", intent)
    adopted = agent_commit(worktree, "experiment.py", "work\n")

    settled = await complete(workflow, action, turn("continue"))

    assert settled["state"] == "completed"
    assert branch_head(workflow, eid) == adopted
    assert [json.loads(row["payload"]) for row in events(store, eid)] == [
        intent,
        {"id": intent["id"], "commit": adopted, "agent_commits": [adopted]},
    ]


@pytest.mark.asyncio
async def test_rewritten_branch_history_is_never_adopted(runtime, tmp_path, monkeypatch):
    store, eid, workflow, action = setup(runtime, tmp_path, monkeypatch)
    worktree = Path(workflow.workspaces.branch(eid)["worktree"])
    before_head = branch_head(workflow, eid)
    (worktree / "shared.py").write_text("rewritten\n")
    git(worktree, "add", "--", "shared.py")
    git(
        worktree,
        "-c",
        "user.name=Researcher",
        "-c",
        "user.email=researcher@example.com",
        "commit",
        "--amend",
        "--no-verify",
        "-m",
        "Rewritten",
    )

    with pytest.raises(WorkspaceUnavailable, match="saved commit"):
        await complete(workflow, action, turn("continue"))

    assert saved(store, action)["state"] == "running"
    assert branch_head(workflow, eid) == before_head
