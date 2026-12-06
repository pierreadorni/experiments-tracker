"""One agent selector over derived reservations: which saved row owns which process.

Every admission site keeps its own authority checks and deterministic preparation,
then offers a prepared proposal instead of creating a dispatch task. One selector
merges the roles' scan queues by priority class, re-checks eligibility and claims the owner,
a free connection and one configured turn in a single synchronous section before
the task exists. A turn needs both a free connection and free capacity: configured
sessions minus live claims minus saved dispatching/running/uncertain turns of the
three action tables, each counted once. A saved turn whose outcome is unknown
therefore keeps holding the account until it is read back, while reconciliation
needs no capacity. A callback (request, activity, pending answer) is routed through
the reservation, so it reaches only the owner its saved turn proves; a reservation
is reconstructed from the authoritative source row and never becomes a second
execution database. Interrupts, readback and shutdown also leave through the
reservation's own live connection; a reservation without one keeps its uncertainty.
The pool also owns the one quota-policy decision that selection filters and the
binding check before dispatch intent share.

The pool's connections are explicit slots: each holds one agent process and the task
state of its current process generation, while the workflow stays the single owner
of controllers, registries, quota and the store.
"""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .quota import Decision, plenty

if TYPE_CHECKING:
    from .workflow import Workflow

# Priority classes: the next free connection serves the lowest class first.
# Conversation, experiment (stage and monitor), research, supervisor, title. A
# non-weekly owner-requested project turn ranks as conversation, weekly synthesis
# as supervision; the owner key does not change with the priority class.
CONVERSATION_PRIORITY = 0
EXPERIMENT_PRIORITY = 1
RESEARCH_PRIORITY = 2
SUPERVISOR_PRIORITY = 3
TITLE_PRIORITY = 4

# A saved row in one of these states may still be an outstanding remote turn, so
# its owner stays exclusive while no live task holds a physical slot.
UNSETTLED_STATES = frozenset({"dispatching", "running", "uncertain", "received"})
UNSETTLED_STATES_SQL = "('dispatching','running','uncertain','received')"

# Turns whose identity can outlive the process that sent them, so each may still
# occupy one configured turn of the managed account until it is read back.
SAVED_OWNED_STATES = "('dispatching','running','uncertain')"
TURN_DEBT_SOURCES = ("agent_actions", "project_turns")

# A saved row in one of these states proves its turn is over, so the claim of a task
# that has not run its release callback yet no longer holds a configured turn.
ENDED_STATES = frozenset({"received", "completed", "failed", "superseded", "waiting"})

# Weekly synthesis needs spare quota, not merely the ordinary admission threshold.
WEEKLY_PLENTY_REASON = "weekly synthesis requires plentiful subscription quota"

TITLED_PHASES = {"title": "title", "summarize_title": "title", "strategist": "strategist"}

# Tables whose saved thread/turn identity can be matched to a callback.
ROUTED_SOURCES = ("agent_actions", "project_turns")


def experiment_owner(eid):
    return ("experiment", eid)


def strategist_owner(eid):
    """A Strategist session runs beside its lead's turns, one session per lead at a time."""
    return ("strategist", eid)


def action_owner(row):
    return (strategist_owner if row["phase"] == "strategist" else experiment_owner)(row["experiment_id"])


def project_owner(pid):
    return ("project", pid)


def role_for_phase(phase):
    if phase.startswith("discuss:"):
        return "conversation"
    if phase.startswith("integration:"):
        return "integration"
    return TITLED_PHASES.get(phase, "stage")


@dataclass(frozen=True)
class Proposal:
    """One prepared turn offered to the next selection; nothing is claimed yet.

    A role's proposals keep that role's own scan order (``rank``); two different roles
    share only the priority class, so their current heads fall back to the saved
    creation time, source table and row ID instead of comparing unrelated scan ranks.
    """

    role: str
    source_table: str
    row: dict
    owner: tuple
    priority: int
    rank: int
    connections: tuple
    dispatch: object

    @property
    def key(self):
        return (self.source_table, self.row["id"])

    @property
    def created(self):
        return self.row.get("created_at") or 0

    @property
    def head_key(self):
        """What two role heads compare: priority class, then saved identity."""
        return (self.priority, self.created, *self.key)


