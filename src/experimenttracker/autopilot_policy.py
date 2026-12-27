"""Autopilot policy as data: each check is applied at one admission point (C8).

The calendar, member authority, subscription reserves and the create checks live
here; ``Autopilot`` binds them as methods so its callers keep one copy. The lead
is a contract 4 experiment marked ``contract.autopilot_lead.run_id`` whose id is
derived from the run id; it is never an ``autopilot_members`` row, so it does not
count toward ``max_open_experiments``.
"""

import json
from uuid import NAMESPACE_URL, uuid5

from . import clock, paper
from .autopilot_budget import WEEK
from .quota import Decision
from .store import Conflict

PHASES = ("foundation", "main_argument", "ablations", "writing")
WRITING_PURPOSES = ("correctness", "essential_result", "analysis")
# The Strategist may close exploration only after this share of the ablations phase:
# a setback is a reason to change direction, and only the deadline is a reason to stop.
CONVERGE_AFTER = 0.5
# Run states in which the lead may take its next turn and members may work.
ADMITTING = ("active", "handoff_ready", "handoff_incomplete")
LEAD_ORIGIN = "autopilot"


def calendar(policy, now, borrowed=0):
    total = policy.handoff_at - policy.start_at
    boundaries = []
    percent = 0
    for i, share in enumerate(policy.phase_percent):
        percent += share
        boundaries.append(policy.start_at + total * (percent + (borrowed if i == 1 else 0)) / 100)
    index = next((i for i, at in enumerate(boundaries) if now < at), 3)
    return {
        "phase": PHASES[index],
        "boundaries": dict(zip(PHASES, boundaries, strict=True)),
        "week": max(0, (now - policy.start_at) / WEEK),
        "weeks_remaining": (policy.handoff_at - now) / WEEK,
        "handoff_due": now >= policy.handoff_at,
        "starts_in_seconds": max(0, policy.start_at - now),
    }


def converge_from(policy, borrowed=0):
    """The earliest time a Strategist note may close exploration."""
    boundaries = calendar(policy, policy.start_at, borrowed)["boundaries"]
    start, end = boundaries["main_argument"], boundaries["ablations"]
    return start + (end - start) * CONVERGE_AFTER


