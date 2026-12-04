import json
import shlex
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError
from test_research_job_source import setup_request
from test_research_submit_job_wire import FakeScheduler, accept

from experimenttracker.research.admission import SubmitJobRequest
from experimenttracker.store import Conflict, encode


def test_depends_on_is_bounded_unique_and_empty_preserves_historical_identity():
    request = {
        "request_id": str(uuid4()),
        "approval_request_id": str(uuid4()),
        "objective": "Compare synthetic inputs",
        "name": "fit",
        "command": ["python", "fit.py"],
        "resources": {"cpus_per_job": 2},
    }
    base = SubmitJobRequest.model_validate(request).saved_request()
    assert SubmitJobRequest.model_validate({**request, "depends_on": []}).saved_request() == base
    dependency = str(uuid4())
    assert SubmitJobRequest.model_validate({**request, "depends_on": [dependency]}).saved_request() == {
        **base,
        "depends_on": [dependency],
    }
    with pytest.raises(ValidationError, match="unique job intent"):
        SubmitJobRequest.model_validate({**request, "depends_on": [dependency, dependency]})
    with pytest.raises(ValidationError):
        SubmitJobRequest.model_validate({**request, "depends_on": [str(uuid4()) for _ in range(33)]})
    assert SubmitJobRequest.model_validate({**request, "inputs": []}).saved_request() == base
    assert SubmitJobRequest.model_validate({**request, "inputs": [dependency]}).saved_request()["inputs"] == [
        dependency
    ]
    with pytest.raises(ValidationError, match="unique register_result"):
        SubmitJobRequest.model_validate({**request, "inputs": [dependency, dependency]})
    with pytest.raises(ValidationError):
        SubmitJobRequest.model_validate({**request, "inputs": [str(uuid4()) for _ in range(17)]})


