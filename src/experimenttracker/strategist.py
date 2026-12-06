"""The Autopilot Strategist: a fresh, tool-free turn that decides a run's direction.

A Strategist session is one ``agent_actions`` row with phase ``strategist`` on the
run's lead experiment. Its exact prompt is built from saved project state and saved
before dispatch. Each session starts a new thread, so it reads the project from the
ledger and the reports instead of from the lead's conversation. A completed session
publishes the next ``strategy`` document version and wakes the lead, which follows
the note's decision or records in its ledger why not. Nobody approves the note: the
run decides its own direction.
"""

import json
from typing import Literal
from uuid import uuid4

from pydantic import Field

from . import autopilot_policy, clock
from .autopilot_budget import WEEK
from .autopilot_models import AutopilotPolicy
from .config import StrictModel
from .core import action_obligations
from .store import encode

PHASE = "strategist"
DOCUMENT = "strategy"
# A new session needs news (a finished member, a phase boundary, an owner message,
# a refused lead done) and at least MIN_INTERVAL since the last one, or a week.
MIN_INTERVAL = 4 * 3600
STRATEGY_PHASES = ("main_argument", "ablations")
UNSETTLED = ("pending", "dispatching", "running")
DEFAULT_EFFORT = "high"
MAX_REPORT_BYTES = 6000
MAX_REPORTS_BYTES = 50000
MAX_DOCUMENT_BYTES = 12000
_TRUNCATED = " [truncated]"


class Direction(StrictModel):
    id: str = Field(min_length=1, max_length=20)
    title: str = Field(min_length=1, max_length=200)
    kind: Literal["task_change", "claim_change", "same_line", "long_shot"]
    probe_gpu_hours: float = Field(ge=0, le=10000)
    probe_days: float = Field(ge=0, le=100)
    rank: int = Field(ge=1, le=20)


class StrategyNote(StrictModel):
    schema_version: Literal[1] = 1
    note: str = Field(min_length=1, max_length=40000)
    decision: Literal["continue", "branch", "pivot"]
    directions: list[Direction] = Field(min_length=1, max_length=12)
    first_brief: str = Field(min_length=1, max_length=4000)
    owner_questions: list[str] = Field(default_factory=list, max_length=3)


ROLE = """STRATEGIST SESSION

You are the Strategist of an autonomous research project run by Experiment Tracker's Autopilot.

Autopilot has three kinds of agents. Experimenters design, implement and run one bounded experiment each on a Slurm cluster, then write a report; they are competent and careful. The Coordinator (the run's lead) turns decisions into experiments: it writes their briefs, approves their compute, answers their questions and keeps budgets and the calendar. You, the Strategist, decide where the project goes. You never run anything: you read what the project has learned and decide what is worth learning next.

Do the thinking a good senior researcher does between experiments: notice which results are surprising and refuse to let them pass unexplained; ask what the method is actually good at, which may differ from what the project first assumed; recognise when the current line is exhausted and when a sideways move (a different task, claim or framing) would be worth more than one more control on the same question; choose the next experiments for how much they would change the project's direction, per GPU-hour.

Negative and null results are evidence, not failure. A project that started as "does X help task Y?" and ends as "X helps task Z, for this reason" is a success. Being careful is the Experimenters' job: yours is to be curious, bold and concrete. Obvious next steps are allowed, but they must compete against non-obvious ones and win on merit. Check each proposal against what has already been run, so you never propose a test the reports already answer.

The run is autonomous: your decision is acted on without the owner's review. Ask the owner only for what only the owner can provide, such as access to data, models or compute; never ask the owner to choose a direction.

Work from this document alone. Do not run commands, open files or browse. Use your own knowledge of the literature; cite a paper only when you are confident it exists, and mark any recollection you are unsure of as uncertain.
"""

