"""Owner attention: one signal per experiment, derived here and published in every view.

Published as ``attention`` in each experiment projection::

    {"needs_you": None | {"kind", "text", "id", "acknowledgeable"},
     "unread_report": None | {"version"},
     "muted": bool}

``needs_you`` is the highest-priority blocking item addressed to the owner: an owner
question or approval (never one routed to the project orchestrator), a contract-4 turn
that ended ``needs_owner`` without an open request, a legacy plan review, a failed
experiment, a hold only the owner can resolve, or a refused command. Questions, turns and
reviews clear when answered; failures, holds and refusals also clear when acknowledged.
``unread_report`` is the newest ready report version above the version the owner last
opened. ``muted`` silences push only; Autopilot member experiments start muted.

Item identities are stable while the condition lasts: they name the push fingerprint and
the ``attention_ack`` target. A failure or hold is identified by the event that last
recorded a different phase or hold, so a repeated write of the same hold keeps its identity.
"""

import json
from collections import defaultdict

OWNER_HOLDS = {
    "needs_attention": "Needs your attention",
    "agent_dispatch_uncertain": "Agent turn outcome needs checking",
    "submission_uncertain": "Job submission outcome needs checking",
    "agent_unavailable": "Agent runtime unavailable",
    "turn_not_starting": "The next agent turn keeps failing to start",
    "agent_session_unavailable": "Experiment conversation unavailable",
    "cancellation_unconfirmed": "Cancellation not confirmed",
}
KINDS = ("approval", "question", "owner_turn", "plan_review", "failed", "hold", "command_rejected")
ACKNOWLEDGEABLE = frozenset({"failed", "hold", "command_rejected"})
_RANK = {kind: rank for rank, kind in enumerate(KINDS)}
_TERMINAL = ("complete", "failed", "cancelled")
TEXT_MAX = 240


