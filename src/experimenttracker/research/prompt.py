"""C7 research turn: the bounded turn prompt and the enforced turn-end result.

The prompt is pure: it renders only the brief, owner constraints, the latest saved
checkpoint, recent events and open obligations. Cluster, resource, job and project
knowledge stay behind the turn tools, so nothing here reads state or dispatches work.
A section that does not fit is cut at a character boundary and marked, and dropped
events, decisions or obligations are named, so a bounded prompt never passes off a
partial view as the whole history.

Every turn carries the whole brief and the project instructions current when it was
queued, so an owner's mid-experiment edit reaches the next turn and a rotated thread
needs nothing it has not been sent. Text beyond their hard bounds is cut with a
pointer to ``read_brief``, which returns both in full.
"""

import json
from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from ..config import StrictModel

# Design C7 targets a typical turn under about 8 KB. The brief and the project
# instructions take up to their own caps first, so this hard bound holds every section
# at its cap at once, checkpoint included; every prompt stays strictly below it.
MAX_PROMPT_BYTES = 32000
MAX_CHECKPOINT_BYTES = 4000
# A brief is at most 4000 characters and project instructions at most 8000, so these
# carry any brief written mostly in Latin script and ASCII instructions whole.
MAX_BRIEF_BYTES = 8000
MAX_CONSTRAINTS_BYTES = 8000
MAX_EVENTS_BYTES = 1600
MAX_OBLIGATIONS_BYTES = 800

MAX_APPROVAL_CONTEXT_BYTES = 5500
# An Autopilot lead's project status shares the same turn budget.
MAX_PROJECT_STATUS_BYTES = 1600
# The lead's research ledger opens every lead turn; project_status reads the full text.
MAX_LEDGER_BYTES = 6000
_LEDGER_TRUNCATED = " [truncated] Read the full ledger with project_status document='ledger'."

# The Autopilot lead's role, rendered whole ahead of its bounded project status.
LEAD_ROLE = (
    "You lead this project's Autopilot run. Coordinate member experiments through the\n"
    "project tools; you never run compute, and members submit their own jobs.\n"
    "Project updates in RECENT EVENTS name what changed; project_status has the details.\n"
    "Answer pending member questions with answer_experiment_question. Use approve_experiment_objective "
    "for authorized objectives. Ask the owner only for decisions that require their authority or input.\n"
    "The run lasts until its writing phase and done is refused before then. When a line of work ends, "
    "explain what it showed and what it leaves unexplained, then start the next most informative question.\n"
)

DEFERRED_CHECKPOINT = "[saved notebook text is not copied into a follow-up turn]"

_TRUNCATED = " [truncated]"
# The brief and the instructions are never cut without saying where the rest is.
_TRUNCATED_OWNER_TEXT = " [truncated] Call read_brief for the full text."
_OLDER_EVENTS = "[older events omitted]"
_MORE_OBLIGATIONS = "[more obligations omitted]"

_INSTRUCTIONS = (
    "Work in this experiment's worktree. Use the turn tools for cluster, job,\n"
    "checkpoint, report, owner and integration actions; this prompt carries no\n"
    "cluster context. If OWNER APPROVAL DECISION or PROJECT ORCHESTRATOR APPROVAL authorizes an objective, copy its approval_request_id and objective exactly into submit_job; do not rewrite either. The backend verifies the source-specific proof.\n"
    "End every turn with one JSON object:\n"
    '{"status": "continue" | "wait" | "needs_owner" | "done",\n'
    ' "summary": "<nonblank>", "next": "<nonblank>",\n'
    ' "integrate": {"value": true | false, "reason": "<nonblank>"}}\n'
    "integrate is optional, and required only when status is done.\n"
    "continue starts the next turn; wait needs an active job, pending answer, or next exactly timer:<seconds> (60..86400); timer is only valid with wait, and is ignored while a job is active.\n"
    "Jobs that succeed with a declared result_file are registered automatically. You are woken when a job fails\n"
    "and when every job submitted in one turn has ended, so submit whole batches and depends_on chains\n"
    "(train then evaluate) in one turn and wait without a timer while jobs run.\n"
    "Use ask_owner for questions and objective approvals. Autopilot member requests go to the project orchestrator.\n"
    "Use needs_owner when you asked for input; done needs a published report.\n"
)