TASK = """YOUR TASK

Write the strategy note in the `note` field as Markdown, with exactly these sections:

### 1. What we now know
One paragraph: the strongest claim the evidence supports, as sharply as it allows, and what it does not support.

### 2. Surprises and unexplained results
Every result that does not fit a simple story. For each, at least two competing explanations and the observation that would tell them apart.

### 3. Reframing
Answer concretely, in a few sentences each:
1. What is the method or intervention actually doing, and which downstream use should be most sensitive to that?
2. Which tasks, regimes or settings are most likely to show the effect, and why might the tested settings be the ones where it matters least?
3. What did prior work find, and which of its successful settings has this project not tried?
4. Is the owner's original premise worth testing more directly, or reframing?
5. If this project fails, what will the post-mortem say it missed?

### 4. Candidate directions
At least 5 directions, including at least one that changes the task, one that changes the claim, one that stays close to the current line and one long shot. For each: hypothesis (one sentence), why it could matter, the cheapest decisive probe on resources already available (with GPU-hours and calendar time), the result that would make it the paper's main line, and its main risk.

### 5. Decision
Continue the current line, branch (keep the main line and run one or two scouting probes) or pivot. Rank what to run in the next 7 days within the open-experiment limit, and justify the ranking.

Then fill the structured fields: `decision`; `directions` (each with id, title, kind, probe_gpu_hours, probe_days and rank, matching section 4); `first_brief`, the brief for the first experiment as the Coordinator would hand it to an Experimenter (the question, the data and model, the comparison, the metric and what to report, in under 200 words); and `owner_questions`, empty unless the run is blocked on something only the owner can provide.

Keep the note under 2,500 words. Depth beats length.
"""


def _fit(text, limit):
    encoded = (text or "").encode()
    if len(encoded) <= limit:
        return text or ""
    return encoded[: max(0, limit - len(_TRUNCATED))].decode("utf-8", "ignore") + _TRUNCATED


def report_text(document):
    """The prose of a saved structured report: headings, paragraphs and figure captions."""
    value = json.loads(document)
    if not isinstance(value, dict):
        return str(value)
    blocks = value.get("blocks", [])
    lines = []
    for block in blocks:
        if block.get("kind") == "heading" and block.get("text"):
            lines.append(f"**{block['text'].strip()}**")
        elif block.get("kind") == "paragraph" and block.get("text"):
            lines.append(block["text"].strip())
        elif block.get("kind") in ("figure", "metric_plot"):
            caption = " ".join(part.strip() for part in (block.get("caption"), block.get("alt")) if part)
            if caption:
                lines.append(f"_Figure: {caption}_")
    return "\n\n".join(lines)


def _run(db, run_id):
    run = db.execute("SELECT * FROM autopilot_runs WHERE id=?", (run_id,)).fetchone()
    policy = AutopilotPolicy.model_validate_json(
        db.execute(
            "SELECT policy FROM autopilot_policies WHERE run_id=? AND revision=?",
            (run_id, run["policy_revision"]),
        ).fetchone()["policy"]
    )
    return run, policy


def _document(db, run_id, name):
    row = db.execute(
        "SELECT version,content FROM autopilot_documents WHERE run_id=? AND name=? ORDER BY version DESC LIMIT 1",
        (run_id, name),
    ).fetchone()
    return row


def _date(timestamp):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d")


