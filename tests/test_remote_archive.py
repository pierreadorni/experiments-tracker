"""Zipping finished Jean Zay jobs' remote source snapshots (one zip, never discarded)."""

import json
import subprocess
from pathlib import Path

import pytest
from test_research_job_observe import remote_job

from experimenttracker import clock
from experimenttracker.engine import gitworkspace
from experimenttracker.research import remote_archive
from experimenttracker.store import encode
from experimenttracker.workspaces import WorkspaceUnavailable, git

# ---------------------------------------------------------------- remote script


def run_script(*runs):
    result = subprocess.run(
        ["sh", "-c", remote_archive.ARCHIVE_SCRIPT, "sh", *map(str, runs)],
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(line.split("\t")[::-1] for line in result.stdout.splitlines())


def make_run(tmp_path, name="run"):
    run = tmp_path / name
    source = run / "c4-source" / "source" / "src"
    source.mkdir(parents=True)
    (source / "model.py").write_text("weights = 1\n")
    (run / "c4-source" / "job.sh").write_text("#!/bin/sh\n")
    (run / "et-intent-1.err").write_text("trace\n")
    return run


def zipped_names(run):
    return set(
        subprocess.run(
            ["unzip", "-Z1", str(run / "c4-source.zip")], capture_output=True, text=True
        ).stdout.split()
    )


def test_script_replaces_the_source_with_one_verified_read_only_zip(tmp_path):
    run = make_run(tmp_path)

    assert run_script(run) == {str(run): "archived"}

    assert not (run / "c4-source").exists()
    assert (run / "c4-source.zip").stat().st_mode & 0o777 == 0o440
    assert "c4-source/source/src/model.py" in zipped_names(run)
    assert (run / "et-intent-1.err").read_text() == "trace\n"
    assert not (run / ".c4-source.zip.tmp").exists()
    # Repeating the pass reports the same outcome without touching the zip.
    before = (run / "c4-source.zip").read_bytes()
    assert run_script(run) == {str(run): "archived"}
    assert (run / "c4-source.zip").read_bytes() == before


def test_script_finishes_an_interrupted_deletion_without_rezipping_a_partial_folder(tmp_path):
    run = make_run(tmp_path)
    subprocess.run(["zip", "-rqyX", "c4-source.zip", "c4-source"], cwd=run, check=True)
    complete = (run / "c4-source.zip").read_bytes()
    (run / "c4-source" / "source" / "src" / "model.py").unlink()  # the deletion was cut off

    assert run_script(run) == {str(run): "archived"}

    assert not (run / "c4-source").exists()
    assert (run / "c4-source.zip").read_bytes() == complete


def test_script_rezips_when_a_saved_zip_is_unusable_and_reports_each_folder(tmp_path):
    damaged = make_run(tmp_path, "damaged")
    (damaged / "c4-source.zip").write_bytes(b"not a zip")
    missing = tmp_path / "missing"
    empty = tmp_path / "empty"
    empty.mkdir()

    assert run_script(damaged, missing, empty) == {
        str(damaged): "archived",
        str(missing): "absent",
        str(empty): "absent",
    }
    assert "c4-source/source/src/model.py" in zipped_names(damaged)


def test_script_reports_a_failure_and_keeps_the_source(tmp_path):
    run = make_run(tmp_path)
    run.chmod(0o500)  # no room to write the zip
    try:
        assert run_script(run) == {str(run): "failed"}
        assert (run / "c4-source" / "job.sh").exists()
    finally:
        run.chmod(0o700)


# ---------------------------------------------------------------- engine pass


class ArchiveScheduler:
    def __init__(self, outcome="archived", error=None):
        self.outcome, self.error, self.calls = outcome, error, []

    async def remote_command(self, *args, timeout=30):
        self.calls.append(args)
        if self.error:
            raise self.error
        return "\n".join(f"{self.outcome}\t{run}" for run in args[4:])


async def final_remote_job(store, workflow, *, state="complete", observed_ago=600):
    exp, job = await remote_job(store, workflow)
    with store.tx() as db:
        db.execute(
            "UPDATE jobs SET state=?,observed_at=? WHERE intent_id=?",
            (state, clock.now() - observed_ago, job["intent_id"]),
        )
    return exp, store.one("SELECT * FROM jobs WHERE intent_id=?", (job["intent_id"],))


def remote_run(job):
    return json.loads(job["execution_manifest"])["execution"]["layout"]["remote_run"]


def events(store, eid):
    return [
        json.loads(row["payload"])
        for row in store.rows(
            "SELECT payload FROM events WHERE experiment_id=? AND kind=? ORDER BY seq",
            (eid, remote_archive.EVENT),
        )
    ]


@pytest.mark.asyncio
async def test_a_final_job_is_archived_once_and_saved(runtime):
    store, _, _, workflow = runtime
    exp, job = await final_remote_job(store, workflow)
    scheduler = ArchiveScheduler()
    workflow.scheduler_for = lambda *_: scheduler

    assert await remote_archive.archive_finished_sources(workflow) == 1
    assert scheduler.calls == [("sh", "-c", remote_archive.ARCHIVE_SCRIPT, "sh", remote_run(job))]
    assert events(store, exp["id"]) == [{"intent_id": job["intent_id"], "outcome": "archived"}]

    # A saved outcome is never requested again, including after a restart.
    workflow.archived_sources = None
    assert await remote_archive.archive_finished_sources(workflow) == 0
    assert len(scheduler.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["submitted", "submitting", "agent"])
async def test_an_unfinished_job_keeps_its_source(runtime, state):
    store, _, _, workflow = runtime
    exp, job = await final_remote_job(store, workflow, state=state)
    scheduler = ArchiveScheduler()
    workflow.scheduler_for = lambda *_: scheduler

    assert await remote_archive.archive_finished_sources(workflow) == 0
    assert scheduler.calls == [] and events(store, exp["id"]) == []


@pytest.mark.asyncio
async def test_a_just_finished_job_waits_for_the_grace_period(runtime):
    store, _, _, workflow = runtime
    _, job = await final_remote_job(store, workflow, observed_ago=5)
    scheduler = ArchiveScheduler()
    workflow.scheduler_for = lambda *_: scheduler

    assert await remote_archive.archive_finished_sources(workflow) == 0
    assert (
        await remote_archive.archive_finished_sources(workflow, clock.now() + remote_archive.GRACE_SECONDS)
        == 1
    )


@pytest.mark.asyncio
async def test_a_job_an_unfinished_dependent_names_keeps_its_source(runtime):
    store, _, _, workflow = runtime
    exp, job = await final_remote_job(store, workflow)
    manifest = json.loads(job["execution_manifest"])
    manifest["research_request"] = {"depends_on": [job["intent_id"]]}
    with store.tx() as db:
        dependent = {
            **job,
            "intent_id": "dependent",
            "attempt": job["attempt"] + 1,
            "state": "submitted",
            "job_id": None,
            "execution_manifest": encode(manifest),
        }
        db.execute(
            f"INSERT INTO jobs({','.join(dependent)}) VALUES({','.join('?' * len(dependent))})",
            tuple(dependent.values()),
        )
    scheduler = ArchiveScheduler()
    workflow.scheduler_for = lambda *_: scheduler

    assert await remote_archive.archive_finished_sources(workflow) == 0

    with store.tx() as db:
        db.execute("UPDATE jobs SET state='failed' WHERE intent_id='dependent'")
    assert await remote_archive.archive_finished_sources(workflow) == 1
    assert scheduler.calls[0][4:] == (remote_run(job),)


@pytest.mark.asyncio
async def test_a_failed_attempt_is_retried_later_without_saving_an_outcome(runtime):
    store, _, _, workflow = runtime
    exp, _ = await final_remote_job(store, workflow, state="failed")
    scheduler = ArchiveScheduler(error=RuntimeError("ssh failed (255)"))
    workflow.scheduler_for = lambda *_: scheduler

    assert await remote_archive.archive_finished_sources(workflow) == 0
    assert await remote_archive.archive_finished_sources(workflow) == 0
    assert len(scheduler.calls) == 1  # backed off
    assert events(store, exp["id"]) == []

    scheduler.error, scheduler.outcome = None, "failed"
    later = clock.now() + remote_archive.RETRY_SECONDS + 1
    assert await remote_archive.archive_finished_sources(workflow, later) == 0
    assert len(scheduler.calls) == 2 and events(store, exp["id"]) == []

    scheduler.outcome = "absent"
    assert (
        await remote_archive.archive_finished_sources(workflow, later + remote_archive.RETRY_SECONDS + 1) == 0
    )
    assert [event["outcome"] for event in events(store, exp["id"])] == ["absent"]


@pytest.mark.asyncio
async def test_a_job_whose_saved_route_does_not_validate_is_never_touched(runtime):
    store, _, _, workflow = runtime
    exp, job = await final_remote_job(store, workflow)
    manifest = json.loads(job["execution_manifest"])
    manifest["execution"]["layout"]["remote_run"] = "/remote/project/elsewhere/run"
    with store.tx() as db:
        db.execute(
            "UPDATE jobs SET execution_manifest=? WHERE intent_id=?", (encode(manifest), job["intent_id"])
        )
    scheduler = ArchiveScheduler()
    workflow.scheduler_for = lambda *_: scheduler

    assert await remote_archive.archive_finished_sources(workflow) == 0
    assert scheduler.calls == []


# ---------------------------------------------------------------- local Git


def repository(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(
        root,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    return root, git(root, "rev-parse", "HEAD").decode().strip()


def test_one_exact_ref_is_read_without_name_guessing(tmp_path):
    root, head = repository(tmp_path)
    git(root, "update-ref", "refs/et/jobs/present", head)
    # A guessable look-alike must never answer for the exact ref it resembles.
    git(root, "update-ref", "refs/heads/refs/et/jobs/absent", head)

    assert gitworkspace._ref_commit(root, "refs/et/jobs/present") == head
    assert gitworkspace._ref_commit(root, "refs/et/jobs/absent") is None
    assert gitworkspace._ref_commit(root, "refs/heads/main") == head
    assert gitworkspace._ref_commit(root, "refs/heads/missing") is None


def test_git_failures_name_the_subcommand_and_kind_but_no_arguments(tmp_path, monkeypatch):
    root, _ = repository(tmp_path)

    with pytest.raises(WorkspaceUnavailable, match=r"git rev-parse exited 128"):
        git(root, "rev-parse", "--verify", "refs/et/jobs/private-name")

    def slow(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("git", 60)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(WorkspaceUnavailable, match=r"timed out \(git for-each-ref, 60 s\)") as raised:
        git(root, "-c", "user.name=x", "for-each-ref", "refs/et/jobs/private-name")
    assert "private-name" not in str(raised.value)

    def missing(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(WorkspaceUnavailable, match=r"could not start \(git status: No such file"):
        git(Path(root), "status")