async def test_unknown_dependency_refuses_before_source_or_scheduler_effect(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    _, eid, action, request = setup_request(workflow, tmp_path)
    accept(store, eid, request)
    pool = workflow.agent_pool
    pool.claim(
        role="research",
        source_table="agent_actions",
        row=action,
        owner=("experiment", eid),
        slot=pool.primary,
    )
    request["depends_on"] = [str(uuid4())]

    def no_source(*args, **kwargs):
        pytest.fail("dependency admission must precede Git/source effects")

    monkeypatch.setattr(workflow.workspaces, "commit_branch", no_source)
    scheduler = FakeScheduler(workflow, False)
    monkeypatch.setattr(workflow, "scheduler_for", lambda *_: scheduler)
    with pytest.raises(ValueError, match="is not a saved job of this experiment"):
        await workflow.controller.call(eid, "submit_job", request)
    assert store.rows("SELECT * FROM jobs WHERE experiment_id=?", (eid,)) == []
    assert scheduler.submissions == 0


REFUSALS = {
    "submitting": "has no exact scheduler job ID yet",
    "failed": "is failed; a job depending on it could never run",
    "cancelled": "is cancelled; a job depending on it could never run",
    "foreign": "is not a saved job of this experiment",
    "other-route": "ran on a different execution route",
}


@pytest.mark.parametrize("dependency_state", sorted(REFUSALS))
async def test_unsatisfiable_uncertain_or_foreign_dependency_refuses_without_saved_intent(
    runtime, tmp_path, monkeypatch, dependency_state
):
    store, _, _, workflow = runtime
    _, eid, action, request = setup_request(workflow, tmp_path)
    accept(store, eid, request)
    pool = workflow.agent_pool
    pool.claim(
        role="research",
        source_table="agent_actions",
        row=action,
        owner=("experiment", eid),
        slot=pool.primary,
    )
    dependency = str(uuid4())
    dependency_eid = eid
    if dependency_state == "foreign":
        from test_research_first_turn import create

        dependency_eid = create(store)
    stage = "research-" + dependency
    with store.tx() as db:
        db.execute("INSERT INTO stages(experiment_id,id,updated_at) VALUES(?,?,1)", (dependency_eid, stage))
        db.execute(
            "INSERT INTO jobs(intent_id,experiment_id,stage_id,state,job_id,script_hash,resources,snapshot_hash,"
            "created_at,execution_manifest) VALUES(?,?,?,?,?,?,?,?,1,?)",
            (
                dependency,
                dependency_eid,
                stage,
                dependency_state
                if dependency_state in ("submitting", "failed", "cancelled")
                else "submitted",
                None if dependency_state == "submitting" else "41",
                "b" * 64,
                "{}",
                "a" * 40,
                encode(
                    {
                        "executor": "slurm",
                        **(
                            {"execution": {"context": "jean-zay"}}
                            if dependency_state == "other-route"
                            else {}
                        ),
                    }
                ),
            ),
        )
    request["depends_on"] = [dependency]
    monkeypatch.setattr(
        workflow.workspaces,
        "commit_branch",
        lambda *args, **kwargs: pytest.fail("source effect before admission"),
    )
    scheduler = FakeScheduler(workflow, False)
    monkeypatch.setattr(workflow, "scheduler_for", lambda *_: scheduler)
    with pytest.raises(ValueError, match=REFUSALS[dependency_state]):
        await workflow.controller.call(eid, "submit_job", request)
    assert store.rows("SELECT * FROM jobs WHERE experiment_id=? AND intent_id!=?", (eid, dependency)) == []
    assert scheduler.submissions == 0


async def test_completed_dependency_admits_once_through_controller(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    _, eid, action, parent_request = setup_request(workflow, tmp_path)
    accept(store, eid, parent_request)
    pool = workflow.agent_pool
    pool.claim(
        role="research",
        source_table="agent_actions",
        row=action,
        owner=("experiment", eid),
        slot=pool.primary,
    )
    scheduler = FakeScheduler(workflow, False)
    monkeypatch.setattr(workflow, "scheduler_for", lambda *_: scheduler)

    await workflow.controller.call(eid, "submit_job", parent_request)
    parent_id = parent_request["request_id"]
    with store.tx() as db:
        db.execute("UPDATE jobs SET state='complete' WHERE intent_id=?", (parent_id,))

    child_request = {**parent_request, "request_id": str(uuid4()), "depends_on": [parent_id]}
    receipt = await workflow.controller.call(eid, "submit_job", child_request)
    replay = await workflow.controller.call(eid, "submit_job", child_request)
    assert receipt == replay
    assert receipt["intent_id"] == child_request["request_id"]
    assert scheduler.submissions == 2
    with pytest.raises(Conflict, match="another submission"):
        await workflow.controller.call(eid, "submit_job", {**child_request, "depends_on": []})
    assert scheduler.submissions == 2


class ChainScheduler:
    """Synthetic local scheduler recording the exact dependency gates it was sent."""

    def __init__(self):
        self.sent = []

    async def preflight(self, *args):
        pass

    async def submit(self, intent, script, root, *, resources, dependencies=()):
        self.sent.append((intent, list(dependencies), Path(script).read_text()))  # noqa: ASYNC240
        return str(100 + len(self.sent))


def chain_runtime(workflow, tmp_path, monkeypatch):
    store = workflow.store
    _, eid, action, request = setup_request(workflow, tmp_path)
    accept(store, eid, request)
    pool = workflow.agent_pool
    pool.claim(
        role="research",
        source_table="agent_actions",
        row=action,
        owner=("experiment", eid),
        slot=pool.primary,
    )
    workflow.config.slurm.max_concurrent_jobs = 4
    scheduler = ChainScheduler()
    monkeypatch.setattr(workflow, "scheduler_for", lambda *_: scheduler)
    return eid, request, scheduler


def stage(request, *depends_on):
    return {**request, "request_id": str(uuid4()), "depends_on": list(depends_on)}


async def test_one_turn_chain_gates_on_active_jobs_and_exports_their_roots(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    eid, request, scheduler = chain_runtime(workflow, tmp_path, monkeypatch)
    train = await workflow.controller.call(eid, "submit_job", stage(request))
    evaluate_request = stage(request, train["intent_id"])
    evaluate = await workflow.controller.call(eid, "submit_job", evaluate_request)
    report = await workflow.controller.call(
        eid, "submit_job", stage(request, train["intent_id"], evaluate["intent_id"])
    )

    assert [receipt["state"] for receipt in (train, evaluate, report)] == ["submitted"] * 3
    assert [(sent[0], sent[1]) for sent in scheduler.sent] == [
        (train["intent_id"], []),
        (evaluate["intent_id"], ["101"]),
        (report["intent_id"], ["101", "102"]),
    ]
    roots = {
        row["intent_id"]: row["execution_root"]
        for row in store.rows("SELECT intent_id,execution_root FROM jobs WHERE experiment_id=?", (eid,))
    }
    assert "EXPERIMENT_DEPENDENCIES" not in scheduler.sent[0][2]
    exported = next(
        line
        for line in scheduler.sent[2][2].splitlines()
        if line.startswith("export EXPERIMENT_DEPENDENCIES=")
    )
    assert json.loads(shlex.split(exported.removeprefix("export EXPERIMENT_DEPENDENCIES="))[0]) == {
        train["intent_id"]: roots[train["intent_id"]],
        evaluate["intent_id"]: roots[evaluate["intent_id"]],
    }
    # A replay adopts the saved receipt and sends nothing.
    assert await workflow.controller.call(eid, "submit_job", evaluate_request) == evaluate
    assert len(scheduler.sent) == 3


async def test_complete_dependencies_need_no_gate_beside_active_ones(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    eid, request, scheduler = chain_runtime(workflow, tmp_path, monkeypatch)
    finished = await workflow.controller.call(eid, "submit_job", stage(request))
    delivering = await workflow.controller.call(eid, "submit_job", stage(request))
    active = await workflow.controller.call(eid, "submit_job", stage(request))
    with store.tx() as db:
        db.execute("UPDATE jobs SET state='complete' WHERE intent_id=?", (finished["intent_id"],))
        # Saved successful accounting whose result is still being delivered.
        db.execute(
            "UPDATE jobs SET scheduler_state='COMPLETED',exit_code='0:0' WHERE intent_id=?",
            (delivering["intent_id"],),
        )

    child = await workflow.controller.call(
        eid,
        "submit_job",
        stage(request, finished["intent_id"], delivering["intent_id"], active["intent_id"]),
    )
    assert child["state"] == "submitted"
    assert scheduler.sent[-1][:2] == (child["intent_id"], [active["job_id"]])


async def test_a_job_cannot_depend_on_itself(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    eid, request, scheduler = chain_runtime(workflow, tmp_path, monkeypatch)
    request["depends_on"] = [request["request_id"]]
    with pytest.raises(ValueError, match="cannot depend on itself"):
        await workflow.controller.call(eid, "submit_job", request)
    assert store.rows("SELECT * FROM jobs WHERE experiment_id=?", (eid,)) == []
    assert scheduler.sent == []


async def test_queued_dependent_jobs_count_toward_the_concurrent_job_cap(runtime, tmp_path, monkeypatch):
    store, _, _, workflow = runtime
    eid, request, scheduler = chain_runtime(workflow, tmp_path, monkeypatch)
    workflow.config.slurm.max_concurrent_jobs = 2
    parent = await workflow.controller.call(eid, "submit_job", stage(request))
    await workflow.controller.call(eid, "submit_job", stage(request, parent["intent_id"]))
    with pytest.raises(ValueError, match="queued dependent jobs count toward it"):
        await workflow.controller.call(eid, "submit_job", stage(request, parent["intent_id"]))
    assert len(scheduler.sent) == 2


async def test_slurm_argv_gates_with_afterok_and_kills_on_invalid_dependency(tmp_path):
    from experimenttracker.config import JobResources, SlurmConfig
    from experimenttracker.slurm import SlurmScheduler, dependency_args

    calls = []

    class Recording(SlurmScheduler):
        async def command(self, *args, **kwargs):
            calls.append(args)
            return "77;cluster"

    scheduler = Recording(SlurmConfig(partition="cpu", max_concurrent_jobs=None))
    resources = JobResources(partition="cpu")
    script = tmp_path / "job.sh"
    await scheduler.preflight("intent", script, tmp_path, resources)
    assert await scheduler.submit("intent", script, tmp_path, resources=resources) == "77"
    assert (
        await scheduler.submit("intent", script, tmp_path, resources=resources, dependencies=["41", "42"])
        == "77"
    )
    preflight, plain, gated = calls
    assert not any(arg.startswith("--dependency") for arg in preflight + plain)
    assert gated[-3:] == ("--dependency=afterok:41:42", "--kill-on-invalid-dep=yes", str(script))
    assert dependency_args([]) == []
    for invalid in (["demo-1"], ["41", "41"], ["1;2"]):
        with pytest.raises(ValueError, match="unique numeric"):
            dependency_args(invalid)


async def test_demo_scheduler_runs_after_its_parent_and_cancels_after_a_failed_one(tmp_path):
    from experimenttracker.slurm import DemoScheduler

    scheduler = DemoScheduler(tmp_path / "demo")
    ran = tmp_path / "ran"
    ok, bad, child = tmp_path / "ok.sh", tmp_path / "bad.sh", tmp_path / "child.sh"
    ok.write_text("exit 0\n")
    bad.write_text("exit 3\n")
    child.write_text(f"echo ran >> {shlex.quote(str(ran))}\n")
    passed = await scheduler.submit("passed", ok, tmp_path)
    failed = await scheduler.submit("failed", bad, tmp_path)

    gated = await scheduler.submit("after-pass", child, tmp_path, dependencies=[passed])
    assert (await scheduler.observe(gated)).state == "COMPLETED"
    assert ran.read_text() == "ran\n"
    cancelled = await scheduler.submit("after-fail", child, tmp_path, dependencies=[passed, failed])
    observed = await scheduler.observe(cancelled)
    assert (observed.state, observed.exit_code) == ("CANCELLED", "0:0")
    assert ran.read_text() == "ran\n"


async def test_demo_chain_parent_failure_settles_child_with_its_dependency_named(
    runtime, tmp_path, monkeypatch
):
    from experimenttracker.research import wakeups
    from experimenttracker.research.demo import _ResearchDemoScheduler

    store, _, _, workflow = runtime
    eid, request, _ = chain_runtime(workflow, tmp_path, monkeypatch)
    scheduler = _ResearchDemoScheduler(tmp_path / "demo-scheduler")
    monkeypatch.setattr(workflow, "scheduler_for", lambda *_: scheduler)
    parent = await workflow.controller.call(
        eid, "submit_job", {**stage(request), "command": ["python3", "-c", "raise SystemExit(3)"]}
    )
    child = await workflow.controller.call(eid, "submit_job", stage(request, parent["intent_id"]))
    assert scheduler.submissions == 2

    await workflow.observe_jobs()
    saved = {
        row["intent_id"]: row
        for row in store.rows(
            "SELECT intent_id,state,scheduler_state,error FROM jobs WHERE experiment_id=?", (eid,)
        )
    }
    assert saved[parent["intent_id"]]["state"] == "failed"
    assert saved[child["intent_id"]] == {
        "intent_id": child["intent_id"],
        "state": "failed",
        "scheduler_state": "CANCELLED",
        "error": f"dependency {parent['intent_id']} failed; Slurm cancelled this dependent job",
    }
    reasons = [
        json.loads(row["reason"])
        for row in store.rows("SELECT reason FROM agent_wakeups WHERE experiment_id=?", (eid,))
    ]
    assert {"event": wakeups.JOB_TERMINAL, "source_id": child["intent_id"]} in reasons
