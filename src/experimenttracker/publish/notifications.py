"""Push text for published views: only a transition into owner attention notifies.

An experiment notifies when an attention item (``attention.derive``) is active now and was
not at the last publication the Worker accepted; progress, stages and holds the owner
cannot resolve never notify, and a muted experiment never does. The fingerprint names the
entering items, so the Worker's fingerprint comparison drops a replay of the same entry.
Golden cases: gateway/test/fixtures/notification_inputs.json and notification_expected.json.
"""

import json
import re
from urllib.parse import quote

ALL = "all"  # the device-wide follow key: every experiment in every project
_SAFE = "-_.!~*'()"


def _slice(text, limit):
    # JavaScript slices UTF-16 code units, not code points.
    units = text.encode("utf-16-le", "surrogatepass")
    return text if len(units) <= limit * 2 else units[: limit * 2].decode("utf-16-le", "surrogatepass")


def _stringify(value):
    # JSON.stringify writes lone surrogates as escapes; Python would emit them raw.
    return re.sub(
        "[\ud800-\udfff]",
        lambda m: f"\\u{ord(m.group()):04x}",
        json.dumps(value, ensure_ascii=False, separators=(",", ":")),
    )


_BODY = {
    "question": "Question: {}",
    "approval": "Approval needed: {}",
    "owner_turn": "Needs you: {}",
    "plan_review": "Plan ready for review: {}",
    "failed": "Stopped: {}",
    "hold": "Stopped: {}",
    "command_rejected": "{}",
    "report": "{}",
}


def experiment_link(exp, **extra):
    """``/?project=<p>&experiment=<id>`` plus ``report=<version>`` or ``focus=<kind>``."""
    contract = exp.get("contract") or {}
    project = exp.get("project_id") or (contract.get("project") or {}).get("id") or "test-project"
    query = [("project", project), ("experiment", exp["id"]), *((k, str(v)) for k, v in extra.items())]
    return "/?" + "&".join(f"{k}={quote(v, safe=_SAFE)}" for k, v in query)


def experiment_notification(exp, items, announced):
    """The notify envelope for the items entering attention, or None.

    ``items`` are the active attention items, most urgent first; ``announced`` the identities
    active at the last accepted publication, or None (no attention schema) for no push.
    """
    if announced is None or (exp.get("attention") or {}).get("muted"):
        return None
    entering = [i for i in items if i["id"] not in set(announced)]
    if not entering:
        return None
    top = entering[0]
    demo = "Demo · " if (exp.get("contract") or {}).get("synthetic_demo") else ""
    body = _slice(demo + _BODY[top["kind"]].format(top["text"]), 240)
    title = _slice(
        exp.get("title")
        or (exp.get("analysis") or {}).get("title")
        or exp.get("brief")
        or "ExperimentTracker",
        100,
    )
    if top["kind"] == "report":
        url = experiment_link(exp, report=top["id"].partition(":")[2])
    else:
        url = experiment_link(exp, focus=top["kind"])
    return {
        "fingerprint": _stringify(["attention", sorted(i["id"] for i in entering)]),
        "title": title,
        "body": body,
        "url": url,
        "alert": True,
        "targets": [f"experiment:{exp['id']}", ALL],
    }


NOTIFY_TARGETS_MAX = 50


def autopilot_notification(project_id, view):
    """One push per researcher_input, handoff or stalled notice, to every device following all
    experiments and to devices following one of the run's experiments.

    The newest such notice, resolved or not, names the fingerprint: resolving it never
    re-announces an older one. Experiment mutes do not apply.
    """
    if not (view.get("policy") or {}).get("notifications"):
        return None
    notices = sorted(
        (n for n in view.get("notices") or [] if n.get("kind") in ("researcher_input", "handoff", "stalled")),
        key=lambda n: n.get("created_at") or 0,
        reverse=True,
    )
    if not notices or notices[0].get("resolved_at"):
        return None
    # The Worker refuses a notify envelope with more than 50 targets.
    targets = [ALL, *(f"experiment:{e['experiment_id']}" for e in view.get("experiments") or [])]
    return {
        "fingerprint": _stringify(["autopilot", notices[0]["id"]]),
        "title": "Research Autopilot",
        "body": _slice(str(notices[0]["text"]), 240),
        "url": f"/?project={quote(project_id, safe=_SAFE)}&view=memory",
        "alert": True,
        "targets": targets[:NOTIFY_TARGETS_MAX],
    }
