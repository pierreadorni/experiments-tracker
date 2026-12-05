"""ET_PROGRESS parsing and the bounded remote stdout tail read."""

import base64
from types import SimpleNamespace

import pytest

from experimenttracker.progress import LOG_TAIL_BYTES, newer_progress, parse_job_progress, read_job_progress
from experimenttracker.remote import RemoteSlurmScheduler

JOB = {"intent_id": "intent-1", "job_id": "42", "started_at": 1000}


def line(**sample):
    import json

    return b"ET_PROGRESS " + json.dumps(sample).encode() + b"\n"


def test_parse_keeps_latest_valid_sample_and_ignores_invalid_lines():
    data = (
        line(completed=1, total=10, timestamp=1100)
        + b"plain output\n"
        + line(completed=11, total=10, timestamp=1200)  # completed > total
        + line(completed=2, total=0, timestamp=1200)  # zero total
        + line(completed=2, total=10, timestamp=900)  # before job start
        + line(completed=2, total=10, timestamp=9000)  # future
        + line(completed=2, total=10, timestamp="2026-01-01T00:00:00")  # no timezone
        + line(completed=2, total=10, timestamp=1150, eta_seconds=-1)
        + b'ET_PROGRESS {"completed": "3", "total": 10, "timestamp": 1150}\n'
        + b"ET_PROGRESS not json\n"
        + line(completed=4, total=10, timestamp=1300, eta_seconds=600)
        + line(completed=5, total=10, timestamp=1400)[:-1]  # unfinished
    )
    assert parse_job_progress(data, JOB, now=2000, truncated=False) == {
        "completed": 4,
        "total": 10,
        "reported_at": 1300,
        "eta_seconds": 600,
    }


def test_parse_accepts_iso_timestamp_and_drops_truncated_first_line():
    data = line(completed=7, total=10, timestamp=1500) + line(
        completed=3, total=10, timestamp="1970-01-01T00:20:00+00:00"
    )
    assert parse_job_progress(data, JOB, now=2000, truncated=True)["reported_at"] == 1200
    assert parse_job_progress(data, JOB, now=2000, truncated=False)["completed"] == 7


def test_local_read_requires_exact_log_name_and_regular_file(tmp_path):
    (tmp_path / "et-intent-1-42.out").write_bytes(line(completed=1, total=2, timestamp=1100))
    assert read_job_progress(tmp_path, JOB, now=2000)["completed"] == 1
    assert read_job_progress(tmp_path, {**JOB, "job_id": "../42"}, now=2000) is None
    assert read_job_progress(tmp_path, {**JOB, "job_id": "43"}, now=2000) is None
    (tmp_path / "et-intent-1-44.out").symlink_to(tmp_path / "et-intent-1-42.out")
    assert read_job_progress(tmp_path, {**JOB, "job_id": "44"}, now=2000) is None


def test_local_read_bounds_tail(tmp_path):
    early = line(completed=1, total=2, timestamp=1100)
    (tmp_path / "et-intent-1-42.out").write_bytes(early + b"x" * LOG_TAIL_BYTES + b"\n")
    assert read_job_progress(tmp_path, JOB, now=2000) is None


def test_newer_progress_never_regresses():
    old = {"completed": 5, "total": 10, "reported_at": 20, "eta_seconds": None}
    assert newer_progress(old, None) is old
    assert newer_progress(old, {**old, "completed": 1, "reported_at": 10}) is old
    assert newer_progress(None, old) is old


@pytest.mark.asyncio
async def test_remote_progress_reads_exact_bounded_tail_through_base64():
    calls = []
    payload = line(completed=2, total=8, timestamp=1100) + "é".encode()[:1]

    async def job_layout(job):
        return {"remote_run": "/remote/run"}

    async def remote_command(*args, timeout):
        calls.append(args)
        return base64.b64encode(payload).decode()

    fake = SimpleNamespace(job_layout=job_layout, remote_command=remote_command)
    sample = await RemoteSlurmScheduler.fetch_progress(fake, JOB, now=2000)

    assert sample == {"completed": 2, "total": 8, "reported_at": 1100, "eta_seconds": None}
    assert calls[0][0:2] == ("sh", "-c")
    assert f"tail -c {LOG_TAIL_BYTES}" in calls[0][2]
    assert calls[0][4] == "/remote/run/et-intent-1-42.out"
    assert await RemoteSlurmScheduler.fetch_progress(fake, {**JOB, "job_id": None}, now=2000) is None
    assert len(calls) == 1
