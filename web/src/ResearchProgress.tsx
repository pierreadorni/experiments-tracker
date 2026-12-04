import { useState } from 'react';
import { Check, Clock3, LoaderCircle, X } from 'lucide-react';
import type { Experiment, Job } from './types';
import { Description } from './Description';
import { date } from './format';
import {
  duration,
  jobProgress,
  researchJobGroup,
  researchJobGroups,
  researchJobLabel,
  researchTurnStatus,
  resourceSummary,
} from './progress';
import { TensorBoard } from './TensorBoard';

const HISTORY_PREVIEW = 3;

function JobProgress({ exp, job }: { exp: Experiment; job: Job }) {
  const execution = exp.contract.execution as
    | { context?: string; poll_seconds?: number }
    | undefined;
  const pollSeconds = execution?.context === 'jean-zay' ? execution.poll_seconds || 600 : 0;
  const progress = jobProgress(job, undefined, pollSeconds);
  if (!progress)
    return job.scheduler_state === 'RUNNING' ? (
      <p className="stage-progress research-job-progress muted small">
        Progress and ETA unavailable · this job has not reported progress.
      </p>
    ) : null;
  return (
    <div className={`stage-progress research-job-progress ${progress.stale ? 'stale' : ''}`}>
      <div className="stage-progress-label">
        <span>{Math.floor(progress.percent)}% of reported work</span>
        <span>{progress.eta}</span>
      </div>
      <progress
        aria-label={`${researchJobLabel(job)} reported work`}
        value={progress.percent}
        max={100}
      />
      {progress.stale && job.progress && (
        <p className="muted small">
          Last reported {duration(Date.now() / 1000 - job.progress.reported_at)} ago. ETA uses that
          report; slower progress may take longer.
        </p>
      )}
    </div>
  );
}

function JobIcon({ job }: { job: Job }) {
  const group = researchJobGroup(job);
  return (
    <span className="stage-state" aria-hidden="true">
      {group === 'running' ? (
        <LoaderCircle className="spinner" size={18} />
      ) : group === 'queued' ? (
        <Clock3 size={17} />
      ) : group === 'done' ? (
        <Check size={17} />
      ) : (
        <X size={17} />
      )}
    </span>
  );
}

function jobTimingText(job: Job) {
  const now = Date.now() / 1000;
  const group = researchJobGroup(job);
  if (group === 'running')
    return job.started_at ? `Running ${duration(now - job.started_at)}` : 'Running';
  if (group === 'queued')
    return job.state === 'submitting' ? 'Submitting' : `Queued ${duration(now - job.created_at)}`;
  const ran =
    job.started_at && job.ended_at ? ` after ${duration(job.ended_at - job.started_at)}` : '';
  if (job.state === 'complete') return `Done${ran}`;
  if (job.state === 'cancelled') return `Cancelled${ran}`;
  return `Failed${ran}`;
}

function jobMeta(job: Job) {
  return [
    job.scheduler_state && job.scheduler_state.toLowerCase().replaceAll('_', ' '),
    job.job_id && `Slurm ${job.job_id}`,
    job.resources && resourceSummary(job.resources),
  ]
    .filter(Boolean)
    .join(' · ');
}

function ActiveJob({ exp, job }: { exp: Experiment; job: Job }) {
  const label = researchJobLabel(job);
  return (
    <li className={`research-job-item ${researchJobGroup(job)}`}>
      <div className="research-job-head">
        <JobIcon job={job} />
        <strong title={label}>{label}</strong>
        <span className="research-job-timing">{jobTimingText(job)}</span>
      </div>
      <p className="research-job-meta muted small">{jobMeta(job)}</p>
      {job.error && <p className="research-job-meta error small">{job.error}</p>}
      <JobProgress exp={exp} job={job} />
      <TensorBoard job={job} />
    </li>
  );
}

function FinishedJob({ job }: { job: Job }) {
  const label = researchJobLabel(job);
  const when = job.ended_at || job.observed_at;
  return (
    <li
      className={`research-job-item compact ${researchJobGroup(job)} ${job.state === 'cancelled' ? 'cancelled' : ''}`}
    >
      <div className="research-job-head">
        <JobIcon job={job} />
        <strong title={label}>{label}</strong>
        <span className="research-job-timing">{jobTimingText(job)}</span>
      </div>
      <p className="research-job-meta muted small">
        {[when && date(when), job.job_id && `Slurm ${job.job_id}`].filter(Boolean).join(' · ')}
      </p>
      {job.error && <p className="research-job-meta error small">{job.error}</p>}
      {job.tensorboard && (
        <details className="stage-execution-details research-job-curves">
          <summary>Curves</summary>
          <TensorBoard job={job} />
        </details>
      )}
    </li>
  );
}