def _members(db, run_id):
    """Member reports, newest first, each cut to its share of the report budget."""
    rows = db.execute(
        "SELECT e.id,e.title,e.brief,e.phase,m.purpose,e.created_at FROM autopilot_members m "
        "JOIN experiments e ON e.id=m.experiment_id WHERE m.run_id=? AND e.deleted_at IS NULL "
        "ORDER BY e.created_at DESC,e.id",
        (run_id,),
    ).fetchall()
    parts, budget = [], MAX_REPORTS_BYTES
    for row in rows:
        report = db.execute(
            "SELECT document FROM report_versions WHERE experiment_id=? AND state='ready' "
            "ORDER BY version DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        result = db.execute(
            "SELECT result FROM agent_actions WHERE experiment_id=? AND phase='research' AND state='completed' "
            "ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        summary = json.loads(result["result"] or "{}").get("summary", "") if result else ""
        head = (
            f"### {row['title'] or 'Untitled experiment'} ({row['id']})\n"
            f"Purpose: {row['purpose']} · state: {row['phase']} · created {_date(row['created_at'])}\n"
            f"Brief: {_fit(' '.join(row['brief'].split()), 600)}\n"
        )
        body = ""
        if summary:
            body += f"Latest turn summary: {_fit(summary, 1500)}\n"
        if report:
            body += "\n" + _fit(report_text(report["document"]), MAX_REPORT_BYTES) + "\n"
        else:
            body += "No report yet.\n"
        text = head + ("\n" + body if budget > len(head.encode()) + 400 else "Report omitted for space.\n")
        budget -= len(text.encode())
        parts.append(text)
    return "\n".join(parts) or "No member experiments yet."


def prompt(db, run_id, now=None):
    """The exact Strategist prompt for this run's saved state."""
    now = clock.now() if now is None else now
    run, policy = _run(db, run_id)
    schedule = autopilot_policy.calendar(policy, now, run["borrowed_percent"])
    boundaries = schedule["boundaries"]
    calendar_rows = "\n".join(
        f"| {phase} | {_date(boundaries[phase])} |" for phase in autopilot_policy.PHASES
    )
    messages = [
        row["text"]
        for row in db.execute(
            "SELECT json_extract(payload,'$.text') AS text FROM autopilot_requests WHERE run_id=? "
            "AND json_extract(payload,'$.kind') IN ('message','answer') ORDER BY created_at DESC,rowid DESC LIMIT 5",
            (run_id,),
        ).fetchall()
        if row["text"]
    ]
    sections = [
        ROLE,
        "PROJECT\n",
        f"Subject: {policy.subject}\n",
        f"Owner's scope (verbatim): {policy.scope}\n",
    ]
    if policy.instructions.strip():
        sections.append(f"Owner's instructions (verbatim): {policy.instructions}\n")
    if policy.exclusions.strip():
        sections.append(f"Exclusions (verbatim): {policy.exclusions}\n")
    sections += [
        f"Publication goal: {policy.publication_goal}, venue {policy.venue}, "
        f"submission {_date(policy.submission_at)}, written in {policy.paper_format}.\n",
        f"\nCALENDAR (today is {_date(now)}, week {schedule['week']:.1f}, "
        f"{schedule['weeks_remaining']:.1f} weeks to handoff; current phase: {schedule['phase']})\n",
        "| Phase | Ends |\n|---|---|\n" + calendar_rows + "\n",
        "Main argument finds a claim that holds; ablations strengthen it against reviewers; writing drafts "
        "the paper. A pivot is allowed when the evidence calls for it: say what it costs in calendar time.\n",
        f"\nCOMPUTE\nAuthorised GPU-hours per week: {policy.weekly_gpu_hours:g}. At most "
        f"{policy.max_open_experiments} member experiments run at once.\n",
        "\nPROJECT STATUS\n" + autopilot_policy.project_status(db, run_id, now) + "\n",
    ]
    if messages:
        sections.append(
            "\nRECENT OWNER MESSAGES (newest first)\n" + "\n".join(f"- {m}" for m in messages) + "\n"
        )
    for name, title in (
        (autopilot_policy.LEDGER, "RESEARCH LEDGER (kept by the Coordinator)"),
        ("claims", "CURRENT CLAIMS"),
        ("weekly_report", "LATEST WEEKLY REPORT"),
        ("literature", "LITERATURE NOTES"),
    ):
        row = _document(db, run_id, name)
        if row:
            sections.append(f"\n{title}\n{_fit(row['content'], MAX_DOCUMENT_BYTES)}\n")
    previous = _document(db, run_id, DOCUMENT)
    if previous:
        sections.append(
            f"\nYOUR PREVIOUS NOTE (version {previous['version']}): judge whether its plan worked before "
            f"proposing the next one.\n{_fit(previous['content'], MAX_DOCUMENT_BYTES)}\n"
        )
    sections += ["\nEXPERIMENT REPORTS (newest first)\n" + _members(db, run_id) + "\n", "\n" + TASK]
    return "".join(sections)


def latest(db, lead):
    return db.execute(
        "SELECT * FROM agent_actions WHERE experiment_id=? AND phase=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (lead, PHASE),
    ).fetchone()


def due(db, run_id, now=None):
    """Why this run needs a Strategist session now, or ``None``."""
    now = clock.now() if now is None else now
    run, policy = _run(db, run_id)
    lead = autopilot_policy.lead_id(run_id)
    experiment = db.execute("SELECT phase,deleted_at FROM experiments WHERE id=?", (lead,)).fetchone()
    if (
        run["status"] != "active"
        or experiment is None
        or experiment["deleted_at"] is not None
        or experiment["phase"] in ("complete", "failed", "cancelled")
        or autopilot_policy.calendar(policy, now, run["borrowed_percent"])["phase"] not in STRATEGY_PHASES
    ):
        return None
    if db.execute(
        f"SELECT 1 FROM agent_actions WHERE experiment_id=? AND phase=? AND state IN ({','.join('?' * len(UNSETTLED))})",
        (lead, PHASE, *UNSETTLED),
    ).fetchone():
        return None
    last = latest(db, lead)
    if last is None:
        return "first session"
    since = last["created_at"]
    if now - since < MIN_INTERVAL:
        return None
    news = (
        (
            "a member experiment finished",
            "SELECT 1 FROM events v JOIN autopilot_members m ON m.experiment_id=v.experiment_id "
            "WHERE m.run_id=? AND v.kind='state_changed' AND v.created_at>? "
            "AND json_extract(v.payload,'$.phase') IN ('complete','failed','cancelled')",
        ),
        (
            "a calendar boundary passed",
            "SELECT 1 FROM autopilot_transitions WHERE run_id=? AND observed_at>?",
        ),
        (
            "the owner sent a message",
            "SELECT 1 FROM autopilot_requests WHERE run_id=? AND created_at>? "
            "AND json_extract(payload,'$.kind') IN ('message','answer')",
        ),
        (
            "the lead tried to finish early",
            "SELECT 1 FROM events WHERE experiment_id=? AND kind='autopilot_lead_done_refused' AND created_at>?",
        ),
    )
    for reason, query in news:
        subject = lead if "autopilot_lead_done_refused" in query else run_id
        if db.execute(query + " LIMIT 1", (subject, since)).fetchone():
            return reason
    return "weekly review" if now - since >= WEEK else None


def queue(store, db, run_id, reason, now=None):
    """Save one pending Strategist session with its exact prompt, model and effort."""
    now = clock.now() if now is None else now
    _, policy = _run(db, run_id)
    lead = autopilot_policy.lead_id(run_id)
    action_id = str(uuid4())
    saved = {
        "run_id": run_id,
        "reason": reason,
        "model": policy.strategist_model,
        "effort": policy.strategist_reasoning_effort or DEFAULT_EFFORT,
        "prompt": prompt(db, run_id, now),
    }
    db.execute(
        "INSERT INTO agent_actions(id,experiment_id,phase,evidence_revision,state,input,created_at,updated_at) "
        "VALUES(?,?,?,0,'pending',?,?,?)",
        (action_id, lead, PHASE, encode(saved), now, now),
    )
    action_obligations.sync_action(db, action_id)
    store.emit(db, lead, "agent_action_queued", {"phase": PHASE, "action_id": action_id, "reason": reason})
    return action_id


def publish(store, action, result):
    """Complete one session: save the next strategy version and wake the lead, atomically."""
    note = StrategyNote.model_validate(result)
    run_id = json.loads(action["input"])["run_id"]
    structured = note.model_dump(exclude={"note"})
    content = note.note.rstrip() + "\n\n```json\n" + json.dumps(structured, indent=1) + "\n```\n"
    with store.tx() as db:
        before = dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action["id"],)).fetchone())
        action_obligations.transition(
            db, action["id"], {"state": "completed", "result": encode(result), "error": None}, before=before
        )
        run, _ = _run(db, run_id)
        version = (
            db.execute(
                "SELECT MAX(version) FROM autopilot_documents WHERE run_id=? AND name=?", (run_id, DOCUMENT)
            ).fetchone()[0]
            or 0
        ) + 1
        db.execute(
            "INSERT INTO autopilot_documents VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                DOCUMENT,
                version,
                action["id"],
                "strategist",
                action["id"],
                run["policy_revision"],
                content,
                "[]",
                clock.now(),
            ),
        )
        store.emit(
            db,
            before["experiment_id"],
            "agent_action_changed",
            {"action_id": action["id"], "state": "completed"},
        )
        from .autopilot import Autopilot
        from .research import wakeups

        Autopilot(store).emit(
            db, run_id, "strategy_published", {"version": version, "decision": note.decision}
        )
        wakeups.project_update(store, db, run_id, f"strategy:{version}")
    return version