_FRAME = (
    "RESEARCH TURN\n"
    "\nBRIEF\n\n"
    "\nOWNER CONSTRAINTS\n\n"
    "\nLATEST CHECKPOINT\n\n"
    "\nRECENT EVENTS\n\n"
    "\nOPEN OBLIGATIONS\n\n"
    "\nINSTRUCTIONS\n"
)
# The frame, the instructions and the newline that ends the joined prompt.
_FRAME_BYTES = len(_FRAME.encode()) + len(_INSTRUCTIONS.encode()) + 1


def _nonblank(value):
    if not value.strip():
        raise ValueError("must not be blank")
    return value


def timer_delay(next_value: str) -> int | None:
    """Parse the one exact bounded timer syntax accepted for a settled wait."""
    if not isinstance(next_value, str) or not next_value.startswith("timer:"):
        return None
    value = next_value.removeprefix("timer:")
    if not value.isascii() or not value.isdecimal() or value.startswith("0") or len(value) > 5:
        raise ValueError("timer must use exact syntax timer:<integer seconds>")
    delay = int(value)
    if not 60 <= delay <= 86400:
        raise ValueError("timer seconds must be between 60 and 86400")
    return delay


def _action_marker(action_id):
    """Return the saved action's marker line, or nothing when none was named."""
    if action_id is None:
        return ""
    if not isinstance(action_id, str):
        raise TypeError("action_id must be text")
    try:
        canonical = str(UUID(action_id))
    except ValueError:
        raise ValueError("action_id must be a UUID") from None
    return f"ACTION {canonical}\n"


