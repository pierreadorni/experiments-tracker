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
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from . import autopilot_policy, clock, paper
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
# Once exploration is closed a session reviews the draft: soon when the lead submits it,
# and otherwise after enough time for it to change.
REVIEW_INTERVAL = 2 * 3600
WRITING_INTERVAL = 6 * 3600
STRATEGY_PHASES = ("main_argument", "ablations", "writing")
UNSETTLED = ("pending", "dispatching", "running")
DEFAULT_EFFORT = "high"
MAX_REPORT_BYTES = 6000
MAX_REPORTS_BYTES = 50000
MAX_DOCUMENT_BYTES = 12000
MAX_PAPER_BYTES = 40000
HISTORY = 12
_TRUNCATED = " [truncated]"


class Direction(StrictModel):
    id: str = Field(min_length=1, max_length=20)
    title: str = Field(min_length=1, max_length=200)
    kind: Literal["task_change", "claim_change", "same_line", "long_shot"]
    probe_gpu_hours: float = Field(ge=0, le=10000)
    probe_days: float = Field(ge=0, le=100)
    rank: int = Field(ge=1, le=20)


Blocker = Annotated[str, Field(min_length=1, max_length=500)]


class StrategyNote(StrictModel):
    schema_version: Literal[1] = 1
    note: str = Field(min_length=1, max_length=40000)
    # Shown to the owner as the run's current state, so both are plain sentences.
    claim: str = Field(min_length=1, max_length=600)
    biggest_weakness: str = Field(min_length=1, max_length=600)
    decision: Literal["continue", "branch", "pivot", "converge"]
    directions: list[Direction] = Field(default_factory=list, max_length=12)
    first_brief: str = Field(default="", max_length=4000)
    paper_plan: str = Field(default="", max_length=6000)
    paper_verdict: Literal["not_reviewed", "major_revision", "ready"] = "not_reviewed"
    paper_blockers: list[Blocker] = Field(default_factory=list, max_length=6)
    owner_questions: list[str] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def complete(self):
        if self.decision == "converge":
            if not self.paper_plan.strip():
                raise ValueError("converge needs a paper plan")
        elif not self.directions or not self.first_brief.strip():
            raise ValueError("a run that keeps exploring needs directions and a first brief")
        if (self.paper_verdict == "major_revision") != bool(self.paper_blockers):
            raise ValueError("a major revision names its blocking points, and no other verdict has any")
        return self


def closing(policy, now, borrowed=0):
    """What the calendar lets a note decide: explore only, either, or write only."""
    if autopilot_policy.calendar(policy, now, borrowed)["phase"] == "writing":
        return "write"
    return "either" if now >= autopilot_policy.converge_from(policy, borrowed) else "explore"


ROLE = """STRATEGIST SESSION

You are the Strategist of an autonomous research project run by Experiment Tracker's Autopilot.

Autopilot has three kinds of agents. Experimenters design, implement and run one bounded experiment each on a Slurm cluster, then write a report; they are competent and careful. The Coordinator (the run's lead) turns decisions into experiments: it writes their briefs, approves their compute, answers their questions and keeps budgets and the calendar. You, the Strategist, decide where the project goes. You never run anything: you read what the project has learned and decide what is worth learning next.

Do the thinking a good senior researcher does between experiments: notice which results are surprising and refuse to let them pass unexplained; ask what the method is actually good at, which may differ from what the project first assumed; recognise when the current line is exhausted and when a sideways move (a different task, claim or framing) would be worth more than one more control on the same question; choose the next experiments for how much they would change the project's direction, per GPU-hour.

Negative and null results are evidence, not failure. A project that started as "does X help task Y?" and ends as "X helps task Z, for this reason" is a success. Being careful is the Experimenters' job: yours is to be curious, bold and concrete. Obvious next steps are allowed, but they must compete against non-obvious ones and win on merit. Check each proposal against what has already been run, so you never propose a test the reports already answer.

The run is autonomous: your decision is acted on without the owner's review. Ask the owner only for what only the owner can provide, such as access to data, models or compute; never ask the owner to choose a direction.

Work from this document and the attached page images alone. Do not run commands, open files or browse. Use your own knowledge of the literature; cite a paper only when you are confident it exists, and mark any recollection you are unsure of as uncertain.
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
{directions} For each: hypothesis (one sentence), why it could matter, the cheapest decisive probe on resources already available (with GPU-hours and calendar time), the result that would make it the paper's main line, and its main risk.

{paper}
{decide}

Then fill the structured fields: `claim`, the claim the paper would make today, and `biggest_weakness`, the strongest reason a reviewer would reject it, each one or two plain sentences for an owner who has not followed the run (no experiment ids, no undefined terms); `decision`; `directions` (each with id, title, kind, probe_gpu_hours, probe_days and rank, matching section 4); `first_brief`, the brief for the first experiment as the Coordinator would hand it to an Experimenter (the question, the data and model, the comparison, the metric and what to report, in under 200 words); `paper_plan`, only when converging; `paper_verdict` and `paper_blockers` as section 5 asks; and `owner_questions`, empty unless the run is blocked on something only the owner can provide.

Keep the note under 2,500 words. Depth beats length.
"""


