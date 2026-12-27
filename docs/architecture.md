# Architecture

ExperimentTracker has one execution authority: a Python process with a SQLite
database on local disk and one ownership lock. Its FastAPI server binds to loopback
and serves the built React client. A pinned Codex App Server child runs the agent
sessions; Slurm runs the jobs. An optional Worker relays commands and published
views for hosted and phone access. This is single-owner software with a trusted
agent: worktree isolation and tool checks are workflow controls, not OS
containment or tenant isolation.

## Research loop (contract 4)

New experiments use execution contract 4. Each experiment has one agent session
whose working directory is the experiment's Git worktree on branch
`exp/<date>-<slug>`. The session is resumed while under a context threshold and
otherwise rotates to a new thread seeded from the agent's saved checkpoint. Each
turn's input is small: the whole brief and the project instructions current when
the turn was queued (each up to 8 KB, cut beyond that with a pointer to
`read_brief`), the latest checkpoint, events since the last turn (job outcomes with
a log tail, owner messages and answers, integration results), open obligations and
a short instruction block, all under a 32 KB hard bound. Everything else is behind
tools, each validated when called:

| Tool | Purpose |
| --- | --- |
| `cluster_info` | Partitions, limits and owner caps |
| `read_brief` | The full brief and current project instructions |
| `submit_job` | Commit the worktree, export that commit, validate resources, record the intent, submit |
| `job_status`, `job_logs`, `cancel_job` | Bounded reads; exact cancellation |
| `register_result`, `register_figure` | Validated metrics JSON (a declared `result_file` is registered automatically); a small published image |
| `update_report`, `save_checkpoint` | New working report version; versioned notebook |
| `ask_owner` | A question, or an objective approval |
| `request_integration` | Queue the branch for merging |

A turn ends with `continue`, `wait` (needs an active job, a pending answer or a
timer; a timer is ignored while a job is active), `needs_owner` (needs an open `ask_owner`) or `done` (needs a published
report and an integrate decision). An experiment must have its objective approved,
by the owner or by Autopilot within its envelope, before `submit_job` succeeds.
Jobs run from an exported commit with per-attempt output directories outside the
repository. A job may depend on earlier jobs of its experiment: queued or running
ones gate it with Slurm `afterok` (and `--kill-on-invalid-dep=yes`), so a chain is
queued in one turn, and it reads their outputs by path through
`EXPERIMENT_DEPENDENCIES`. Contract-4 jobs may request GPUs within the optional
owner resource limits; no GPU-hour budget is applied.

Agents wake only on events: a failed or cancelled job, a finished batch, an
answer, an owner message, an integration result or their own timer, debounced by
60 seconds. A batch is every job one turn submitted; its successful jobs wait,
saved, until its last job ends, then share one turn. A successful job's declared
`result_file` is registered in the transaction that saves it complete; a file that
fails validation wakes the agent like a failure. Healthy jobs cost no inference. The backend commits, waits, polls and publishes; the agent
researches.

**Integration.** The backend merges an experiment branch into the project base
branch through a serialized queue: a `--no-ff` merge in a dedicated worktree, an
integrator turn on conflict, the project's optional `check_command`, optional owner
approval (`integration.require_approval`), then a fast-forward of the main checkout.
A failed check never merges. **Revert integration** reverts the merge commit.

**Obligations.** Every unfinished experiment has an open obligation owned by the
backend, the agent, the owner or an external system. A watchdog reports experiments
without one. Unexpected errors hold one experiment with backoff; only explicit
scientific or owner decisions fail it.

**Uncertainty.** Submissions and turns can fail after the external system accepted
them. The backend records each intent first and reconciles exact job, action,
thread and turn identities. Uncertainty holds; it never causes a duplicate
dispatch. A turn the runtime reports interrupted or failed (for example by a quota
hold) is a known outcome, not uncertainty: it settles as failed and a new turn
resumes its thread once admitted. Commands, events, outbox writes and readiness
changes are transactional and idempotent.