def line(text, limit=TEXT_MAX):
    """One line of at most ``limit`` characters."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _rows(conn, sql, args=()):
    if hasattr(conn, "rows"):
        return conn.rows(sql, args)
    return [dict(row) for row in conn.execute(sql, args).fetchall()]


def _table(conn, name):
    return bool(_rows(conn, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


# The event that last recorded another value of a field: a stable identity for the current one.
_CHANGED = (
    "SELECT COALESCE(MAX(seq),0) AS seq FROM events WHERE experiment_id=? "
    "AND json_type(payload,?) IS NOT NULL AND COALESCE(json_extract(payload,?),'')!=?"
)


def changed_seq(conn, eid, field, value):
    path = "$." + field
    return _rows(conn, _CHANGED, (eid, path, path, value))[0]["seq"]


def facts(conn, experiments):
    """Saved owner state for each experiment, by id; tolerates older read-only schemas."""
    ids = [e["id"] for e in experiments]
    if not ids:
        return {}
    among = "experiment_id IN (SELECT value FROM json_each(?))"
    key = (json.dumps(ids),)
    saved = (
        {r["experiment_id"]: r for r in _rows(conn, f"SELECT * FROM experiment_attention WHERE {among}", key)}
        if _table(conn, "experiment_attention")
        else {}
    )
    acks = defaultdict(set)
    if _table(conn, "attention_acks"):
        for r in _rows(conn, f"SELECT experiment_id,item_id FROM attention_acks WHERE {among}", key):
            acks[r["experiment_id"]].add(r["item_id"])
    members = (
        {
            r["experiment_id"]
            for r in _rows(conn, f"SELECT experiment_id FROM autopilot_members WHERE {among}", key)
        }
        if _table(conn, "autopilot_members")
        else set()
    )
    ready = {
        r["experiment_id"]: r["version"]
        for r in _rows(
            conn,
            f"SELECT experiment_id,MAX(version) AS version FROM report_versions WHERE state='ready' AND {among} "
            "GROUP BY experiment_id",
            key,
        )
    }
    rejected = defaultdict(list)
    for r in _rows(
        conn,
        f"SELECT id,experiment_id,text,created_at FROM inbox WHERE kind='command_rejected' AND {among} "
        "ORDER BY created_at DESC,id",
        key,
    ):
        rejected[r["experiment_id"]].append(r)
    turns = {
        r["experiment_id"]: r
        for r in _rows(
            conn,
            "SELECT a.experiment_id,a.id,a.state,a.result FROM agent_actions a WHERE a.phase='research' "
            f"AND a.{among} AND a.rowid=(SELECT b.rowid FROM agent_actions b WHERE "
            "b.experiment_id=a.experiment_id AND b.phase='research' ORDER BY b.created_at DESC,b.rowid DESC LIMIT 1)",
            key,
        )
    }
    found = {}
    for exp in experiments:
        eid, row = exp["id"], saved.get(exp["id"])
        hold = exp.get("hold_reason")
        found[eid] = {
            "muted": bool(row["muted"]) if row and row["muted"] is not None else eid in members,
            "report_seen": row["report_seen"] if row else 0,
            "acks": sorted(acks[eid]),
            "newest_ready": ready.get(eid, 0),
            "rejected": [{"id": r["id"], "text": r["text"]} for r in rejected[eid]],
            "turn": _turn(turns.get(eid)),
            "failed_seq": changed_seq(conn, eid, "phase", "failed") if exp["phase"] == "failed" else 0,
            "hold_seq": changed_seq(conn, eid, "hold_reason", hold) if hold in OWNER_HOLDS else 0,
        }
    return found


def _turn(action):
    if not action:
        return None
    end = _json(action["result"]) if action["state"] == "completed" else None
    status = end.get("status") if isinstance(end, dict) else None
    summary = end.get("summary") if isinstance(end, dict) and isinstance(end.get("summary"), str) else ""
    return {"id": action["id"], "status": status, "summary": summary}


def _request_text(pending):
    params = pending.get("params") if isinstance(pending.get("params"), dict) else {}
    questions = params.get("questions") if isinstance(params.get("questions"), list) else []
    question = questions[0].get("question") if questions and isinstance(questions[0], dict) else None
    objective = params.get("objective")
    for text in (objective, question, params.get("reason")):
        if isinstance(text, str) and text.strip():
            return line(text)
    return "Your response is needed"


def _item(kind, identity, text):
    return {"kind": kind, "id": identity, "text": line(text), "acknowledgeable": kind in ACKNOWLEDGEABLE}


def derive(exp, saved):
    """Return ``(attention, items)``: the published view and every active item, most urgent first.

    ``items`` holds each needs_you candidate and, last, the unread report (kind ``report``).
    """
    phase, hold = exp["phase"], exp.get("hold_reason")
    contract = exp.get("contract") or {}
    pending = exp.get("pending_request")
    items = []
    if (
        isinstance(pending, dict)
        and not pending.get("expired")
        and not pending.get("answer")
        and not pending.get("respondent")
        and phase not in ("failed", "cancelled")
    ):
        approval = pending.get("kind") == "approval" or str(pending.get("method", "")).endswith(
            "requestApproval"
        )
        items.append(
            _item(
                "approval" if approval else "question",
                f"request:{pending.get('id') or pending.get('rpc_id') or ''}",
                _request_text(pending),
            )
        )
    turn = saved.get("turn")
    represented = isinstance(pending, dict) and not pending.get("expired")
    if (
        contract.get("execution_contract") == 4
        and phase not in _TERMINAL
        and turn
        and turn["status"] == "needs_owner"
        and not represented
    ):
        items.append(_item("owner_turn", f"turn:{turn['id']}", turn["summary"] or "The agent needs you"))
    review = exp.get("plan_review")
    if (
        isinstance(review, dict)
        and review.get("state") == "awaiting_review"
        and phase not in ("failed", "cancelled")
    ):
        items.append(
            _item(
                "plan_review",
                f"plan_review:{review.get('revision')}",
                review.get("summary") or "Plan ready for review",
            )
        )
    if phase == "failed":
        items.append(
            _item("failed", f"failed:{saved['failed_seq']}", exp.get("error") or "Experiment failed")
        )
    if hold in OWNER_HOLDS and (phase not in _TERMINAL or hold == "cancellation_unconfirmed"):
        items.append(_item("hold", f"hold:{hold}:{saved['hold_seq']}", OWNER_HOLDS[hold]))
    for notice in saved.get("rejected", []):
        items.append(_item("command_rejected", f"command_rejected:{notice['id']}", notice["text"]))
    acks = set(saved.get("acks", []))
    items = sorted(
        (i for i in items if not (i["acknowledgeable"] and i["id"] in acks)), key=lambda i: _RANK[i["kind"]]
    )
    newest = saved.get("newest_ready", 0)
    unread = {"version": newest} if newest > saved.get("report_seen", 0) else None
    attention = {"needs_you": items[0] if items else None, "unread_report": unread, "muted": saved["muted"]}
    if unread:
        items.append(
            {
                "kind": "report",
                "id": f"report:{newest}",
                "text": f"Report v{newest} ready",
                "acknowledgeable": False,
            }
        )
    return attention, items


def evaluate(conn, exp):
    return derive(exp, facts(conn, [exp])[exp["id"]])


def live_experiments(conn):
    """The saved fields attention derives from, for every live experiment."""
    experiments = []
    for row in _rows(
        conn,
        "SELECT id,phase,hold_reason,error,contract,pending_request,plan_review FROM experiments "
        "WHERE deleted_at IS NULL",
    ):
        for field in ("contract", "pending_request", "plan_review"):
            row[field] = _json(row[field])
        experiments.append(row)
    return experiments


def project_counts(conn):
    """``{project_id: {needs_you, unread_reports, autopilot_notices}}`` over live experiments."""
    experiments = live_experiments(conn)
    counts = defaultdict(lambda: {"needs_you": 0, "unread_reports": 0, "autopilot_notices": 0})
    saved = facts(conn, experiments)
    for exp in experiments:
        attention, _ = derive(exp, saved[exp["id"]])
        project = (exp["contract"] or {}).get("project", {}).get("id", "test-project")
        counts[project]["needs_you"] += attention["needs_you"] is not None
        counts[project]["unread_reports"] += attention["unread_report"] is not None
    if _table(conn, "autopilot_notices"):
        for row in _rows(
            conn,
            "SELECT r.project_id,COUNT(*) AS n FROM autopilot_notices n JOIN autopilot_runs r ON r.id=n.run_id "
            "WHERE n.resolved_at IS NULL AND n.kind IN ('researcher_input','handoff') GROUP BY r.project_id",
        ):
            counts[row["project_id"]]["autopilot_notices"] = row["n"]
    return dict(counts)


EMPTY_COUNTS = {"needs_you": 0, "unread_reports": 0, "autopilot_notices": 0}


# Owner commands; each runs inside ``Store.command``'s transaction.


def _upsert(db, eid, column, value, now, *, merge="excluded.{c}"):
    db.execute(
        f"INSERT INTO experiment_attention(experiment_id,{column},updated_at) VALUES(?,?,?) "
        f"ON CONFLICT(experiment_id) DO UPDATE SET {column}={merge.format(c=column)},updated_at=excluded.updated_at",
        (eid, value, now),
    )


def save_report_seen(db, eid, version, now):
    """Seen version = max(saved, version), bounded by the versions that exist."""
    newest = db.execute(
        "SELECT COALESCE(MAX(version),0) FROM report_versions WHERE experiment_id=?", (eid,)
    ).fetchone()[0]
    _upsert(
        db, eid, "report_seen", min(version, newest), now, merge="MAX(experiment_attention.{c},excluded.{c})"
    )


def save_muted(db, eid, muted, now):
    _upsert(db, eid, "muted", int(bool(muted)), now)


def acknowledge(db, exp, identity, request_id, now):
    """Acknowledge a current acknowledgeable item. Return ``acknowledged``, ``stale`` (nothing
    changes) or ``refused`` (a question, turn or review clears only when answered)."""
    _, items = evaluate(db, exp)
    item = next((i for i in items if i["id"] == identity), None)
    if item is None:
        return "stale"
    if not item["acknowledgeable"]:
        return "refused"
    db.execute("INSERT OR IGNORE INTO attention_acks VALUES(?,?,?,?)", (exp["id"], identity, request_id, now))
    return "acknowledged"


# Push bookkeeping: the items active at the last accepted publication.


def announced(conn, eid):
    """The identities announced at the last accepted publication: [] for an experiment that has
    announced nothing yet, so its first publication pushes what already needs the owner. None
    only before the schema has attention."""
    if not _table(conn, "experiment_attention"):
        return None
    rows = _rows(conn, "SELECT announced FROM experiment_attention WHERE experiment_id=?", (eid,))
    if not rows or rows[0]["announced"] is None:
        return []
    return json.loads(rows[0]["announced"])


def baseline(db):
    """At the upgrade: record every live experiment's active items as already announced, so
    history stays quiet while anything entering attention afterwards pushes. Return the ids."""
    experiments = live_experiments(db)
    saved = facts(db, experiments)
    for exp in experiments:
        _, items = derive(exp, saved[exp["id"]])
        db.execute(
            "UPDATE experiment_attention SET announced=? WHERE experiment_id=?",
            (json.dumps(sorted(i["id"] for i in items)), exp["id"]),
        )
    return [exp["id"] for exp in experiments]


def republish(store):
    """Once after the upgrade, before a relay cycle: bump each marked live view's revision with
    an event (without moving ``updated_at``) so the hosted copy gains ``attention``. Return the
    experiment ids."""
    if not _table(store, "experiment_attention"):
        return []
    with store.tx() as db:
        marked = [
            r["experiment_id"]
            for r in db.execute(
                "SELECT a.experiment_id FROM experiment_attention a JOIN experiments e ON e.id=a.experiment_id "
                "WHERE a.republish=1 AND e.deleted_at IS NULL ORDER BY e.created_at"
            ).fetchall()
        ]
        for eid in marked:
            store.emit(db, eid, "attention_upgraded", touch=False)
        db.execute("UPDATE experiment_attention SET republish=NULL WHERE republish IS NOT NULL")
    return marked


def save_announced(store, eid, identities, now):
    """Publication bookkeeping, not a domain change: it emits no event."""
    with store.tx() as db:
        db.execute(
            "INSERT INTO experiment_attention(experiment_id,announced,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(experiment_id) DO UPDATE SET announced=excluded.announced",
            (eid, json.dumps(sorted(identities)), now),
        )
