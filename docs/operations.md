# Operations

Use the same generated configuration for every command and restart, with uv,
Node 24, Slurm tools and the pinned runtime on the owner's noninteractive PATH. Run
one owner per state directory. Unrelated jobs and checkouts are outside this
application's authority.

## Status, stop and restart

```sh
uv run --locked experimenttracker --config .local/live.yaml doctor
uv run --locked experimenttracker --config .local/live.yaml status
uv run --locked experimenttracker --config .local/live.yaml inspect EXPERIMENT_UUID
```

These read saved state and dispatch nothing. Start the owner with `serve`; stop it
with Ctrl+C or SIGTERM. Shutdown saves state, takes an online backup and stops its
agent children; Slurm jobs keep running, and a restart with the same configuration
adopts their saved identities. Never use broad process kills or cancel scheduler
jobs as restart cleanup. Do not install a permanent supervisor until host policy and
local-disk retention are confirmed, and keep its secrets out of unit arguments and
logs.

In the UI, pausing the agent stops new turns and pausing compute stops new
submissions; running jobs continue. Turns also hold whenever the quota windows are
stale, unknown or below the reserve.

## Uncertain dispatch

Observe before retrying. These reconcile saved identities and never launch work:

```sh
uv run --locked experimenttracker --config .local/live.yaml reconcile --jobs
uv run --locked experimenttracker --config .local/live.yaml reconcile --action-id ACTION_UUID [--turn-id TURN_ID]
```

`--turn-id` recovers a lost response from an exact completed turn with matching
input. A research turn the runtime reports interrupted or failed settles as failed,
and the running owner then resumes its thread with a new turn. A job missing from
the queue has not necessarily succeeded; allow for accounting lag. Never clear an
uncertain intent or invent a job ID to make progress.

## Backups and retention

```sh
uv run --locked experimenttracker --config .local/live.yaml backup
```

This takes a SQLite online backup into `backup_dir` while the owner runs. Never copy
the live database file alone. Backups contain private briefs and paths: protect
them, keep them on separate retained storage and check integrity and foreign keys
on a copy. They exclude scientific outputs, worktrees, Codex conversation storage,
configuration and credentials; retain those separately. Nothing deletes outputs or
worktrees automatically.

The running owner clears obsolete acknowledged outbox payloads in small batches; it
never removes events, receipts or scientific records. The file shrinks only after
offline compaction. Rehearse it on a completed backup, never the live database:

```sh
python -m experimenttracker.retention --backup /protected/backup/workflow.sqlite
python -m experimenttracker.retention --backup /protected/backup/workflow.sqlite \
  --output /local/disk/compacted.sqlite
```

The first form is a read-only audit. The second writes a verified compacted copy
(it needs three times the input's free space and refuses to overwrite). Installing
a compacted database is a separate owner operation: stop the owner, hold its
ownership lock through a final backup, compaction, comparison and an atomic
same-filesystem replacement, and keep a verified rollback snapshot until the
restarted owner is accepted.

Restores need a stopped writer and reconciliation with external jobs and turns; an
old backup cannot undo work already submitted.

Each Jean Zay job receives its own copy of the committed source in
`<remote_run>/c4-source`, which costs hundreds of files against Jean Zay's WORK
file-count quota. Once a job is complete or failed, its result has been delivered
and no unfinished job depends on it, the owner replaces that folder with one
verified, read-only `c4-source.zip` beside the job's logs (in passes of up to 20
jobs per minute, paused during maintenance). Read an old job's code with
`unzip -l c4-source.zip`, or `unzip c4-source.zip -d <scratch folder>`. Each outcome
is saved as a `remote_source_archived` event; a failed attempt is retried after 15
minutes and never holds the engine. Write job outputs under `$EXPERIMENT_ROOT`, not
the source folder, so dependents read them unzipped.

## Application updates

Shared source lives on GitHub `main`. A push changes no installation: it does not
restart the executor, migrate state, submit work or publish the Worker.

To prepare a release, commit it and run the preparation in the foreground
(background it from your own shell if you like):

```sh
.venv/bin/python -m experimenttracker.maintenance prepare \
  --config /absolute/path/to/.local/live.yaml --commit FULL_COMMIT_SHA \
  --summary 'What changes'
```

It extracts the commit into `state_dir/releases/COMMIT`, installs locked
dependencies there (never into the running owner) and runs `make check`, outside
NSS-isolating sandboxes. Only a passing check registers the release as ready; a
failure registers it as failed. Repeating it for a ready commit changes nothing,
and preparation never grants install authority.