DIRECTIONS_EXPLORE = (
    "At least 5 directions, including at least one that changes the task, one that changes the claim, "
    "one that stays close to the current line and one long shot."
)
DIRECTIONS_CLOSE = (
    "Up to 5 directions, ranked by how much each would strengthen, bound or overturn the one claim the "
    "paper will make. A new task or claim must beat the current one clearly enough to replace it in the "
    "time left; otherwise leave it as future work."
)
DIRECTIONS_WRITE = (
    "Only checks, results or renderings the paper cannot be submitted without; none is a good answer when "
    "the draft is complete."
)

PAPER = """### 5. The paper as a reviewer sees it
The pages of the newest compiled draft are attached as images, in order; the LaTeX source is below. Look at every page. Judge it as a demanding reviewer for this venue, and as the senior co-author whose name is on it. In a few sentences each:
1. State its single claim in one sentence, and say whether the title, abstract and results all argue it. If it reads as a list of experiments, say so.
2. Is the headline effect large enough to matter, measured on a baseline that works? Name any metric that would improve for a trivial reason, such as a method that merely predicts less or changes less, and say how to rule that out.
3. Does it meet the venue's limits and conventions, and does it use the space the venue gives? Pages left empty usually mean a missing method description, comparison or illustration. If the limits are unknown, say that finding them comes first.
4. Go through the figures and tables by number: can each be read at print size and understood from its caption, is it well drawn, and does it use colour consistently and safely for colour-blind readers? Then name what is missing. A paper about images normally shows some: the input, the effect and a failure. A comparison normally has a table with its baselines and uncertainty, and an unusual protocol a diagram. Ask only for what helps the argument.
5. Could a reader from outside the project follow it and reproduce it? Name undefined terms, unexplained numbers and internal vocabulary.
6. Which of its results should be cut?

Then give `paper_verdict`. `ready` means that you would submit this exact version today: only small wording or layout corrections remain. `major_revision` means that something a reviewer would hold against it can still be fixed in the time left; `paper_blockers` then lists up to 6 such points, the most important first, each saying in one or two sentences what is wrong and what would resolve it, including any member experiment needed to compute or render it. Use `not_reviewed` only when there is no draft. A weakness that cannot be fixed before the deadline belongs in the paper's limitations, not among the blockers. When you gave blockers before, check each one first, and do not add minor points to keep the review open.
"""

DECIDE_EXPLORE = """### 6. Decision
Continue the current line, branch (keep the main line and run one or two scouting probes) or pivot. Exploration stays open until {opens}: `converge` is refused before then. A null result, a failed gate or a hard problem is a reason to change direction, never to stop. Rank what to run in the next 7 days within the open-experiment limit, and justify the ranking."""

DECIDE_EITHER = """### 6. Decision
Continue, branch, pivot, or converge. Converge closes exploration and turns the run to writing. The test is the calendar, not disappointment: compare the time left with the time needed to run and interpret one more experiment and then turn the draft into a submission. Keep exploring while the best remaining experiment could change the paper's claim or remove its worst weakness and still leave time to write; converge when it could not. Say how many days the draft in its present state needs. When you converge, `paper_plan` gives the Coordinator the claim, the sections with the results each one uses, the figures and tables to make, and what to cut, for the full length the venue allows."""

DECIDE_WRITE = """### 6. Decision
The run is in its writing phase, so the decision is `converge`. Judge the current draft against your last paper plan and give an updated `paper_plan`: the claim, the sections with the results each one uses, the figures and tables to make, and what to cut, for the full length the venue allows. Say what still blocks submission."""


def task(policy, now, borrowed=0):
    """The assignment for this point of the calendar."""
    stage = closing(policy, now, borrowed)
    ablating = autopilot_policy.calendar(policy, now, borrowed)["phase"] == "ablations"
    decide = {
        "explore": DECIDE_EXPLORE.format(opens=_date(autopilot_policy.converge_from(policy, borrowed))),
        "either": DECIDE_EITHER,
        "write": DECIDE_WRITE,
    }[stage]
    directions = (
        DIRECTIONS_WRITE if stage == "write" else DIRECTIONS_CLOSE if ablating else DIRECTIONS_EXPLORE
    )
    return TASK.format(directions=directions, paper=PAPER, decide=decide)