function Turn({
  turn,
  number,
  headingLevel = 'h3',
  lines = 3,
}: {
  turn: NonNullable<Experiment['research_turns']>[number];
  number: number;
  headingLevel?: 'h3' | 'strong';
  lines?: number;
}) {
  const status = researchTurnStatus(turn);
  const Heading = headingLevel;
  return (
    <>
      <div className="research-turn-heading">
        <Heading className="research-turn-title">Turn {number}</Heading>
        <span className={`badge ${status.tone}`}>
          <span className="dot" />
          {status.text}
        </span>
        <small className="muted research-turn-time">
          <Clock3 size={13} aria-hidden="true" /> {date(turn.updated_at)}
        </small>
      </div>
      <Description
        text={
          turn.summary ||
          (['dispatching', 'running', 'received'].includes(turn.state)
            ? 'Research turn in progress.'
            : 'No turn summary available.')
        }
        lines={lines}
      />
      {turn.next && (
        <p className="muted research-turn-next">
          <strong>Next:</strong> {turn.next}
        </p>
      )}
    </>
  );
}

export function ResearchProgress({
  exp,
  onOpenReport,
}: {
  exp: Experiment;
  onOpenReport?: () => void;
}) {
  const [allTurns, setAllTurns] = useState(false);
  const turns = exp.research_turns || [];
  const total = Math.max(exp.research_turn_count ?? turns.length, turns.length);
  const number = (index: number) => total - turns.length + index + 1;
  const latest = turns.at(-1);
  const earlier = turns
    .slice(0, -1)
    .map((turn, index) => ({ turn, number: number(index) }))
    .reverse();
  const shownTurns = allTurns ? earlier : earlier.slice(0, HISTORY_PREVIEW);
  const checkpoint = exp.research_checkpoint;
  const report = exp.report_versions?.at(-1);
  const { active, finished, counts } = researchJobGroups(exp.jobs);
  const countItems = (
    [
      ['running', counts.running],
      ['queued', counts.queued],
      ['done', counts.done],
      ['failed', counts.failed],
    ] as const
  ).filter(([, count]) => count > 0);
  return (
    <div className="progress-view research-progress">
      <section className="panel research-now" aria-labelledby="research-now-heading">
        <div className="section-heading">
          <h2 id="research-now-heading">Now</h2>
        </div>
        {latest ? (
          <Turn turn={latest} number={total} headingLevel="strong" lines={6} />
        ) : (
          <p className="muted">The first research turn is waiting to start.</p>
        )}
        <ul className="research-job-counts" aria-label="Job counts">
          {countItems.length ? (
            countItems.map(([group, count]) => (
              <li key={group} className={`badge ${group}`}>
                <span className="dot" />
                {count} {group}
              </li>
            ))
          ) : (
            <li className="badge">No jobs submitted yet</li>
          )}
        </ul>
        <p className="research-meta-line muted small">
          {checkpoint
            ? `Checkpoint version ${checkpoint.version} · ${checkpoint.bytes.toLocaleString()} bytes · saved ${date(checkpoint.created_at)} · notebook kept private`
            : 'No checkpoint saved yet'}
          {report && (
            <>
              {' · '}
              {onOpenReport ? (
                <button type="button" className="text-button" onClick={onOpenReport}>
                  Report version {report.version} {report.state.replaceAll('_', ' ')}
                </button>
              ) : (
                `Report version ${report.version} ${report.state.replaceAll('_', ' ')}`
              )}
            </>
          )}
        </p>
      </section>
      <section className="panel" aria-labelledby="research-jobs-heading">
        <div className="section-heading">
          <h2 id="research-jobs-heading">Jobs</h2>
          <span className="muted">{exp.jobs.length} total</span>
        </div>
        {!exp.jobs.length ? (
          <p className="muted">No jobs submitted.</p>
        ) : (
          <>
            {active.length ? (
              <ol className="research-job-list" aria-label="Running and queued jobs">
                {active.map((job) => (
                  <ActiveJob key={job.intent_id} exp={exp} job={job} />
                ))}
              </ol>
            ) : (
              <p className="muted">No jobs are running or queued.</p>
            )}
            {finished.length > 0 && (
              <details className="research-finished">
                <summary>
                  Finished jobs · {counts.done} done
                  {counts.failed > 0 && (
                    <span className="error"> · {counts.failed} failed or cancelled</span>
                  )}
                </summary>
                <ol className="research-job-list" aria-label="Finished jobs">
                  {finished.map((job) => (
                    <FinishedJob key={job.intent_id} job={job} />
                  ))}
                </ol>
              </details>
            )}
          </>
        )}
      </section>
      {earlier.length > 0 && (
        <section className="panel" aria-labelledby="research-history-heading">
          <div className="section-heading">
            <h2 id="research-history-heading">History</h2>
            <span className="muted">
              {total} {total === 1 ? 'turn' : 'turns'}
            </span>
          </div>
          <ol className="research-turns" aria-label="Earlier turns, newest first">
            {shownTurns.map(({ turn, number }) => (
              <li key={turn.id}>
                <Turn turn={turn} number={number} />
              </li>
            ))}
          </ol>
          {allTurns && total > turns.length && (
            <p className="muted small">
              Showing the latest {turns.length} of {total} turns.
            </p>
          )}
          {earlier.length > HISTORY_PREVIEW && (
            <button
              type="button"
              className="text-button research-history-toggle"
              aria-expanded={allTurns}
              onClick={() => setAllTurns(!allTurns)}
            >
              {allTurns
                ? 'Show fewer turns'
                : `Show ${earlier.length - HISTORY_PREVIEW} older turns`}
            </button>
          )}
        </section>
      )}
    </div>
  );
}