def converged(db, run_id, policy, now, borrowed=0):
    """Whether the latest strategy note closed exploration while the calendar allows it."""
    if now < converge_from(policy, borrowed):
        return False  # also reopens a run whose owner moved the deadline back
    row = db.execute(
        "SELECT json_extract(a.result,'$.decision') AS decision FROM autopilot_documents d "
        "JOIN agent_actions a ON a.id=d.action_id WHERE d.run_id=? AND d.name='strategy' "
        "ORDER BY d.version DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    return row is not None and row["decision"] == "converge"


def lead_id(run_id):
    """The one lead experiment id of a run; a replayed activation derives the same id."""
    return str(uuid5(NAMESPACE_URL, "autopilot-lead:" + run_id))


def lead_request_id(run_id):
    """The create command identity of a run's lead."""
    return str(uuid5(NAMESPACE_URL, "autopilot-lead-create:" + run_id))


def lead_run_id(contract):
    """The run a saved contract leads, or None for every other experiment."""
    marker = (contract or {}).get("autopilot_lead")
    return marker.get("run_id") if isinstance(marker, dict) else None


def lead_may_finish(db, run_id, now=None):
    """A lead may end its run once its paper passed review in the writing phase, at the handoff,
    or when the run stopped. The lead's own judgment that the paper is ready is not enough."""
    from .autopilot_models import AutopilotPolicy

    run = db.execute(
        "SELECT r.status,r.borrowed_percent,p.policy FROM autopilot_runs r JOIN autopilot_policies p "
        "ON p.run_id=r.id AND p.revision=r.policy_revision WHERE r.id=?",
        (run_id,),
    ).fetchone()
    if run is None or run["status"] not in ("active", "paused"):
        return True
    schedule = calendar(
        AutopilotPolicy.model_validate_json(run["policy"]),
        clock.now() if now is None else now,
        run["borrowed_percent"],
    )
    return schedule["handoff_due"] or schedule["phase"] == "writing" and paper.accepted(db, run_id)


def lead_brief(policy):
    parts = [("Subject", policy.subject), ("Scope", policy.scope)]
    parts += [("Exclusions", policy.exclusions), ("Instructions", policy.instructions)]
    body = "\n".join(f"{name}: {text}" for name, text in parts if text.strip())
    return "Autopilot lead for this project's research run.\n" + body


def lead_hold(db, contract):
    """``autopilot_<status>`` while the lead's run does not admit its next turn, else None."""
    run_id = lead_run_id(contract)
    if run_id is None:
        return None
    row = db.execute("SELECT status FROM autopilot_runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        return "autopilot_missing"
    return None if row["status"] in ADMITTING else "autopilot_" + row["status"]


# What the lead's work is for in each calendar phase, shown whole in every lead turn.
PHASE_GUIDANCE = {
    "foundation": (
        "Foundation phase: find usable data, models and literature quickly and state a first "
        "falsifiable question. Do not wait for a perfect protocol; the first result teaches more. "
        "Read the venue's author rules and save them as document 'guidelines': page limit and what "
        "it counts, template, deadline, anonymity and AI-disclosure rules, each with its source. "
        "When a line of work ends, explain what it showed and start the next most informative question."
    ),
    "main_argument": (
        "Main-argument phase: explore until a claim holds. After every result, explain it with "
        "competing explanations, record what stays unexplained, and choose the next experiment "
        "by how much it could change the project's direction per GPU-hour. Keep the open "
        "experiment slots busy. A negative or null result is evidence, not a stopping point: "
        "when a line stalls, consider changing the task, the claim or the framing, since a "
        "method that does not help one task may matter for another. When a line of work ends, "
        "explain what it showed and what it leaves unexplained, then start the next most "
        "informative question."
    ),
    "ablations": (
        "Ablations phase: strengthen the main claim. List what a reviewer would attack "
        "(controls, baselines, seeds, untouched data, alternative explanations) and test the "
        "most damaging point first. Change the claim only when an ablation breaks it. The paper "
        "argues one claim: add a result only when it supports, bounds or threatens that claim, and "
        "cut what it replaces. The ledger, not the paper, records everything that was run. "
        "When an ablation ends, say what it changes in the claim, then test the next most damaging "
        "point. Draft the paper now, in the venue's template and with its figures: a published draft "
        "shows what is missing while there is still time to run it."
    ),
    "writing": (
        "Writing phase: the work left is the paper, not new questions. Rewrite it around the latest "
        "strategy note's claim and paper plan, "
        "inside the venue limits in document 'guidelines'. Rewrite, do not append: leave out every "
        "result the argument does not need. It needs an introduction that motivates the claim, "
        "related work, a method a reader could reproduce, figures and tables made from saved results, "
        "and limitations. Use the space the venue gives. When the work acts on images, show example "
        "images with the effect and a failure. Delegate what needs data or computing, such as rendering "
        "example images, to a member experiment with purpose analysis or essential_result; do not leave "
        "it out because you cannot run it yourself. End a turn with done to submit the newest version "
        "for review: a Strategist judges the rendered pages, and its blocking points come back to you. "
        "The run ends when a review finds none left, or at the handoff."
    ),
}
PAPER_GUIDANCE = (
    "Keep the paper as one folder in your worktree, such as paper/: the .tex, the .bib, the figures and "
    "the venue template's .cls and .bst, which this host may not have. Take the template from the venue's "
    "official download, and any class file it leaves out from CTAN. project_status with report_of lists a "
    "member's figure files. Publish the folder with publish_paper after each substantial change: the "
    "tracker compiles and counts it, and that version is the only official paper. Then look at the "
    "returned page images as a reader would, and correct figures that are misaligned, unreadable or "
    "overlapping.\n"
)
LEDGER = "ledger"
# The Strategist reads this much of the ledger, so a longer one is read by nobody whole.
MAX_LEDGER = 12000
LEDGER_GUIDANCE = (
    "Keep the research ledger current with update_document name 'ledger' after every result, as a "
    f"rewrite of at most {MAX_LEDGER} characters with the essentials in the first 6000: "
    "the current claim, hypotheses and their status, results not yet explained with competing "
    "explanations, and candidate directions with their cost and what each could change. It "
    "opens every turn, so another agent must be able to continue from it alone. A Strategist "
    "reads it with the reports after each batch of results and publishes a strategy note; follow "
    "the latest note's decision and first brief, or record in the ledger why not.\n"
)


def lead_context(db, run_id, now=None):
    """The lead's phase guidance and its latest research ledger text, or ``None``."""
    from .autopilot_models import AutopilotPolicy

    run = db.execute(
        "SELECT r.borrowed_percent,p.policy FROM autopilot_runs r JOIN autopilot_policies p "
        "ON p.run_id=r.id AND p.revision=r.policy_revision WHERE r.id=?",
        (run_id,),
    ).fetchone()
    policy = AutopilotPolicy.model_validate_json(run["policy"])
    now = clock.now() if now is None else now
    schedule = calendar(policy, now, run["borrowed_percent"])
    ledger = db.execute(
        "SELECT content FROM autopilot_documents WHERE run_id=? AND name=? ORDER BY version DESC LIMIT 1",
        (run_id, LEDGER),
    ).fetchone()
    phase = schedule["phase"]
    if converged(db, run_id, policy, now, run["borrowed_percent"]):
        phase = "writing"
    guidance = PHASE_GUIDANCE[phase] + "\n"
    if not db.execute(
        "SELECT 1 FROM autopilot_documents WHERE run_id=? AND name='guidelines' LIMIT 1", (run_id,)
    ).fetchone():
        links = " ".join(policy.guideline_links)[:600] or f"the author pages of {policy.venue[:200]}"
        guidance += (
            "Document 'guidelines' is missing. Read the venue rules now and save its page limit, "
            f"template, deadline and disclosure rules: {links}\n"
        )
    if phase in ("ablations", "writing"):
        guidance += PAPER_GUIDANCE
        verdict = paper.review(db, run_id)
        if verdict and verdict["blockers"]:
            guidance += (
                f"The review of paper version {verdict['version']} found these blocking points. Resolve "
                "each one, or say in the ledger why it is wrong:\n"
                + "".join(f"{n}. {text}\n" for n, text in enumerate(verdict["blockers"], 1))
            )
    guidance += LEDGER_GUIDANCE
    if ledger and len(ledger["content"]) > MAX_LEDGER:
        guidance += (
            f"The saved ledger has {len(ledger['content'])} characters, over the limit. Rewrite it this "
            "turn as the current state; its earlier versions stay readable with project_status.\n"
        )
    return guidance, ledger["content"] if ledger else None


def project_status(db, run_id, now=None):
    """A compact project status for the lead's turn input; the prompt bounds its size."""
    now = clock.now() if now is None else now
    from .autopilot_models import AutopilotPolicy

    run = db.execute("SELECT * FROM autopilot_runs WHERE id=?", (run_id,)).fetchone()
    policy = AutopilotPolicy.model_validate_json(
        db.execute(
            "SELECT policy FROM autopilot_policies WHERE run_id=? AND revision=?",
            (run_id, run["policy_revision"]),
        ).fetchone()["policy"]
    )
    schedule = calendar(policy, now, run["borrowed_percent"])
    members = db.execute(
        "SELECT m.experiment_id,m.purpose,m.deferred,e.phase FROM autopilot_members m "
        "JOIN experiments e ON e.id=m.experiment_id WHERE m.run_id=? "
        "ORDER BY e.phase IN ('complete','failed','cancelled'),m.created_at DESC LIMIT 20",
        (run_id,),
    ).fetchall()
    lines = [
        f"Run {run_id}: {run['status']}, policy revision {run['policy_revision']}, "
        f"control revision {run['control_revision']}",
        f"Calendar: {schedule['phase']} phase, week {schedule['week']:.1f}, "
        f"{schedule['weeks_remaining']:.1f} weeks to handoff",
        f"Open experiments: {_open_members(db, run_id)} of {policy.max_open_experiments} "
        "(the lead is not counted)",
    ]
    if converged(db, run_id, policy, now, run["borrowed_percent"]):
        lines.append("Exploration is closed by the strategy note: write the paper")
    lines.append(_strategy_line(db, run_id))
    if schedule["phase"] != "foundation":
        lines.append(paper.status_line(db, run_id))
    total = db.execute("SELECT COUNT(*) FROM autopilot_members WHERE run_id=?", (run_id,)).fetchone()[0]
    if total > len(members):
        lines.append(f"Members: {total}; the open and {len(members)} newest are listed")
    lines += [
        f"- {row['experiment_id']}: {row['phase']}, {row['purpose']}"
        + (", deferred" if row["deferred"] else "")
        for row in members
    ] or ["- no member experiments yet"]
    return "\n".join(lines)


def _strategy_line(db, run_id):
    note = db.execute(
        "SELECT version,created_at FROM autopilot_documents WHERE run_id=? AND name='strategy' "
        "ORDER BY version DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    pending = db.execute(
        "SELECT 1 FROM agent_actions WHERE experiment_id=? AND phase='strategist' "
        "AND state IN ('pending','dispatching','running')",
        (lead_id(run_id),),
    ).fetchone()
    text = f"Strategy note: version {note['version']}" if note else "Strategy note: none yet"
    return text + ("; a Strategist session is in progress" if pending else "")


def _open_members(db, run_id):
    return db.execute(
        "SELECT COUNT(*) FROM autopilot_members m JOIN experiments e ON e.id=m.experiment_id "
        "WHERE m.run_id=? AND NOT m.deferred AND e.deleted_at IS NULL "
        "AND e.phase NOT IN ('complete','failed','cancelled')",
        (run_id,),
    ).fetchone()[0]


# Owner message text in a lead's event line; project_status returns the full text.
MAX_MESSAGE_LINE = 600


def update_line(db, run_id, source_id):
    """One lead event line for a saved ``project_update`` source identity."""
    kind, _, rest = source_id.partition(":")
    if kind == "message":
        row = db.execute(
            "SELECT json_extract(payload,'$.text') AS text FROM autopilot_requests WHERE request_id=? AND run_id=?",
            (rest, run_id),
        ).fetchone()
        text = (row["text"] if row else None) or ""
        if len(text) > MAX_MESSAGE_LINE:
            text = text[:MAX_MESSAGE_LINE] + " [truncated; project_status has the full text]"
        return f"Owner message to the run: {text}"
    lines = {
        "approval": "Member {} requests approval {}; see project_status pending objectives",
        "question": "Member {} asks question {}; read it in project_status and answer with answer_experiment_question",
        "complete": "Member {} completed",
        "failed": "Member {} research turn {} failed",
        "policy": "Owner revised the Autopilot policy (revision {})",
        "guidance": "Owner changed the project guidance (revision {})",
        "phase": "Calendar boundary under policy revision {}: the {} phase ended",
        "report": "Weekly report due at {}",
        "review": "Scheduled review due at {}",
        "handoff": "Handoff deadline reached{}",
        "strategy": (
            "Strategist note version {} is ready: read it with project_status document='strategy', "
            "then follow its decision, its first brief or paper plan and its blocking points for the paper, "
            "or record in the ledger why not"
        ),
        "early_done": (
            "Your turn {} ended with done, but the run continues until its paper passes review in the "
            "writing phase (see the calendar and the paper review in project status). Treat the "
            "finished work as evidence and follow this phase's guidance above"
        ),
    }
    template = lines.get(kind)
    parts = rest.split(":") if rest else []
    if template is None or template.count("{}") != max(len(parts), 1):
        return f"Project update: {source_id}"
    return template.format(*(parts or [""]))


def member_authority(service, eid, phase="compute", stage=None, now=None):
    member = service.member(eid)
    if not member:
        return None
    run = service.run(run_id=member["run_id"])
    policy = service.policy(run)
    now = clock.now() if now is None else now
    if (
        run["project_id"] not in service.store.projects
        or not service.store.projects[run["project_id"]].public()["available"]
    ):
        return "autopilot_project_unavailable"
    if run["status"] in ("draft", "paused", "stopped", "completed"):
        return "autopilot_" + run["status"]
    if member["deferred"] or stage in json.loads(member["deferred_stages"]):
        return "autopilot_deferred"
    if now < policy.start_at:
        return "autopilot_not_started"
    if now >= policy.handoff_at and phase != "interpret":
        return "autopilot_handoff"
    if (
        calendar(policy, now, run["borrowed_percent"])["phase"] == "writing"
        and member["purpose"] not in WRITING_PURPOSES
        and phase != "interpret"
    ):
        return "autopilot_writing_scope"
    return None


def reserves(service, gate, eid=None, run=None):
    """The quota decision for a member or lead turn under its run's reserves."""
    member = service.member(eid) if eid else None
    lead = None
    if not run and member:
        run = service.run(run_id=member["run_id"])
    elif not run and eid:
        row = service.store.one(
            "SELECT json_extract(contract,'$.autopilot_lead.run_id') AS run_id FROM experiments WHERE id=?",
            (eid,),
        )
        lead = row["run_id"] if row else None
        run = service.run(run_id=lead) if lead else None
    if not run:
        return gate.decide()
    policy = service.policy(run)
    decision = gate.decide_policy(run["id"], policy.five_hour_reserve, policy.weekly_reserve)
    if lead and run["status"] not in ADMITTING:
        # A paused or stopped run holds the lead's next turn at dispatch too.
        return Decision(False, "autopilot_" + run["status"], decision.remaining, decision.observed_at)
    return decision


def require_slot(service, run):
    active = 0
    for row in service.store.rows(
        "SELECT m.*,e.phase FROM autopilot_members m JOIN experiments e ON e.id=m.experiment_id WHERE m.run_id=?",
        (run["id"],),
    ):
        if row["phase"] in ("complete", "cancelled", "failed"):
            continue
        busy = (
            service.store.one(
                "SELECT 1 FROM jobs WHERE experiment_id=? AND state IN ('submitting','submitted','agent')",
                (row["experiment_id"],),
            )
            or service.store.one(
                "SELECT 1 FROM agent_actions WHERE experiment_id=? AND state IN ('dispatching','running','uncertain')",
                (row["experiment_id"],),
            )
            or service.store.one(
                "SELECT 1 FROM execution_transfers WHERE experiment_id=? AND state NOT IN ('complete','cancelled','failed')",
                (row["experiment_id"],),
            )
        )
        if not row["deferred"] or busy:
            active += 1
    if active >= service.policy(run).max_open_experiments:
        raise Conflict("Autopilot open-experiment limit reached")


def create_checks(service, run, policy, now, estimated_finish_at, purpose):
    """Calendar window, finish before handoff, writing-phase purpose and the open slot."""
    if now < policy.start_at or now >= policy.handoff_at:
        raise Conflict("research dispatch is outside authorized calendar")
    if estimated_finish_at > policy.handoff_at or estimated_finish_at <= now:
        raise Conflict("new work must plausibly finish before handoff")
    if (
        calendar(policy, now, run["borrowed_percent"])["phase"] == "writing"
        or converged(service.store.db, run["id"], policy, now, run["borrowed_percent"])
    ) and purpose not in WRITING_PURPOSES:
        raise Conflict("writing phase rejects new exploratory directions")
    require_slot(service, run)