class IntegrationDecision(StrictModel):
    """C6's required pre-integration answer, kept inside the turn-end result."""

    value: bool = Field(strict=True)
    reason: str = Field(min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def reason_present(cls, value):
        return _nonblank(value)


class TurnEnd(StrictModel):
    """The exact turn-end object C7 enforces; no other result shape is accepted."""

    status: Literal["continue", "wait", "needs_owner", "done"]
    summary: str = Field(min_length=1, max_length=4000)
    next: str = Field(min_length=1, max_length=2000)
    integrate: IntegrationDecision | None = None

    @field_validator("summary", "next")
    @classmethod
    def text_present(cls, value):
        return _nonblank(value)

    @model_validator(mode="after")
    def done_integrates(self):
        if self.status == "done" and self.integrate is None:
            raise ValueError("done requires an integration decision")
        return self


class TurnEvidence(StrictModel):
    """Facts the caller observed; this module never reads state to guess them."""

    active_jobs: int = Field(default=0, ge=0, strict=True)
    pending_answers: int = Field(default=0, ge=0, strict=True)
    validated_timer: bool = False
    open_ask_owner: bool = False
    published_report: bool = False


def validate_turn_end(turn: TurnEnd, evidence: TurnEvidence | None = None) -> TurnEnd:
    """Enforce C7's turn-end evidence rules and return the accepted result.

    A timer is evidence only once the caller has validated it against ``next``; this
    function parses no timer text. ``continue`` needs no evidence because it queues
    the next turn immediately.
    """
    evidence = evidence or TurnEvidence()
    if turn.status == "wait" and not (
        evidence.active_jobs or evidence.pending_answers or evidence.validated_timer
    ):
        raise ValueError("wait needs an active job, a pending owner answer, or a validated timer")
    if turn.status == "needs_owner" and not evidence.open_ask_owner:
        raise ValueError("needs_owner needs an open ask_owner")
    if turn.status == "done" and not evidence.published_report:
        raise ValueError("done needs a published report")
    return turn


def _text(value, name):
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    return value


def _items(values, name):
    if isinstance(values, str):
        raise TypeError(f"{name} must be a sequence of text")
    items = list(values)
    if any(not isinstance(item, str) for item in items):
        raise TypeError(f"every {name} must be text")
    return items


def _printable(text):
    """Keep line structure but drop control characters from agent-authored text."""
    return "".join(char for char in text if char == "\n" or char.isprintable())


def _one_line(text):
    return " ".join(_printable(text).split())


def _fit(text, limit, marker=_TRUNCATED):
    """Cut text to at most limit UTF-8 bytes on a character boundary, marked."""
    encoded = text.encode()
    if len(encoded) <= limit:
        return text
    keep = limit - len(marker.encode())
    if keep <= 0:
        return ""
    return encoded[:keep].decode("utf-8", "ignore") + marker


def _owner_text(items, limit):
    """The owner's instructions whole and with their line structure, or cut and marked."""
    text = "\n\n".join(item for item in (_printable(value).strip() for value in items) if item)
    return _fit(text, limit, _TRUNCATED_OWNER_TEXT) if text else "none recorded"


def with_checkpoint(prompt: str, markdown: str | None) -> str:
    """Fill the deferred notebook section without changing the saved action input."""
    before, marker, after = prompt.rpartition(
        f"\nLATEST CHECKPOINT\n{DEFERRED_CHECKPOINT}\n\nRECENT EVENTS\n"
    )
    # A marker quoted in the brief is followed by the actual checkpoint section.
    if not marker or "\nLATEST CHECKPOINT\n" in after:
        return prompt
    content = _printable(markdown) if markdown else "no checkpoint saved yet"
    budget = MAX_PROMPT_BYTES - 1 - len(prompt.encode()) + len(DEFERRED_CHECKPOINT.encode())
    rendered = _fit(content, min(budget, MAX_CHECKPOINT_BYTES))
    return f"{before}\nLATEST CHECKPOINT\n{rendered}\n\nRECENT EVENTS\n{after}"


def _bounded_lines(items, limit, *, none_text, omitted_marker, recent):
    """Render bullet lines within limit bytes, marking every omission."""
    if not items:
        return none_text
    lines = [f"- {_one_line(item)}" for item in items]
    if recent:
        lines.reverse()
    reserve = len(omitted_marker.encode()) + 1
    kept = []
    used = 0
    for position, line in enumerate(lines):
        cost = len(line.encode()) + 1
        reserved = reserve if position < len(lines) - 1 else 0
        if used + cost + reserved > limit:
            break
        kept.append(line)
        used += cost
    if not kept:
        kept = [_fit(lines[0], max(0, limit - reserve - 1))]
    omitted = len(lines) > len(kept)
    if recent:
        kept.reverse()
        if omitted:
            kept.insert(0, omitted_marker)
    elif omitted:
        kept.append(omitted_marker)
    return "\n".join(kept)


def approval_context(request_id, objective, answer):
    """Lossless handoff values for the model; this is not admission proof."""
    return (
        "\nOWNER APPROVAL DECISION\n"
        + json.dumps(
            {"approval_request_id": request_id, "objective": objective, "answer": answer},
            ensure_ascii=False,
        )
        + "\n"
    )


def orchestrator_approval_context(request_id, objective):
    """An approval attributed to the project orchestrator, not the human owner."""
    return (
        "\nPROJECT ORCHESTRATOR APPROVAL\n"
        + json.dumps(
            {
                "approval_request_id": request_id,
                "objective": objective,
                "approved_by": "project orchestrator",
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def turn_prompt(
    *,
    brief: str,
    owner_constraints: Sequence[str] = (),
    checkpoint: str | None = None,
    events: Sequence[str] = (),
    obligations: Sequence[str] = (),
    action_id: str | None = None,
    owner_approval: tuple[str, str, str] | None = None,
    orchestrator_approval: tuple[str, str] | None = None,
    project_status: str | None = None,
    lead_guidance: str = "",
    ledger: str | None = None,
    worktree_conventions: str = "",
) -> str:
    """Build one deterministic, bounded turn prompt from the saved turn inputs.

    Sections keep their fixed order and headers whatever the input. The brief and the
    owner constraints keep their lines and are cut only beyond their own caps, with a
    pointer to ``read_brief``. Recent events are kept newest-first before the rest are
    dropped, the checkpoint takes up to about 4 KB of the space left over, and cuts are
    marked instead of silently shortening.
    A contract 4 action's UUID is rendered inside the same byte budget so the saved
    prompt names the exact action it belongs to. Named branch worktree runs end the
    instructions with the worktree conventions, which forbid agent Git commits.
    """
    brief = _printable(_text(brief, "brief"))
    constraints = _items(owner_constraints, "owner constraint")
    events = _items(events, "event")
    obligations = _items(obligations, "obligation")
    if checkpoint is not None:
        checkpoint = _printable(_text(checkpoint, "checkpoint"))

    marker = _action_marker(action_id)
    conventions = (
        f"{_one_line(_text(worktree_conventions, 'worktree conventions'))}\n" if worktree_conventions else ""
    )
    approval = approval_context(*owner_approval) if owner_approval else ""
    if orchestrator_approval:
        approval += orchestrator_approval_context(*orchestrator_approval)
    if len(approval.encode()) > MAX_APPROVAL_CONTEXT_BYTES:
        # Older saved approvals may exceed the newer handoff bound. Do not
        # present a truncated objective as the exact value for submission.
        approval = "\nOWNER APPROVAL DECISION\nSaved objective too large; request a shorter approval.\n"
    budget = (
        MAX_PROMPT_BYTES
        - 1
        - _FRAME_BYTES
        - len(marker.encode())
        - len(approval.encode())
        - len(conventions.encode())
    )
    # Reserve the short empty-section messages when long approval context
    # leaves little room for optional narrative. Keep the deferred marker whole.
    if approval:
        budget -= 128
    status = ""
    if project_status is not None:
        header = "\nPROJECT STATUS\n" + LEAD_ROLE + _printable(_text(lead_guidance, "lead guidance"))
        status_budget = min(budget - 512, MAX_PROJECT_STATUS_BYTES) - 1
        status = header + _fit(_printable(_text(project_status, "project status")), status_budget) + "\n"
        ledger_text = (
            _fit(
                _printable(_text(ledger, "ledger")),
                min(MAX_LEDGER_BYTES, budget - 1024 - len(status.encode())),
                _LEDGER_TRUNCATED,
            )
            if ledger
            else "no ledger saved yet"
        )
        status += f"\nRESEARCH LEDGER\n{ledger_text}\n"
        budget -= len(status.encode())
    brief_text = _fit(brief, min(budget, MAX_BRIEF_BYTES), _TRUNCATED_OWNER_TEXT)
    budget -= len(brief_text.encode())
    constraints_text = _owner_text(constraints, min(budget, MAX_CONSTRAINTS_BYTES))
    budget -= len(constraints_text.encode())
    events_text = _bounded_lines(
        events,
        min(budget, MAX_EVENTS_BYTES),
        none_text="no events since the last turn",
        omitted_marker=_OLDER_EVENTS,
        recent=True,
    )
    budget -= len(events_text.encode())
    obligations_text = _bounded_lines(
        obligations,
        min(budget, MAX_OBLIGATIONS_BYTES),
        none_text="none open",
        omitted_marker=_MORE_OBLIGATIONS,
        recent=False,
    )
    budget -= len(obligations_text.encode())
    checkpoint_text = (
        checkpoint
        if checkpoint == DEFERRED_CHECKPOINT
        else _fit(checkpoint, min(budget, MAX_CHECKPOINT_BYTES))
        if checkpoint
        else "no checkpoint saved yet"
    )

    return (
        "RESEARCH TURN\n"
        f"{marker}{approval}{status}"
        f"\nBRIEF\n{brief_text}\n"
        f"\nOWNER CONSTRAINTS\n{constraints_text}\n"
        f"\nLATEST CHECKPOINT\n{checkpoint_text}\n"
        f"\nRECENT EVENTS\n{events_text}\n"
        f"\nOPEN OBLIGATIONS\n{obligations_text}\n"
        f"\nINSTRUCTIONS\n{_INSTRUCTIONS}{conventions}\n"
    )
