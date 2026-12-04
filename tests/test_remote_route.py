from uuid import uuid4

import pytest

from experimenttracker.execution_settings import ExecutionSettings
from experimenttracker.research.remote_route import remote_base_matches, validate_remote_route

EXPANDED = "/lustre/fswork/projects/rech/abc/uxyz/anyup-rs"
MEMORY = "cluster-assigned; --mem is not submitted; memory_mb_per_job is a planning estimate"


def jean_zay(remote_project):
    return ExecutionSettings(context="jean-zay", ssh_host="jz", remote_project=remote_project)


@pytest.mark.parametrize(
    ("setting", "base"),
    [
        ("$WORK/anyup-rs", EXPANDED),
        ("$WORK/anyup-rs", EXPANDED + "/"),
        ("$WORK/anyup-rs/", EXPANDED),
        ("$WORK/anyup-rs/", EXPANDED + "/"),
        ("$SCRATCH/runs/anyup-rs", "/lustre/fsn1/projects/rech/abc/uxyz/runs/anyup-rs"),
        ("$HOME/anyup-rs", "/linkhome/rech/genabc01/uxyz/anyup-rs"),
        ("/lustre/fswork/projects/rech/abc/uxyz/anyup-rs", EXPANDED),
    ],
)
def test_remote_base_accepts_the_saved_setting_or_its_login_node_expansion(setting, base):
    assert remote_base_matches(jean_zay(setting), base)


@pytest.mark.parametrize(
    ("setting", "base"),
    [
        ("$WORK/anyup-rs", "/lustre/fswork/projects/rech/abc/uxyz/other"),
        ("$WORK/anyup-rs", "/lustre/fswork/projects/rech/abc/uxyz/xanyup-rs"),
        ("$WORK/anyup-rs", "/lustre/fswork/anyup-rs/nested"),
        ("$WORK/runs/anyup-rs", EXPANDED),
        ("$WORK/anyup-rs", "lustre/fswork/projects/rech/abc/uxyz/anyup-rs"),
        ("$WORK/anyup-rs", "$WORK/anyup-rs"),
        ("$WORK/anyup-rs", "/lustre/fswork/../uxyz/anyup-rs"),
        ("$WORK/anyup-rs", "/anyup-rs"),
        ("$WORK/anyup-rs", "//anyup-rs"),
        ("$WORK/anyup-rs", "/lustre/uxyz\n/anyup-rs"),
        ("$WORK/anyup-rs", None),
        ("$WORK//", "/lustre/fswork//"),
        # An absolute setting keeps exact equality: no normalization or other folder.
        (EXPANDED, EXPANDED + "/"),
        (EXPANDED, "/lustre/fswork/projects/rech/abc/uxyz/other"),
        (EXPANDED, "/other" + EXPANDED),
    ],
)
def test_remote_base_refuses_other_relative_or_parent_paths(setting, base):
    assert not remote_base_matches(jean_zay(setting), base)


def route(tmp_path, setting, base, *, run_base=None):
    experiment = {"id": "experiment-1", "contract": {"execution": {"context": "jean-zay"}}}
    intent = str(uuid4())
    local_run = tmp_path / "attempts" / intent
    local_run.mkdir(parents=True)
    prefix = f"{(run_base or base).rstrip('/')}/.experimenttracker/executions/{experiment['id']}/{intent}"
    execution = {
        "context": "jean-zay",
        "settings": jean_zay(setting).model_dump(),
        "layout": {
            "host": "jz",
            "remote_base": base,
            "remote_run": prefix + "/run",
            "remote_project": prefix + "/project",
            "local_project": str(tmp_path / "checkout"),
            "local_run": str(local_run.resolve()),
        },
        "memory_allocation": MEMORY,
    }
    return experiment, intent, execution, str(local_run.resolve())


def test_saved_work_variable_route_validates_with_its_expanded_identity(tmp_path):
    experiment, intent, execution, local_run = route(tmp_path, "$WORK/anyup-rs", EXPANDED)
    settings, layout = validate_remote_route(experiment, intent, execution, local_run)
    assert settings.remote_project == "$WORK/anyup-rs"
    assert layout["remote_base"] == EXPANDED


@pytest.mark.parametrize(
    ("setting", "base", "run_base"),
    [
        ("$WORK/anyup-rs", "/lustre/fswork/projects/rech/abc/uxyz/other", None),
        ("$WORK/anyup-rs", "lustre/anyup-rs", None),
        ("$WORK/anyup-rs", "/lustre/../uxyz/anyup-rs", None),
        # The run and project prefixes still derive from the exact saved base.
        ("$WORK/anyup-rs", EXPANDED, "/lustre/fswork/projects/rech/abc/other/anyup-rs"),
        (EXPANDED, "/lustre/fswork/projects/rech/abc/other/anyup-rs", None),
    ],
)
def test_saved_route_refuses_a_base_or_prefix_outside_the_setting(tmp_path, setting, base, run_base):
    experiment, intent, execution, local_run = route(tmp_path, setting, base, run_base=run_base)
    with pytest.raises(ValueError, match="saved remote execution route"):
        validate_remote_route(experiment, intent, execution, local_run)


def test_saved_work_variable_route_keeps_intent_and_local_run_identity(tmp_path):
    experiment, intent, execution, local_run = route(tmp_path, "$WORK/anyup-rs", EXPANDED)
    with pytest.raises(ValueError, match="saved remote execution route"):
        validate_remote_route(experiment, str(uuid4()), execution, local_run)
    other = tmp_path / "attempts" / str(uuid4())
    other.mkdir()
    with pytest.raises(ValueError, match="saved remote execution route"):
        validate_remote_route(experiment, intent, execution, str(other.resolve()))


@pytest.mark.parametrize(
    ("setting", "login_value", "message"),
    [
        ("", "/unused", "Set the project's Jean Zay remote folder before compute"),
        ("$WORK/anyup-rs", "", "WORK is unavailable"),
        ("$WORK/anyup-rs", "/", "WORK is unavailable"),
        ("$WORK/anyup-rs", "/lustre/../uxyz", "absolute folder"),
    ],
)
def test_route_resolution_refuses_a_missing_or_unsafe_folder_before_any_layout(setting, login_value, message):
    import asyncio

    from experimenttracker.remote import RemoteSlurmScheduler
    from experimenttracker.slurm import ResourceUnavailable

    scheduler = object.__new__(RemoteSlurmScheduler)
    scheduler.layout = None
    scheduler.settings = jean_zay(setting)

    async def login(*args, **_kwargs):
        assert args == ("printenv", "WORK")
        return login_value

    scheduler.remote_command = login
    with pytest.raises(ResourceUnavailable, match=message):
        asyncio.run(scheduler.resolve())
    assert scheduler.layout is None