def _history(db, run_id):
    """Earlier decisions with their first direction, so a repeating pattern is visible."""
    rows = db.execute(
        "SELECT d.version,d.created_at,a.result FROM autopilot_documents d JOIN agent_actions a "
        "ON a.id=d.action_id WHERE d.run_id=? AND d.name=? ORDER BY d.version DESC",
        (run_id, DOCUMENT),
    ).fetchall()
    if not rows:
        return ""
    counts, lines = {}, []
    for row in rows:
        result = json.loads(row["result"] or "{}")
        decision = result.get("decision", "unknown")
        counts[decision] = counts.get(decision, 0) + 1
        if len(lines) < HISTORY:
            first = min(result.get("directions") or [{}], key=lambda d: d.get("rank", 99))
            lines.append(
                f"- v{row['version']} {_date(row['created_at'])}: {decision}"
                + (f"; first: {first['title']}" if first.get("title") else "")
            )
    total = ", ".join(f"{count} {decision}" for decision, count in counts.items())
    return (
        f"\nYOUR DECISIONS SO FAR ({total}; newest first)\n"
        + "\n".join(lines)
        + "\nIf these keep moving sideways without the claim getting stronger, say so and change that.\n"
    )


def _paper(db, run_id):
    row = _document(db, run_id, "paper.tex")
    if not row:
        return "\nPAPER DRAFT\nNo draft yet.\n"
    counted = paper.latest(db, run_id)
    lacks = "; ".join(paper.gaps(counted))
    pages = len(paper.current_pages(db, run_id))
    before = paper.review(db, run_id)
    earlier = ""
    if before and before["blockers"]:
        earlier = f"Your blocking points for version {before['version']}:\n" + "".join(
            f"- {text}\n" for text in before["blockers"]
        )
    return (
        f"\nPAPER DRAFT (version {row['version']}; counted by the tracker: {paper.describe(counted)})\n"
        + (f"Still lacks or shows: {lacks}\n" if lacks else "")
        + (
            f"Its {pages} pages are attached as images.\n"
            if pages
            else "No page images: judge the source, and count a paper that was never seen as not ready.\n"
        )
        + earlier
        + f"{_fit(row['content'], MAX_PAPER_BYTES)}\n"
    )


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
        omitted = budget <= 1000
        head = (
            f"### {row['title'] or 'Untitled experiment'} ({row['id']})\n"
            f"Purpose: {row['purpose']} · state: {row['phase']} · created {_date(row['created_at'])}\n"
            f"Brief: {_fit(' '.join(row['brief'].split()), 200 if omitted else 600)}\n"
        )
        if omitted:
            # Older members keep one line of outcome, so no session forgets what was run.
            parts.append(head + f"Outcome: {_fit(summary, 400) or 'none saved'}\n")
            continue
        body = ""
        if summary:
            body += f"Latest turn summary: {_fit(summary, 1500)}\n"
        if report:
            body += "\n" + _fit(report_text(report["document"]), MAX_REPORT_BYTES) + "\n"
        else:
            body += "No report yet.\n"
        text = head + "\n" + body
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
        ("guidelines", "VENUE RULES"),
    ):
        row = _document(db, run_id, name)
        if name == "guidelines" and not row:
            links = " ".join(policy.guideline_links) or "none given"
            sections.append(f"\n{title}\nNot recorded yet, so the page limit is unknown. Links: {links}\n")
        if row:
            sections.append(f"\n{title}\n{_fit(row['content'], MAX_DOCUMENT_BYTES)}\n")
    previous = _document(db, run_id, DOCUMENT)
    if previous:
        sections.append(
            f"\nYOUR PREVIOUS NOTE (version {previous['version']}): judge whether its plan worked before "
            f"proposing the next one.\n{_fit(previous['content'], MAX_DOCUMENT_BYTES)}\n"
        )
    sections += [
        _history(db, run_id),
        _paper(db, run_id),
        "\nEXPERIMENT REPORTS (newest first)\n" + _members(db, run_id) + "\n",
        "\n" + task(policy, now, run["borrowed_percent"]),
    ]
    return "".join(sections)


def latest(db, lead):
    return db.execute(
        "SELECT * FROM agent_actions WHERE experiment_id=? AND phase=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
        (lead, PHASE),
    ).fetchone()


