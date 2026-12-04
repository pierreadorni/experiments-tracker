"""Validate immutable C4 Jean Zay execution metadata against its job identity."""

import re
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from ..execution_settings import ExecutionSettings

# The only directory variables ExecutionSettings accepts in ``remote_project``.
_VARIABLE_PROJECT = re.compile(r"\$(?:WORK|SCRATCH|HOME)/(.*)", re.DOTALL)


def remote_base_matches(settings, base):
    """Whether a saved absolute ``remote_base`` is the route this project setting names.

    An absolute setting must be saved unchanged. A ``$WORK/``, ``$SCRATCH/`` or
    ``$HOME/`` setting is expanded once on the login node when the route is
    resolved, so its saved base is a non-empty absolute prefix followed by exactly
    the setting's suffix (trailing slashes aside). Neither form may contain ``..``.
    """
    if not isinstance(base, str) or "\0" in base or "\n" in base:
        return False
    path = PurePosixPath(base)
    if not path.is_absolute() or ".." in path.parts:
        return False
    expected = settings.remote_project
    match = _VARIABLE_PROJECT.fullmatch(expected)
    if match is None:
        return PurePosixPath(expected).is_absolute() and base == expected
    suffix = "/" + match[1].rstrip("/")
    normalized = base.rstrip("/")
    if suffix == "/" or not normalized.endswith(suffix):
        return False
    prefix = normalized[: -len(suffix)]
    return prefix.startswith("/") and prefix.rstrip("/") != ""


def validate_remote_route(experiment, intent_id, execution, local_run):
    """Reject route metadata that does not name this experiment's exact attempt."""
    if not isinstance(execution, dict):
        raise ValueError("saved remote execution route is missing, invalid, or incompatible")
    expected = experiment["contract"].get("execution", {}).get("context")
    try:
        settings = ExecutionSettings.model_validate(execution.get("settings"))
    except (ValidationError, TypeError, ValueError) as exc:
        raise ValueError("saved remote execution route is missing, invalid, or incompatible") from exc
    layout = execution.get("layout")
    if not isinstance(layout, dict):
        raise ValueError("saved remote execution route is missing, invalid, or incompatible")
    base = layout.get("remote_base")
    run = layout.get("remote_run")
    project = layout.get("remote_project")
    local_project = layout.get("local_project")
    if not isinstance(local_run, str):
        raise ValueError("saved remote execution route is missing, invalid, or incompatible")
    root = Path(local_run)
    try:
        canonical_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        canonical_root = None
    expected_prefix = (
        f"{base.rstrip('/')}/.experimenttracker/executions/{experiment['id']}/{intent_id}"
        if isinstance(base, str)
        else ""
    )
    if (
        expected != "jean-zay"
        or (execution or {}).get("context") != expected
        or settings.context != expected
        or layout.get("host") != settings.ssh_host
        or not isinstance(base, str)
        or not remote_base_matches(settings, base)
        or not isinstance(run, str)
        or run != expected_prefix + "/run"
        or not isinstance(project, str)
        or project != expected_prefix + "/project"
        or layout.get("local_run") != local_run
        or not isinstance(local_project, str)
        or not Path(local_project).is_absolute()
        or not root.is_absolute()
        or root.is_symlink()
        or canonical_root != root
        or root.name != intent_id
        or root.parent.name != "attempts"
        or execution.get("memory_allocation")
        != "cluster-assigned; --mem is not submitted; memory_mb_per_job is a planning estimate"
    ):
        raise ValueError("saved remote execution route is missing, invalid, or incompatible")
    return settings, layout