**Admission.** Agent turns run only under fresh subscription quota windows
(defaults reserve 25% of the five-hour and 10% of the weekly window, resuming at
30%/15%). Stale, unknown or denied quota holds turns; job observation and
publication continue. A future API-billed backend would run only when the owner
configures it, under an owner spend budget.

**Archived contracts.** Contract 3 and older records are read-only: their saved
evidence stays readable, exact in-flight identities could settle, but their stages
never advance.

## Autopilot

Autopilot is opt-in per project. Activating a run creates a lead experiment, a
contract-4 experiment with a deterministic id and the marker
`contract.autopilot_lead.run_id`. The lead has project tools instead of compute
tools: `project_status`, `create_experiment`, `message_experiment`,
`control_experiment`, `request_integration`, `update_document`, `publish_paper` and
`approve_experiment_objective`, plus `cluster_info`, `save_checkpoint`,
`update_report` and `ask_owner`. It wakes once per burst of project updates
(member approval requests, completions and failures, owner messages, policy
revisions, calendar boundaries, deadlines). The run lasts until its
paper passes review in the writing phase, or until the handoff: a lead turn that ends
with `done` earlier is accepted, but the lead stays live. While the paper is being
written, `done` on an unreviewed version asks for its review; otherwise the lead is
woken once to continue. A lead that completed too early reopens on the next project
update, and a finished one reopens when the owner writes to it.
Every lead turn opens with guidance for the current calendar phase, the count of
open member experiments, and the run's research ledger: the `ledger` project
document, which the lead keeps current with `update_document` (claim, hypotheses,
unexplained results, candidate directions) and which is shown up to 6 KB. The ledger is
rewritten, not appended to: a version over 12,000 characters (`MAX_LEDGER`) is refused,
and earlier versions stay readable with `project_status`. The instruction to start the
next question belongs to the exploring phases only, so a converged or writing run is
never told to look for new work.

The paper is one folder in the lead's worktree, with its own class and style files,
published whole with `publish_paper` (`paper.py`). The tracker copies the folder without
links or build products, runs pdflatex and BibTeX on the copy with shell escape off, file
access confined to the copy and the TeX installation, and one 90-second deadline, renders
the pages with Ghostscript, and saves the result under `state_dir/papers/<request id>/`.
A folder that does not compile returns its LaTeX errors and publishes nothing, so the last
good version stays official; `update_document` refuses the paper's text. The `paper.tex`
document keeps the flattened source for the Strategist. Pages, figures, citations, TODO
marks and visible problems are counted from the source and the log, and appear in every
project status, so the lead and the Strategist both see a paper without figures. The web
app shows the page images with the PDF and the sources, and the handoff archive holds the
folder. On a host without pdflatex the sources are saved uncompiled and marked so.

A turn that fails before it is sent stays queued. After five failures it is retried once a
minute, and after 30 minutes the owner is told once (`stalls.py`): a `stalled` run notice
for Autopilot work, which mutes do not silence, or the `turn_not_starting` hold for any
other experiment. Three failed Strategist sessions in a row raise the same notice. All
clear by themselves when the turn runs.

A Strategist decides the run's direction (T5.11). From main argument until the
handoff, a session is queued when there is news (a finished member, a calendar
boundary, an owner message, a refused lead `done`) and at least four hours have
passed since the last one, or weekly when nothing happens. A failed session is asked
again after the same four hours. Each session is one
`agent_actions` row with phase `strategist` on the lead experiment: its exact
prompt (policy, calendar, status, ledger, claims, weekly report, literature, venue
rules, the paper draft with counted properties, its previous note, its decision
history and the member reports, older ones cut to one line of outcome) is rebuilt and saved before dispatch, and it runs as a
fresh, read-only, tool-free turn with structured output, on the policy's
`strategist_model` and `strategist_reasoning_effort` (default: the executor model
at `high`). The note is published as the next `strategy` document version and
wakes the lead, which follows its decision and first brief or records in the
ledger why not. Nobody approves a note. A session shares the lead's pool owner,
so it never overlaps the lead's own turns; a lost turn is read back by its saved
identity and never resent. The synthetic demo runs no Strategist.