def _writing(db, run_id, run, policy, now):
    borrowed = run["borrowed_percent"]
    return closing(policy, now, borrowed) == "write" or autopilot_policy.converged(
        db, run_id, policy, now, borrowed
    )


def _reviewed(db, run_id):
    """Whether the newest paper version has a verdict; a run without a draft has nothing to review."""
    if _document(db, run_id, "paper.tex") is None:
        return True
    verdict = paper.review(db, run_id)
    return verdict is not None and verdict["current"]


def awaiting_review(db, run_id, now=None):
    """Whether the lead's ``done`` submits a paper version that no session has judged yet."""
    now = clock.now() if now is None else now
    run, policy = _run(db, run_id)
    return run["status"] == "active" and _writing(db, run_id, run, policy, now) and not _reviewed(db, run_id)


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
    writing = _writing(db, run_id, run, policy, now)
    if (
        writing
        and now - since >= REVIEW_INTERVAL
        and not _reviewed(db, run_id)
        and db.execute(
            "SELECT 1 FROM events WHERE experiment_id=? AND kind='autopilot_lead_done_refused' "
            "AND created_at>? LIMIT 1",
            (lead, since),
        ).fetchone()
    ):
        return "the lead submitted the paper for review"
    if now - since < (WRITING_INTERVAL if writing else MIN_INTERVAL):
        return None
    if last["state"] == "failed":
        return "the last session failed"  # the news it was queued for is still unanswered
    if (
        writing
        and db.execute(
            "SELECT 1 FROM autopilot_documents WHERE run_id=? AND name='paper.tex' AND created_at>? LIMIT 1",
            (run_id, since),
        ).fetchone()
    ):
        return "the paper draft changed"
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


def _assignment(db, run_id, now):
    """The prompt with the exact paper version and page images it asks to judge."""
    draft = _document(db, run_id, "paper.tex")
    return {
        "prompt": prompt(db, run_id, now),
        "paper_version": draft["version"] if draft else None,
        "images": [str(path) for path in paper.current_pages(db, run_id)],
    }


def queue(store, db, run_id, reason, now=None):
    """Save one pending Strategist session with its exact prompt, model and effort."""
    now = clock.now() if now is None else now
    _, policy = _run(db, run_id)
    lead = autopilot_policy.lead_id(run_id)
    action_id = str(uuid4())
    saved = {
        "run_id": run_id,
        "reason": reason,
        "asked_at": now,
        "model": policy.strategist_model,
        "effort": policy.strategist_reasoning_effort or DEFAULT_EFFORT,
        **_assignment(db, run_id, now),
    }
    db.execute(
        "INSERT INTO agent_actions(id,experiment_id,phase,evidence_revision,state,input,created_at,updated_at) "
        "VALUES(?,?,?,0,'pending',?,?,?)",
        (action_id, lead, PHASE, encode(saved), now, now),
    )
    action_obligations.sync_action(db, action_id)
    store.emit(db, lead, "agent_action_queued", {"phase": PHASE, "action_id": action_id, "reason": reason})
    return action_id


def refresh(db, action, now=None):
    """Rebuild an unsent session's prompt, so a held one never answers for an older state."""
    now = clock.now() if now is None else now
    saved = json.loads(action["input"])
    saved.update(asked_at=now, **_assignment(db, saved["run_id"], now))
    db.execute(
        "UPDATE agent_actions SET input=? WHERE id=? AND state='pending'", (encode(saved), action["id"])
    )
    return dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action["id"],)).fetchone())


def publish(store, action, result):
    """Complete one session: save the next strategy version and wake the lead, atomically."""
    note = StrategyNote.model_validate(result)
    asked = json.loads(action["input"])
    run_id = asked["run_id"]
    structured = note.model_dump(exclude={"note"})
    content = note.note.rstrip() + "\n\n```json\n" + json.dumps(structured, indent=1) + "\n```\n"
    with store.tx() as db:
        before = dict(db.execute("SELECT * FROM agent_actions WHERE id=?", (action["id"],)).fetchone())
        action_obligations.transition(
            db, action["id"], {"state": "completed", "result": encode(result), "error": None}, before=before
        )
        run, policy = _run(db, run_id)
        # The calendar that wrote the assignment also judges the answer.
        stage = closing(policy, asked.get("asked_at", before["created_at"]), run["borrowed_percent"])
        if note.decision == "converge" and stage == "explore":
            raise ValueError("converge is not available this early in the calendar")
        if note.decision != "converge" and stage == "write":
            raise ValueError("the writing phase accepts only converge")
        db.execute(
            "UPDATE autopilot_runs SET central_argument=?,uncertainty=? WHERE id=?",
            (note.claim, note.biggest_weakness, run_id),
        )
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