@dataclass(frozen=True)
class Connection:
    """One App Server process: the slot that runs it and that slot's start count."""

    slot: int
    start: int


@dataclass
class AgentSlot:
    """One configured connection: its agent process and this generation's task state.

    A slot carries only what belongs to that connection. Controllers, registries,
    quota, the store and the subscriptions stay on the one owning workflow, so no
    slot can become a second execution owner.
    """

    index: int
    agent: object
    workflow: "Workflow"
    agent_ready: bool = False
    agent_error: str | None = None
    last_agent_start: float = 0.0
    last_quota_refresh: float = 0.0
    agent_task: asyncio.Task | None = None
    active_action: str | None = None
    quota_task: asyncio.Task | None = None


@dataclass
class Reservation:
    source_table: str
    action_id: str
    role: str
    owner: tuple
    slot: int | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    connection: Connection | None = None

    @property
    def key(self):
        return (self.source_table, self.action_id)


class AgentPool:
    def __init__(self, workflow, agent):
        self.workflow = workflow
        self.store = workflow.store
        # The primary connection is slot zero of the one pool; every other slot is
        # added by ``start_agent_pool``. No slot is another workflow.
        self.slots = [AgentSlot(index=0, agent=agent, workflow=workflow)]
        self.reservations = {}
        self.answers = {}
        self.research_threads = {}
        # Prepared turns of the current selection round; never a persistent queue.
        self.proposals = []
        # Shutdown closes the transports and later the store; a task that ends then
        # must not read or rewrite the rows its withdrawal already left uncertain.
        self.closing = False

    @property
    def primary(self):
        """The one connection the workflow's own single-connection paths use."""
        return self.slots[0]

    def add_slot(self, agent):
        """Register one configured connection with its own agent process."""
        slot = AgentSlot(index=len(self.slots), agent=agent, workflow=self.workflow)
        self.slots.append(slot)
        return slot

    def quota(self, *, eid=None, run=None, origin=None):
        """The one quota decision for a saved turn, at selection and before dispatch.

        An experiment turn of an Autopilot member takes that run's stricter reserve
        policy, a research turn its own run's, and a weekly synthesis also needs
        plenty of quota left; every other turn keeps the ordinary threshold. The
        gate keeps its own hysteresis and reserve arithmetic. A selection decision is
        a filter only, so each dispatch path asks again immediately before it saves
        dispatch intent; a denial there claims nothing and launches nothing.
        """
        gate, service = self.workflow.gate, self.workflow.research.service
        if run is not None:
            return service.quota(gate, run=run)
        if eid is not None:
            return service.quota(gate, eid=eid)
        decision = gate.decide()
        if origin == "weekly" and decision.admitted and not plenty(gate, decision):
            return Decision(False, WEEKLY_PLENTY_REASON, decision.remaining, decision.observed_at)
        return decision

    def slot(self, index):
        """The physical slot with this index, or None outside the pool."""
        if index is None or index >= len(self.slots) or index < 0:
            return None
        return self.slots[index]

    def connection(self, slot, start_count):
        """The App Server process a callback arrived on, read at receipt."""
        return Connection(slot=slot.index, start=start_count)

    def live_slot(self, reservation):
        """The slot whose current process still is this reservation's connection.

        A reconstructed or settled reservation names no process, and a restarted
        slot holds a later start count; neither can speak for the saved turn.
        """
        connection = getattr(reservation, "connection", None)
        if connection is None:
            return None
        slot = self.slot(connection.slot)
        if slot is None or self.connection(slot, slot.agent.start_count) != connection:
            return None
        return slot

    def live_owner(self, connection, thread_id, turn_id):
        """The reservation whose saved turn matches a callback on this exact process.

        The saved row carries the exact thread/turn; the reservation must still
        hold that same process, so a settled or restarted owner is never credited.
        """
        if not thread_id or not turn_id:
            return None
        # Only the few reservations on this process are candidates; each is checked
        # against its saved row by primary key, never by scanning a source table.
        for reservation in list(self.reservations.values()):
            if reservation.connection != connection or reservation.source_table not in ROUTED_SOURCES:
                continue
            row = self.store.one(
                f"SELECT thread_id,turn_id FROM {reservation.source_table} WHERE id=?",
                (reservation.action_id,),
            )
            if row and (row["thread_id"], row["turn_id"]) == (thread_id, turn_id):
                return reservation
        return None

    def propose(self, *, role, source_table, row, owner, priority, connections, dispatch):
        """Offer one prepared turn; nothing is claimed or created until ``admit``."""
        rank = sum(1 for proposal in self.proposals if proposal.role == role)
        proposal = Proposal(
            role=role,
            source_table=source_table,
            row=row,
            owner=owner,
            priority=priority,
            rank=rank,
            connections=tuple(connections),
            dispatch=dispatch,
        )
        self.proposals = [offered for offered in self.proposals if offered.key != proposal.key]
        self.proposals.append(proposal)

    def admit(self):
        """Claim and start the best eligible proposals; one synchronous section.

        Each role keeps its own queue in scan order; only the current head of each
        role competes, by priority class then saved identity. The chosen head is popped
        so its role's next proposal is exposed, and an ineligible head (settled row,
        busy owner, no free connection) is skipped without hiding the rest of its
        queue or reordering another role's scan. Without a free configured turn, or
        once shutdown started, nothing more starts; a proposal no free connection can
        host is dropped with its source row still pending, and a turn whose outcome is
        unknown never returns here as a replacement.
        """
        queues = {}
        for proposal in self.proposals:
            queues.setdefault(proposal.role, []).append(proposal)
        for queue in queues.values():
            queue.sort(key=lambda proposal: proposal.rank)
        self.proposals = []
        while queues:
            if self.closing or self.turn_capacity() <= 0:
                return
            role = min(queues, key=lambda role: queues[role][0].head_key)
            proposal = queues[role].pop(0)
            if not queues[role]:
                del queues[role]
            if not self.unchanged(proposal):
                continue
            slot = self.free_connection(proposal)
            if slot is None or not self.owner_free(proposal.owner):
                continue
            self.start(proposal, slot)

    def process_busy(self, slot):
        """Whether a live claim of any role still runs on this slot's process.

        Every role keeps its turn on the connection it was dispatched through, so a
        slot may reconnect only when no claim of any source table survives on its
        current process. A reconstructed or restarted reservation names another
        process and never blocks this one.
        """
        connection = self.connection(slot, slot.agent.start_count)
        return any(reservation.connection == connection for reservation in self.reservations.values())

    def turn_debt(self):
        """Saved turns that may still be live on the account, each counted once."""
        return {
            (table, row["id"])
            for table in TURN_DEBT_SOURCES
            for row in self.store.rows(f"SELECT id FROM {table} WHERE state IN {SAVED_OWNED_STATES}")
        }

    def turn_capacity(self):
        """Free configured turns: sessions minus claimed turns minus unclaimed saved turns.

        A claim holds one turn until its saved row proves that turn over (received or
        terminal), so a finished turn frees its unit even before the task's own
        release callback runs; an unsent claim still counts because it can become a
        real turn at its next await. A saved dispatching/running/uncertain row without
        a claim may still be live remotely, so the conservative count keeps it and a
        shrunken pool can hold fewer free turns than it has saved debt. Received,
        pending never-sent and terminal rows consume no turn of their own, each saved
        turn is counted once, and readback, interrupt and shutdown never ask for
        capacity.
        """
        claimed = set()
        for reservation in self.reservations.values():
            if reservation.connection is None:
                continue
            saved = self.store.one(
                f"SELECT state FROM {reservation.source_table} WHERE id=?", (reservation.action_id,)
            )
            if saved is None or saved["state"] not in ENDED_STATES:
                claimed.add(reservation.key)
        return self.workflow.config.codex.max_sessions - len(claimed) - len(self.turn_debt() - claimed)

    def unchanged(self, proposal):
        """A held proposal still describes the saved row it was prepared from."""
        saved = self.store.one(f"SELECT state FROM {proposal.source_table} WHERE id=?", (proposal.row["id"],))
        return saved is not None and saved["state"] == proposal.row["state"]

    def free_connection(self, proposal):
        """The proposal's first slot that no live claim or task occupies."""
        thread = proposal.row.get("thread_id")
        affinity = self.research_threads.get(thread) if proposal.row.get("phase") == "research" else None
        if affinity is not None:
            owner = self.slot(affinity.slot)
            if owner is None or self.connection(owner, owner.agent.start_count) != affinity:
                # The process that loaded this thread is gone. A new process can resume it.
                self.research_threads.pop(thread, None)
                affinity = None
        for slot in proposal.connections:
            if affinity is not None and slot.index != affinity.slot:
                continue
            if not slot.agent_ready or slot.agent_task is not None:
                continue
            claimed = any(
                reservation.slot == slot.index and reservation.connection is not None
                for reservation in self.reservations.values()
            )
            if not claimed:
                return slot
        return None

    def remember_research_thread(self, slot, thread):
        """A loaded thread keeps its writer for the life of this App Server process."""
        self.research_threads[thread] = self.connection(slot, slot.agent.start_count)

    def owner_free(self, owner):
        """A live claim or a saved unsettled row keeps its owner's next turn out.

        The claim covers the moment before a dispatch saves its intent; the source
        rows cover an owner whose task ended while its turn stayed unsettled.
        """
        if any(
            reservation.owner == owner and reservation.connection is not None
            for reservation in self.reservations.values()
        ):
            return False
        kind, identity = owner
        if kind in ("experiment", "strategist"):
            # A lead's Strategist sessions and its own turns are separate owners.
            phase = "phase='strategist'" if kind == "strategist" else "phase!='strategist'"
            return not self.store.one(
                f"SELECT 1 FROM agent_actions WHERE experiment_id=? AND {phase} "
                f"AND state IN {UNSETTLED_STATES_SQL}",
                (identity,),
            )
        return not self.store.one(
            f"SELECT 1 FROM project_turns WHERE project_id=? AND state IN {UNSETTLED_STATES_SQL}",
            (identity,),
        )

    def start(self, proposal, slot):
        """Claim owner and connection, then create the dispatch task for that claim."""
        reservation = self.claim(
            role=proposal.role,
            source_table=proposal.source_table,
            row=proposal.row,
            owner=proposal.owner,
            slot=slot,
        )
        task = asyncio.create_task(proposal.dispatch(slot))
        task.add_done_callback(lambda finished: self.settle(reservation, finished))
        self.occupy(proposal, slot, task)
        return reservation

    def occupy(self, proposal, slot, task):
        """Publish the claimed task in the busy flag its own role still reads."""
        if proposal.source_table == "project_turns":
            self.workflow.supervisor.task, self.workflow.supervisor.active_id = task, proposal.row["id"]
        else:
            slot.agent_task, slot.active_action = task, proposal.row["id"]

    def claim(self, *, role, source_table, row, owner, slot):
        """Reserve an owner's agent before its dispatch task exists."""
        reservation = Reservation(
            source_table=source_table,
            action_id=row["id"],
            role=role,
            owner=owner,
            slot=slot.index,
            thread_id=row.get("thread_id"),
            turn_id=row.get("turn_id"),
            connection=self.connection(slot, slot.agent.start_count),
        )
        self.reservations[reservation.key] = reservation
        return reservation

    def settle(self, reservation, task=None):
        """Release a terminal or never-sent turn; unresolved work keeps its owner.

        A returned task proves nothing about the remote turn, so the source row
        decides: an unsettled state keeps logical ownership without a live slot.
        """
        if self.closing:
            return
        saved = self.store.one(
            f"SELECT state,thread_id,turn_id FROM {reservation.source_table} WHERE id=?",
            (reservation.action_id,),
        )
        self.forget_answers(reservation)
        if saved and saved["state"] in UNSETTLED_STATES:
            reservation.slot = None
            reservation.connection = None
            reservation.thread_id = saved["thread_id"]
            reservation.turn_id = saved["turn_id"]
            return
        self.reservations.pop(reservation.key, None)
        # A row without a saved turn was never sent, so the busy flag its claim
        # published is cleared with it instead of waiting for the role's own drain.
        if task is not None and (saved is None or saved["turn_id"] is None):
            self.release_flag(reservation, task)

    def release_flag(self, reservation, task):
        """Clear the busy flag of a released never-sent claim, where its role reads it."""
        if reservation.source_table == "project_turns":
            owner = self.workflow.supervisor
            if owner.task is task:
                owner.task, owner.active_id = None, None
            return
        slot = self.slot(reservation.connection.slot) if reservation.connection else None
        if slot is not None and slot.agent_task is task:
            slot.agent_task, slot.active_action = None, None

    def remember_answer(self, pending_id, connection, reservation):
        """Bind a saved answer to the process and reservation that asked for it."""
        self.answers[pending_id] = (connection, reservation)

    def forget_answers(self, reservation):
        for pending_id, (_, owner) in list(self.answers.items()):
            if owner is reservation:
                del self.answers[pending_id]

    async def reply(self, pending):
        """Send one recorded answer through its own process, at most once.

        An expired, settled or restarted owner cannot be replayed: its answer is
        dropped instead of answering a live successor's turn.
        """
        saved = self.answers.pop(pending["id"], None)
        if saved is None:
            return False
        connection, reservation = saved
        slot = self.slot(connection.slot)
        if (
            slot is None
            or reservation.connection != connection
            or self.connection(slot, slot.agent.start_count) != connection
        ):
            return False
        await slot.agent.reply(pending)
        return True

    def settle_row(self, source_table, action_id):
        """Re-settle a row that a controller settled outside its dispatch task."""
        reservation = self.lookup(source_table, action_id)
        if reservation is not None:
            self.settle(reservation)

    async def interrupt(self, reservation):
        """Interrupt the exact saved turn through the process that owns it, if live.

        Returns whether a request was sent. A reservation without a live process
        keeps its saved uncertainty: another process is never asked to stop it.
        """
        slot = self.live_slot(reservation)
        if slot is None:
            return False
        saved = self.store.one(
            f"SELECT thread_id,turn_id FROM {reservation.source_table} WHERE id=?",
            (reservation.action_id,),
        )
        if not saved or not saved["thread_id"] or not saved["turn_id"]:
            return False
        await slot.agent.interrupt(saved["thread_id"], saved["turn_id"])
        return True

    def hold(self, action, reason):
        """Record a hold on one exact saved agent action and its owner."""
        with self.store.tx() as db:
            db.execute("UPDATE agent_actions SET interrupt_reason=? WHERE id=?", (reason, action["id"]))
        if action["phase"].startswith("discuss:"):
            self.workflow.conversation.hold(action["phase"].removeprefix("discuss:"), reason)
        else:
            self.store.update(action["experiment_id"], hold_reason=reason)

    async def interrupt_occupied(self, reason):
        """Hold and interrupt every occupied agent turn through its own live process."""
        for reservation in self.live():
            if reservation.source_table != "agent_actions":
                continue
            action = self.store.one("SELECT * FROM agent_actions WHERE id=?", (reservation.action_id,))
            if not action or action["state"] not in ("dispatching", "running") or not action["turn_id"]:
                continue
            self.hold(action, reason)
            await self.interrupt(reservation)

    def live(self):
        """Occupied reservations whose own process is still the one that holds them."""
        return [reservation for reservation in self.occupied() if self.live_slot(reservation) is not None]

    def read_slot(self, reservation):
        """A configured connection that may read a saved thread without a new turn.

        Readback prefers the reservation's own live process and falls back to any
        configured connection; it never starts a turn and never proves absence.
        """
        slot = self.live_slot(reservation)
        if slot is not None and slot.agent_ready:
            return slot
        return next((slot for slot in self.slots if slot.agent_ready), None)

    def lookup(self, source_table, action_id):
        return self.reservations.get((source_table, action_id))

    def occupied(self):
        """Every reservation; a slot holds a live task, None is saved ownership."""
        return list(self.reservations.values())

    def reconstruct(self):
        """Restore saved ownership from the source tables before any admission."""
        for row in self.store.rows(
            "SELECT id,experiment_id,phase,thread_id,turn_id FROM agent_actions "
            f"WHERE state IN {SAVED_OWNED_STATES}"
        ):
            self._saved("agent_actions", row, role_for_phase(row["phase"]), action_owner(row))
        for row in self.store.rows(
            f"SELECT id,project_id,thread_id,turn_id FROM project_turns WHERE state IN {SAVED_OWNED_STATES}"
        ):
            self._saved("project_turns", row, "supervisor", project_owner(row["project_id"]))

    def _saved(self, source_table, row, role, owner):
        self.reservations[(source_table, row["id"])] = Reservation(
            source_table=source_table,
            action_id=row["id"],
            role=role,
            owner=owner,
            thread_id=row["thread_id"],
            turn_id=row["turn_id"],
        )