The calendar, not the results, decides when exploring may stop. A note chooses
continue, branch or pivot; `converge` is refused until halfway through ablations
(`CONVERGE_AFTER`) and is the only decision in the writing phase. A converge note
carries a paper plan instead of directions. From then on the lead gets the writing
guidance and `create_experiment` accepts only writing purposes; a later note can
reopen exploration before the writing phase starts, and so can an owner who moves
the deadline back. While writing, a session is also queued when the paper draft
changed, at most every six hours.

The same session reviews the paper. It receives the page images of the newest compiled
version as image inputs, saved with the version number beside the prompt, and gives a
verdict: `ready`, or `major_revision` with up to six blocking points, which open the
lead's following turns and are shown in the web app. Only `ready` on the newest version
lets `done` end the run, so neither the lead's own judgment nor a later edit can. A
submitted paper is reviewed two hours after the last session (`REVIEW_INTERVAL`). The
tracker counts defects only; a threshold on citations or figures would become a target.

Each note states the claim and its biggest
weakness in plain sentences, which the web app shows as the run's current state.

The policy (calendar, open-experiment limit, approval envelope, subscription
reserves) is data checked where work is admitted, not a second engine. Pausing or
revising a run holds the lead's turns. The GPU-week budget is not enforced on
contract 4 (T5.1g deferred), so member GPU jobs are bounded only by Slurm and the
owner resource limits. Project documents are versioned and published; missing
results stay TODO. Handoff readiness is the lead's judgment for researcher review,
never scientific certification or submission.

## Hosted relay

The Worker is a relay with no research semantics. The executor publishes
revisioned projection documents (experiments, projects, status, inbox,
conversation, knowledge, Autopilot, maintenance) and blobs, polls the command queue
outbound, commits each command locally and settles it with a receipt. The browser
reads projections and blobs and posts generic commands; refusals come back in
receipts. The local FastAPI server serves the same projection and command endpoints,
so the UI has one data layer. The Worker also holds the browser session, PWA assets
and Web Push follows keyed by projection, or `all` for every experiment on a device. Pre-relay D1 tables remain, unused, so
migrations stay append-only. Published views stay available while the executor is
offline.

**Attention.** Each experiment view carries `attention`, derived by the executor:
`needs_you` (the most urgent owner question or approval, a `needs_owner` turn without
one, a legacy plan review, a failure, an owner-only hold or a refused command),
`unread_report` (the newest ready report above the one the owner last opened) and
`muted`. The `projects` view counts them per project. Owner commands `report_seen`,
`notifications` and `attention_ack` save these choices on the executor. A push is sent
only when an item enters attention since the last accepted publication, never for
progress or a muted experiment; Autopilot member experiments start muted. A new
experiment's first publication pushes what already needs the owner; the schema-28 upgrade
records what was active as announced and republishes every live view once. These owner
commands republish the view without moving its `updated_at`.

Browser identity and the executor credential are separate. Hosting is
owner-private. The service worker caches installation assets only, not research
content.

## Testing boundary

The Python suite, the gateway tests (real local D1/R2) and the browser scripts in
`web/scripts/` use synthetic state, fake clocks and demo schedulers and agents. They
are not live acceptance of Slurm, the managed runtime, private hosting or a phone.

## Source map

| Directory | Purpose |
| --- | --- |
| `src/experimenttracker` | CLI, API, workflow tick, SQLite store, scheduler adapters, agent pool |
| `.../research` | Contract-4 session, tools, dispatch, settlement, wakeups, demo |
| `.../engine` | Git worktrees, environments, job runner, integration queue |
| `.../core` | Obligations and liveness |
| `.../publish` | Projections, notifications, command dispatch |
| `.../machine_contexts` | Agent guidance for the local and remote routes |
| `web` | Responsive UI; `web/scripts/` holds synthetic browser checks |
| `gateway` | Worker, append-only D1 migrations, local D1/R2 tests |
| `tools/codex` | Locked project-local Codex runtime |
| `tests` | Workflow, recovery, resources, publication and API tests |