The owner installs from **Executor & quota → Application updates → Install
update…**. The executor then holds new dispatch and waits up to 2 hours for a safe
boundary (no running or uncertain turns, no uncertain submissions and no unfinished
transfers; an unanswered question does not hold it, and survives the restart). If
none comes, the install is refused and dispatch resumes. Otherwise it takes and
verifies a backup, stops the owner through its loopback API, starts the release
once and checks its health (a new boot of the expected commit, one healthy tick, a
ready agent, no executor error) before dispatch resumes. Saved identities are
protected by the migration test (`tests/test_schema_identities.py`), not at
handover. Slurm jobs are never cancelled or resubmitted. A failure before shutdown
leaves the old owner running; a later failure holds new work as **Update needs
attention**. While the owner is down the UI shows the last published step, and
**Update may need attention** if no executor has reported for 10 minutes. Nothing
is retried blindly or restored automatically. Evidence lives in
`state_dir/maintenance/REQUEST_UUID/`, `state_dir/releases/COMMIT/prepare.log` and
`backup_dir/maintenance/`.

Before installing a release that changes the engine, check a fresh offline backup:

```sh
uv run --locked python -m experimenttracker.drain_inventory BACKUP.sqlite
```

Worker changes are published separately through the owner's registered Site, in
the order the release notes give (see [the Phase 5 rollout](refactor/notes/t5-rollout.md)).
D1 production migrations are append-only. A source rollback is not a database
rollback: prefer a compatible forward fix.

## Autopilot

Compiled papers need `pdflatex`, `bibtex` and, for the page images, Ghostscript (`gs`) on
the executor host. Venue class files need no installation: the lead keeps them in the
paper folder.

Configure Autopilot in the project's Autopilot view: subject, scope, dates,
open-experiment limit, approval envelope and subscription reserves. Saving a draft
starts nothing; activating the run records the researcher's authorization and creates the
lead experiment. Pause holds the lead and member turns while jobs and publication
continue; Resume recomputes the calendar without catching up missed turns; Stop
ends automatic dispatch and keeps results. Member questions go to the lead for an
answer. The lead can also approve a member's exact objective within the run's
authority. The lead's questions for the researcher appear in Project knowledge, marked
with a red dot in the navigation.
Installing the software activates no project.

## Browser and phone

Use loopback directly or an SSH tunnel. Hosted access is private HTTPS with
separate browser and executor authentication. On a phone, open your private URL,
sign in, then Add to Home Screen. The PWA caches no research data.

A red dot marks an experiment that needs you (a question, an approval, a stop or a
refused command) and an accent dot an unread report; the tab title and installed app
badge count what needs you. Turn on **Executor & quota → Notifications → Notify this
device** to get a push on that device whenever an experiment enters that state; mute an
experiment from its page to silence its pushes on every device (its dots still show).
Acknowledge a stop or refusal to clear its dot; questions clear only when answered.

## Development checks

`make setup` installs locked manifests. `make check` runs Ruff, the Python suite,
frontend checks, the gateway build and types, and local D1/R2 tests; it needs no
scheduler or credentials. Run it in an isolated checkout when an owner serves this
checkout's `web/dist`, and run Python subprocess tests outside sandboxes whose NSS
isolation breaks user or SSH resolution.

Browser checks run against a temporary loopback fixture with synthetic state:

```sh
export PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/path/to/chrome   # if Playwright's default is missing
node web/scripts/research-owner-acceptance.mjs   # starts the fixture and runs research-owner-smoke.mjs
```

`autopilot-smoke.mjs`, `cancellation-smoke.mjs` and `maintenance-smoke.mjs` (the update
install flow, with the maintenance projection and command receipts mocked) run against the
same fixture:
start `uv run --locked python web/scripts/research-owner-fixture.py --root EMPTY_DIR
--port PORT`, then set `ET_UI_URL=http://127.0.0.1:PORT` and either
`ET_C4_FIXTURE_ROOT=EMPTY_DIR` (Autopilot, maintenance) or
`ET_TOKEN_FILE=EMPTY_DIR/api-token` (cancellation). All of them honour
`PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH`. Stop the fixture afterwards.

Keep generated configuration, credentials and installation records (host
discovery, deployment identities, acceptance notes, the Site identity in
`.local/installation/site.json`) under ignored `.local/`. Ignore rules do not remove
files from history: inspect staged files before pushing.
