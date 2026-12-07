import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Download, Pause, Play, Square, FileText, ChevronDown } from 'lucide-react';
import { RequestError } from './api';
import { leadId } from './lead';
import {
  getProjection,
  onRejection,
  projectKey,
  send as sendCommand,
  usePendingCommands,
} from './relay';
import { Spinner } from './Spinner';
import type { Status } from './types';

// One saved or in-flight command, named so the control that sent it can show its progress.
const actionOf = (kind: string, fields: Record<string, unknown> = {}) =>
  kind === 'control' ? `control:${fields.experiment_id}:${fields.control}` : kind;
const controlVerb: Record<string, [string, string]> = {
  resume: ['Resume', 'Resuming…'],
  defer: ['Defer', 'Deferring…'],
  steer: ['Steer', 'Sending…'],
  abandon: ['Cancel…', 'Cancelling…'],
};

type Policy = {
  schema_version: 1;
  subject: string;
  scope: string;
  instructions: string;
  exclusions: string;
  prerequisites: string;
  publication_goal: string;
  venue: string;
  guideline_links: string[];
  paper_format: string;
  start_at: number;
  handoff_at: number;
  submission_at: number;
  timezone: string;
  phase_percent: number[];
  borrowing_percent: number;
  protected_writing_seconds: number;
  weekly_gpu_hours: number;
  anchor_at: number;
  max_open_experiments: number;
  five_hour_reserve: number;
  weekly_reserve: number;
  model: string | null;
  reasoning_effort: string | null;
  may_abandon: boolean;
  weekly_report_at: number | null;
  notifications: boolean;
};
type Run = {
  id: string;
  revision: number;
  status: string;
  phase: string;
  foundation: string;
  hold_reason: string | null;
  central_argument: string | null;
  uncertainty: string | null;
  handoff: string | null;
};
type View = {
  available: boolean;
  run: Run | null;
  policy?: Policy;
  observed_at?: number;
  calendar?: {
    phase: string;
    week: number;
    weeks_remaining: number;
    boundaries: Record<string, number>;
  };
  budget?: {
    cap_seconds: number;
    consumed_seconds: number;
    reserved_seconds: number;
    available_seconds: number;
    unknown_seconds: number;
    reset_at: number;
    anomalies: { intent_id: string; reason: string }[];
  };
  documents?: { name: string; version: number }[];
  files?: { id: string; name: string; created_at: number }[];
  downloads?: {
    blob_id: string;
    kind: 'document' | 'file' | 'handoff';
    name: string;
    version?: number;
    size: number;
    sha256: string | null;
    media_type: string;
    available: boolean;
  }[];
  experiments?: {
    experiment_id: string;
    phase: string;
    deferred: number;
    // Members of retired runs carry a backlog item and rationale; new runs leave them empty.
    backlog_id?: string | null;
    rationale?: string | null;
    defer_reason?: string | null;
    hold_reason?: string | null;
  }[];
  notices?: { id: string; kind: string; text: string; resolved_at: number | null }[];
  decisions?: {
    id: string;
    author: string;
    created_at: number;
    document?: { name?: string; arguments?: { rationale?: string; reason?: string } };
  }[];
  messages?: { seq: number; kind: string; document: string }[];
  responses?: { id: string; cursor: number; result: string; created_at: number }[];
  stage_holds?: { experiment_id: string; stage_id: string; reason: string; detail: string }[];
  backlog?: {
    id: string;
    document: {
      question?: string;
      stop_condition?: string;
      review_at?: number;
      priority?: number;
      status?: string;
    };
  }[];
};
const label = (value: string) =>
  value === 'autopilot_researcher_input' ? 'Waiting for your reply' : value.replaceAll('_', ' ');
const saved = (text: string | null | undefined): Record<string, unknown> => {
  try {
    const value = JSON.parse(text || '');
    return value && typeof value === 'object' ? value : {};
  } catch {
    return {};
  }
};
const hours = (seconds: number) =>
  new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 }).format(seconds / 3600);
const date = (seconds: number, zone?: string) => {
  try {
    return new Date(seconds * 1000).toLocaleString(undefined, { timeZone: zone });
  } catch {
    return new Date(seconds * 1000).toLocaleString() + ' · Check display timezone';
  }
};
const localDate = (seconds: number) => {
  const d = new Date(seconds * 1000);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
};
const starter = (): Policy => {
  const now = Math.floor(Date.now() / 1000);
  return {
    schema_version: 1,
    subject: '',
    scope: '',
    instructions: '',
    exclusions: '',
    prerequisites: '',
    publication_goal: '',
    venue: '',
    guideline_links: [],
    paper_format: 'LaTeX',
    start_at: now,
    handoff_at: 0,
    submission_at: 0,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    phase_percent: [1, 59, 30, 10],
    borrowing_percent: 5,
    protected_writing_seconds: 0,
    weekly_gpu_hours: 100,
    anchor_at: now,
    max_open_experiments: 2,
    five_hour_reserve: 50,
    weekly_reserve: 25,
    model: null,
    reasoning_effort: null,
    may_abandon: true,
    weekly_report_at: null,
    notifications: true,
  };
};

export function Autopilot({
  projectId,
  status,
  open,
  onActive,
}: {
  projectId: string;
  status: Status | null;
  open: (id: string) => void;
  onActive?: (active: boolean) => void;
}) {
  const download = (kind: string, name?: string) =>
    view?.downloads?.find((d) => d.kind === kind && (name === undefined || d.name === name));
  const key = projectKey('autopilot', projectId);
  const load = async (): Promise<View> => {
    try {
      return (await getProjection<View>(key)).document;
    } catch (e) {
      // Nothing is published for a project without a run.
      if (e instanceof RequestError && e.status === 404)
        return { available: true, run: null } as View;
      throw e;
    }
  };
  const [view, setView] = useState<View | null>(null),
    [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false),
    [draft, setDraft] = useState<Policy>(starter);
  const [reserveDraft, setReserveDraft] = useState<{
    five_hour_reserve: number;
    weekly_reserve: number;
  } | null>(null);
  const [review, setReview] = useState(false),
    [busy, setBusy] = useState(false),
    [notice, setNotice] = useState('');
  const [text, setText] = useState(''),
    [answerText, setAnswerText] = useState('');
  const [control, setControl] = useState<{ eid: string; operation: string } | null>(null);
  // The action being sent now, and refusals shown beside the control that caused them.
  const [sending, setSending] = useState<string | null>(null);
  const [refusals, setRefusals] = useState<Record<string, string>>({});
  const controlForm = useRef<HTMLFormElement>(null);
  const [doc, setDoc] = useState<{ name: string; version: number; content: string } | null>(null);
  const refresh = async () => setView(await load());
  useEffect(() => {
    let active = true;
    const poll = async () => {
      try {
        const result = await load();
        if (active) {
          setView(result);
          setError(null);
        }
      } catch (e) {
        if (active && status?.autopilot?.available)
          setError(e instanceof Error ? e.message : 'Unable to load Autopilot');
      }
    };
    void poll();
    const timer = setInterval(() => void poll(), 5000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [key, status?.autopilot?.available]);
  useEffect(() => {
    onActive?.(!!view?.run && !['draft', 'stopped', 'completed'].includes(view.run.status));
  }, [view?.run?.status, onActive]);
  const run = view?.run,
    policy = view?.policy,
    budget = view?.budget;
  useEffect(() => {
    if (
      reserveDraft &&
      policy &&
      reserveDraft.five_hour_reserve === policy.five_hour_reserve &&
      reserveDraft.weekly_reserve === policy.weekly_reserve
    )
      setReserveDraft(null);
  }, [policy, reserveDraft]);
  const capable = !!status?.autopilot?.available && view?.available !== false;
  const target = projectKey('autopilot', projectId);
  const pending = usePendingCommands().filter((c) => c.target === target);
  const working = (action: string) =>
    sending === action ||
    pending.some((c) => c.payload && actionOf(String(c.payload.kind), c.payload) === action);
  const where = (fields: Record<string, unknown> = {}) =>
    fields.experiment_id ? String(fields.experiment_id) : 'run';
  useEffect(
    () =>
      onRejection((receipt) => {
        if (receipt.target !== target) return;
        const reason = receipt.error || 'The executor refused this command.';
        setRefusals((r) => ({ ...r, [where(receipt.payload)]: reason }));
        setNotice('');
      }),
    [target],
  );
  useEffect(() => {
    // The form opens below the tapped row; bring it into view and focus it, on phones too.
    if (!control) return;
    controlForm.current?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    controlForm.current?.querySelector('textarea')?.focus({ preventScroll: true });
  }, [control]);
  const attention = (view?.notices || []).filter((n) => !n.resolved_at);
  const send = async (kind: string, fields: Record<string, unknown> = {}) => {
    setBusy(true);
    setSending(actionOf(kind, fields));
    setError(null);
    setRefusals((r) => {
      const { [where(fields)]: _, ...rest } = r; // eslint-disable-line @typescript-eslint/no-unused-vars
      return rest;
    });
    try {
      const result = await sendCommand('autopilot', target, {
        kind,
        expected_revision: run?.revision || 0,
        ...fields,
      });
      // A row control shows its own progress; the panel notice covers run-wide commands.
      if (kind !== 'control')
        setNotice(
          result.state === 'applied'
            ? 'Applied by executor.'
            : 'Received; waiting for executor to apply.',
        );
      await refresh();
      if (['message', 'answer', 'control'].includes(kind))
        setText((current) => (current === fields.text ? '' : current));
      if (kind === 'answer') setAnswerText('');
      setControl(null);
      if (kind === 'configure' || kind === 'revise') {
        setEditing(false);
        setReview(false);
      }
    } catch (e) {
      const reason = e instanceof Error ? e.message : 'Command failed; refresh before retrying';
      if (fields.experiment_id) setRefusals((r) => ({ ...r, [where(fields)]: reason }));
      else setError(reason);
    } finally {
      setBusy(false);
      setSending(null);
    }
  };
  const controlFormFor = (eid: string) => {
    if (!control || control.eid !== eid) return null;
    const operation = control.operation;
    const fields =
      operation === 'stop' ? {} : { experiment_id: eid, control: operation, text: text.trim() };
    const action = actionOf(operation === 'stop' ? 'stop' : 'control', fields);
    // Only resuming needs no explanation; the executor still records one.
    const optional = operation === 'resume';
    const title =
      operation === 'abandon'
        ? 'Cancel this experiment'
        : operation === 'stop'
          ? 'Stop Autopilot'
          : operation === 'steer'
            ? 'Steer this experiment'
            : `${operation === 'resume' ? 'Resume' : 'Defer'} this experiment`;
    const help =
      operation === 'abandon'
        ? 'Stops pending work and requests cancellation of its submitted jobs and active turns. Available results remain; confirmation may wait for remote accounting.'
        : operation === 'stop'
          ? 'Holds all new Autopilot work. Submitted jobs keep running.'
          : operation === 'steer'
            ? 'Autopilot reads this before the experiment’s next research turn.'
            : 'Submitted jobs keep running. Researcher pause controls remain separate.';
    const submit = working(action) ? (
      <>
        <Spinner />
        {operation === 'stop' ? 'Stopping…' : controlVerb[operation]?.[1]}
      </>
    ) : operation === 'abandon' ? (
      'Confirm cancellation'
    ) : operation === 'steer' ? (
      'Send steering'
    ) : (
      `Confirm ${operation}`
    );
    return (
      <form
        ref={controlForm}
        className="autopilot-control"
        aria-label={title}
        onSubmit={(e) => {
          e.preventDefault();
          void send(
            operation === 'stop' ? 'stop' : 'control',
            operation === 'stop'
              ? {}
              : {
                  ...fields,
                  text: fields.text || (optional ? 'Resumed by the researcher' : ''),
                },
          );
        }}
      >
        <h4>{title}</h4>
        <p className="muted small">{help}</p>
        {operation !== 'stop' && (
          <label>
            {operation === 'steer' ? 'Guidance' : optional ? 'Reason (optional)' : 'Reason'}
            <textarea
              required={!optional}
              rows={2}
              value={text}
              onChange={(e) => setText(e.target.value)}
            />
          </label>
        )}
        <div className="autopilot-control-actions">
          <button
            type="button"
            className="secondary"
            disabled={working(action)}
            onClick={() => setControl(null)}
          >
            Back
          </button>
          <button
            className="primary"
            disabled={
              busy || pending.length > 0 || (!optional && operation !== 'stop' && !text.trim())
            }
          >
            {submit}
          </button>
        </div>
      </form>
    );
  };
  const refusal = (key: string) =>
    refusals[key] ? (
      <p role="alert" className="autopilot-refusal">
        {refusals[key]}
      </p>
    ) : null;
  const runButton = (
    kind: string,
    idle: string,
    busyLabel: string,
    icon: ReactNode,
    className = 'secondary',
  ) => (
    <button
      className={className}
      disabled={busy || pending.length > 0}
      aria-busy={working(kind) || undefined}
      onClick={() => void send(kind)}
    >
      {working(kind) ? <Spinner /> : icon}
      {working(kind) ? busyLabel : idle}
    </button>
  );
  const field = <K extends keyof Policy>(key: K, value: Policy[K]) =>
    setDraft((p) => ({ ...p, [key]: value }));
  const waiting = (reason: string) =>
    reason === 'autopilot_weekly_gpu_limit'
      ? 'Waiting for autopilot limit reset'
      : reason === 'autopilot_job_exceeds_weekly_cap'
        ? 'Job exceeds weekly allowance; change allocation or review cap'
        : label(reason);
  return (
    <section className="autopilot" aria-labelledby="autopilot-heading">
      <div className="autopilot-heading">
        <div>
          <h2 id="autopilot-heading">Research Autopilot</h2>
          <p className="muted">
            A bounded research project led by one Autopilot experiment, from first review to paper
            handoff.
          </p>
        </div>
        {capable && !editing && (
          <button
            className={run ? 'secondary' : 'primary'}
            onClick={() => {
              setDraft(policy || starter());
              setEditing(true);
            }}
          >
            {run ? 'Review policy' : 'Set up Autopilot'}
          </button>
        )}
      </div>
      {!capable && (
        <p className="notice">
          Install the prepared Autopilot executor update to enable project setup. Existing
          experiments and read-only project chat remain available.
        </p>
      )}
      {error && (
        <p role="alert" className="notice warning">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="muted">
          {notice}
        </p>
      )}
      {pending.length > 0 && (
        <p role="status" className="notice">
          {pending.length} command{pending.length > 1 ? 's' : ''} received; waiting for executor.
          Saved project state below has not changed yet.
        </p>
      )}
      {view?.observed_at && (
        <p className="muted small">
          Last observed {date(view.observed_at)}
          {Date.now() / 1000 - view.observed_at > 120 ? ' · Executor observation is old' : ''}
        </p>
      )}
      {editing && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            setReview(true);
          }}
          className="autopilot-setup"
        >
          <h3>{run?.status === 'draft' || !run ? 'Project setup' : 'Policy revision'}</h3>
          <label>
            Research subject
            <input
              required
              value={draft.subject}
              onChange={(e) => field('subject', e.target.value)}
            />
          </label>
          <label>
            Scope and central question
            <textarea
              required
              rows={3}
              value={draft.scope}
              onChange={(e) => field('scope', e.target.value)}
            />
          </label>
          <div className="autopilot-fields">
            <label>
              Publication goal
              <input
                required
                value={draft.publication_goal}
                onChange={(e) => field('publication_goal', e.target.value)}
              />
            </label>
            <label>
              Venue and year
              <input
                required
                value={draft.venue}
                onChange={(e) => field('venue', e.target.value)}
              />
            </label>
          </div>
          <label>
            Authoritative guideline links (one per line)
            <textarea
              value={draft.guideline_links.join('\n')}
              onChange={(e) => field('guideline_links', e.target.value.split('\n').filter(Boolean))}
            />
          </label>
          <div className="autopilot-fields">
            {(['start_at', 'handoff_at', 'submission_at'] as const).map((key) => (
              <label key={key}>
                {key === 'start_at'
                  ? 'Start'
                  : key === 'handoff_at'
                    ? 'Researcher handoff'
                    : 'Submission deadline'}
                <input
                  required
                  type="datetime-local"
                  value={draft[key] ? localDate(draft[key]) : ''}
                  onChange={(e) => field(key, new Date(e.target.value).getTime() / 1000)}
                />
              </label>
            ))}
          </div>
          <p className="muted">
            Dates entered in your browser timezone. Review buffer:{' '}
            {draft.submission_at > draft.handoff_at && draft.handoff_at
              ? ((draft.submission_at - draft.handoff_at) / 86400).toFixed(1) + ' days'
              : 'set both deadlines'}
            . Pauses and usage holds keep these dates.
          </p>
          <div className="autopilot-fields">
            <label>
              Maximum GPU-hours per week
              <input
                required
                type="number"
                min="0"
                step="any"
                value={draft.weekly_gpu_hours}
                onChange={(e) => field('weekly_gpu_hours', Number(e.target.value))}
              />
            </label>
            <label>
              Open experiments
              <input
                type="number"
                min="1"
                max="20"
                value={draft.max_open_experiments}
                onChange={(e) => field('max_open_experiments', Number(e.target.value))}
              />
            </label>
          </div>
          <div className="autopilot-fields">
            <label>
              Five-hour remaining reserve (%)
              <input
                type="number"
                min="0"
                max="90"
                value={draft.five_hour_reserve}
                onChange={(e) => field('five_hour_reserve', Number(e.target.value))}
              />
            </label>
            <label>
              Weekly remaining reserve (%)
              <input
                type="number"
                min="0"
                max="90"
                value={draft.weekly_reserve}
                onChange={(e) => field('weekly_reserve', Number(e.target.value))}
              />
            </label>
          </div>
          <p className="muted">
            Subscription usage is shared with your other work. Stricter owner reserves and resource
            limits also apply. Each job reserves its complete requested GPU allocation; one
            experiment can span multiple weeks.
          </p>
          <details>
            <summary>
              Research guidance and schedule <ChevronDown size={14} />
            </summary>
            {(['instructions', 'exclusions', 'prerequisites', 'paper_format'] as const).map(
              (key) => (
                <label key={key}>
                  {label(key)}
                  <textarea
                    rows={2}
                    value={draft[key]}
                    onChange={(e) => field(key, e.target.value)}
                  />
                </label>
              ),
            )}
            <div className="autopilot-fields">
              {['Foundation', 'Main argument', 'Ablations', 'Writing'].map((name, index) => (
                <label key={name}>
                  {name} (%)
                  <input
                    type="number"
                    min="0.01"
                    step="any"
                    value={draft.phase_percent[index]}
                    onChange={(e) =>
                      field(
                        'phase_percent',
                        draft.phase_percent.map((v, i) =>
                          i === index ? Number(e.target.value) : v,
                        ),
                      )
                    }
                  />
                </label>
              ))}
            </div>
            <div className="autopilot-fields">
              <label>
                Protected writing time (days)
                <input
                  type="number"
                  min="0"
                  step="any"
                  value={draft.protected_writing_seconds / 86400}
                  onChange={(e) =>
                    field('protected_writing_seconds', Math.round(Number(e.target.value) * 86400))
                  }
                />
              </label>
            </div>
            <label>
              Allowance week anchor
              <input
                required
                type="datetime-local"
                disabled={!!run && run.status !== 'draft'}
                value={localDate(draft.anchor_at)}
                onChange={(e) => field('anchor_at', new Date(e.target.value).getTime() / 1000)}
              />
            </label>
            <label>
              Display timezone
              <input
                required
                value={draft.timezone}
                onChange={(e) => field('timezone', e.target.value)}
              />
            </label>
            <label>
              Model
              <select
                value={draft.model || ''}
                onChange={(e) => field('model', e.target.value || null)}
              >
                <option value="">Executor default</option>
                {status?.models?.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Reasoning effort
              <select
                value={draft.reasoning_effort || ''}
                onChange={(e) => field('reasoning_effort', e.target.value || null)}
              >
                <option value="">Model default</option>
                {(
                  status?.models?.find((m) => m.id === (draft.model || status.default_model))
                    ?.reasoning_efforts || []
                ).map((v) => (
                  <option key={v}>{v}</option>
                ))}
              </select>
            </label>
            <label className="autopilot-check">
              <input
                type="checkbox"
                checked={draft.notifications}
                onChange={(e) => field('notifications', e.target.checked)}
              />
              Send attention and handoff push notices to devices following linked experiments
            </label>
            <label className="autopilot-check">
              <input
                type="checkbox"
                checked={draft.may_abandon}
                onChange={(e) => field('may_abandon', e.target.checked)}
              />
              Allow cancellation of Autopilot's own experiments
            </label>
          </details>
          {review && (
            <div className="autopilot-control" role="group" aria-label="Review the saved authority">
              <h4>Review the saved authority</h4>
              <p>
                {draft.subject}: {draft.phase_percent.join(' / ')}% phase shares,{' '}
                {draft.weekly_gpu_hours} GPU-hours per fixed seven-day window, at most{' '}
                {draft.max_open_experiments} open experiments. Handoff{' '}
                {draft.handoff_at ? date(draft.handoff_at, draft.timezone) : 'required'}.
              </p>
              <p>
                Autopilot may create and approve experiments inside this scope
                {draft.may_abandon ? ', and cancel its own linked experiments' : ''}. It cannot
                enlarge these limits or submit a paper. Saving a draft starts no model work or
                compute.
              </p>
              <div className="autopilot-control-actions">
                <button
                  type="button"
                  className="primary"
                  disabled={busy || pending.length > 0}
                  onClick={() =>
                    void send(run && run.status !== 'draft' ? 'revise' : 'configure', {
                      policy: draft,
                    })
                  }
                >
                  {busy && <Spinner />}
                  {busy
                    ? 'Saving…'
                    : run && run.status !== 'draft'
                      ? 'Save policy revision'
                      : 'Save draft'}
                </button>
              </div>
            </div>
          )}
          <div className="autopilot-actions">
            <button
              className="secondary"
              type="button"
              onClick={() => {
                setEditing(false);
                setReview(false);
              }}
            >
              Close
            </button>
            {!review && (
              <button className="primary" type="submit">
                Review policy
              </button>
            )}
          </div>
        </form>
      )}
      {run && policy && !editing && (
        <>
          <div className="autopilot-state">
            <strong>
              {label(run.status)} · {label(view?.calendar?.phase || run.phase)}
              {run.hold_reason === 'autopilot_researcher_input' && ' · Waiting for your reply'}
            </strong>
            <span>
              Week {(view?.calendar?.week || 0).toFixed(2)} ·{' '}
              {(view?.calendar?.weeks_remaining || 0).toFixed(2)} weeks remaining
            </span>
          </div>
          <section aria-labelledby="autopilot-policy-heading">
            <h3 id="autopilot-policy-heading">Saved policy</h3>
            <dl className="autopilot-ledger">
              <div>
                <dt>Subject</dt>
                <dd>{policy.subject}</dd>
              </div>
              <div>
                <dt>Goal</dt>
                <dd>
                  {policy.publication_goal} · {policy.venue}
                </dd>
              </div>
              <div>
                <dt>Handoff</dt>
                <dd>{date(policy.handoff_at, policy.timezone)}</dd>
              </div>
              <div>
                <dt>Submission</dt>
                <dd>{date(policy.submission_at, policy.timezone)}</dd>
              </div>
              <div>
                <dt>Allowance</dt>
                <dd>{policy.weekly_gpu_hours} GPU-h per week</dd>
              </div>
              <div>
                <dt>Open experiments</dt>
                <dd>{policy.max_open_experiments}</dd>
              </div>
            </dl>
            {run.status !== 'draft' && (
              <p>
                <button className="text-button" onClick={() => open(leadId(run.id))}>
                  Open the Autopilot lead experiment
                </button>
                <span className="muted small"> · its research turns, questions and reports</span>
              </p>
            )}
          </section>
          <div className="autopilot-actions">
            {run.status === 'draft' && !review && (
              <button
                className="primary"
                disabled={busy || pending.length > 0}
                onClick={() => setReview(true)}
              >
                Review activation
              </button>
            )}
            {run.status === 'draft' && review && (
              <div className="autopilot-control" role="group" aria-label="Activate Autopilot">
                <h4>Activate Autopilot</h4>
                <p>
                  Authorize autonomous research within <strong>{policy.scope}</strong>, up to{' '}
                  {policy.weekly_gpu_hours} GPU-hours/week and {policy.max_open_experiments} open
                  experiments, until {date(policy.handoff_at, policy.timezone)}. Plans are approved
                  by Autopilot within this envelope. Fresh subscription permission and verified
                  cluster accounting are still required.
                </p>
                <div className="autopilot-control-actions">
                  <button className="secondary" onClick={() => setReview(false)}>
                    Keep draft
                  </button>
                  {runButton('activate', 'Activate Autopilot', 'Activating…', null, 'primary')}
                </div>
              </div>
            )}
            {run.status === 'active' &&
              runButton('pause', 'Pause Autopilot', 'Pausing…', <Pause size={15} />)}
            {run.status === 'paused' &&
              runButton('resume', 'Resume Autopilot', 'Resuming…', <Play size={15} />, 'primary')}
            {['active', 'paused', 'handoff_ready', 'handoff_incomplete'].includes(run.status) && (
              <button
                className="secondary"
                disabled={busy || pending.length > 0}
                aria-expanded={control?.operation === 'stop'}
                onClick={() => {
                  setControl({ eid: '', operation: 'stop' });
                  setText('');
                }}
              >
                {working('stop') ? <Spinner /> : <Square size={15} />}
                {working('stop') ? 'Stopping…' : 'Stop Autopilot…'}
              </button>
            )}
            {['handoff_ready', 'handoff_incomplete'].includes(run.status) &&
              runButton('complete', 'Mark researcher review complete', 'Saving…', null)}
          </div>
          {controlFormFor('')}
          {refusal('run')}
          {['active', 'paused', 'stopped', 'handoff_ready', 'handoff_incomplete'].includes(
            run.status,
          ) && (
            <p className="muted small autopilot-action-note">
              Pause and stop hold new work. Already submitted queued and running jobs continue and
              may finish after handoff. Explicit cancellation uses the experiment's existing
              cancellation flow.
            </p>
          )}
          {run.hold_reason && run.hold_reason !== 'autopilot_researcher_input' && (
            <p className="notice warning">{label(run.hold_reason)}</p>
          )}
          {run.hold_reason === 'autopilot_researcher_input' && attention.length === 0 && (
            <p className="notice warning">
              Waiting for your reply. The question appears here once the executor publishes it.
            </p>
          )}
          {attention.length > 0 && (
            <section className="autopilot-attention" aria-labelledby="autopilot-attention-heading">
              <h3 id="autopilot-attention-heading">Needs your attention</h3>
              {attention.map((n) =>
                n.kind === 'researcher_input' ? (
                  <form
                    key={n.id}
                    className="autopilot-question"
                    onSubmit={(e) => {
                      e.preventDefault();
                      void send('answer', { text: answerText, input_id: n.id });
                    }}
                  >
                    <p>{n.text}</p>
                    <label>
                      Your answer
                      <textarea
                        required
                        rows={3}
                        value={answerText}
                        onChange={(e) => setAnswerText(e.target.value)}
                      />
                    </label>
                    <button
                      className="primary"
                      disabled={busy || pending.length > 0 || !answerText.trim()}
                    >
                      {working('answer') && <Spinner />}
                      {working('answer') ? 'Sending…' : 'Send answer'}
                    </button>
                  </form>
                ) : (
                  <p key={n.id} className="autopilot-question">
                    {n.text}
                  </p>
                ),
              )}
            </section>
          )}
          {run.central_argument && <p className="autopilot-run-summary">{run.central_argument}</p>}
          {run.uncertainty && (
            <p className="autopilot-run-summary">
              <strong>Still uncertain:</strong> {run.uncertainty}
            </p>
          )}
          <ol className="autopilot-phases">
            {Object.entries(view?.calendar?.boundaries || {}).map(([phase, at]) => (
              <li key={phase} aria-current={phase === view?.calendar?.phase ? 'step' : undefined}>
                <strong>{label(phase)}</strong>
                <span>through {date(at, policy.timezone)}</span>
              </li>
            ))}
          </ol>
          {!['stopped', 'completed'].includes(run.status) && (
            <section aria-labelledby="autopilot-reserve-heading">
              <h3 id="autopilot-reserve-heading">Subscription reserve</h3>
              <p className="muted small">
                Autopilot uses the stricter of these reserves and your owner reserves. Changes apply
                to future agent turns; submitted jobs continue.
              </p>
              <div className="quota">
                {(
                  [
                    { key: '300', label: 'Five-hour window', field: 'five_hour_reserve' },
                    { key: '10080', label: 'Weekly window', field: 'weekly_reserve' },
                  ] as const
                ).map(({ key, label, field }) => {
                  const reserve = reserveDraft?.[field] ?? policy[field];
                  const remaining = status?.quota.remaining[key];
                  return (
                    <div key={key}>
                      <div className="quota-label">
                        <span>{label}</span>
                        <strong>
                          {remaining === undefined
                            ? 'Unknown'
                            : `${remaining.toFixed(0)}% remaining`}
                        </strong>
                      </div>
                      <div className="quota-track">
                        <progress
                          value={remaining ?? 0}
                          max={100}
                          aria-label={`${label} remaining`}
                        />
                        <input
                          type="range"
                          min="0"
                          max="90"
                          step="1"
                          value={reserve}
                          disabled={busy || pending.length > 0}
                          aria-label={`${label} Autopilot subscription reserve`}
                          aria-valuetext={`${reserve}% reserve`}
                          onChange={(event) =>
                            setReserveDraft({
                              five_hour_reserve:
                                reserveDraft?.five_hour_reserve ?? policy.five_hour_reserve,
                              weekly_reserve: reserveDraft?.weekly_reserve ?? policy.weekly_reserve,
                              [field]: Number(event.target.value),
                            })
                          }
                        />
                      </div>
                      <small>
                        {reserve}% reserve · resume above {Math.min(100, reserve + 5)}%
                      </small>
                    </div>
                  );
                })}
                {reserveDraft && (
                  <div className="quota-actions">
                    <button
                      className="primary"
                      disabled={busy || pending.length > 0}
                      onClick={() =>
                        void send(run.status === 'draft' ? 'configure' : 'revise', {
                          policy: { ...policy, ...reserveDraft },
                        })
                      }
                    >
                      {working('revise') || working('configure') ? <Spinner /> : null}
                      {working('revise') || working('configure') ? 'Saving…' : 'Save reserve'}
                    </button>
                    <button
                      disabled={busy || pending.length > 0}
                      onClick={() => setReserveDraft(null)}
                    >
                      Reset
                    </button>
                  </div>
                )}
              </div>
            </section>
          )}
          {budget && (
            <section aria-labelledby="allowance-heading">
              <h3 id="allowance-heading">This week's allowance</h3>
              <dl className="autopilot-ledger">
                <div>
                  <dt>Maximum</dt>
                  <dd>{hours(budget.cap_seconds)} GPU-h</dd>
                </div>
                <div>
                  <dt>Consumed</dt>
                  <dd>{hours(budget.consumed_seconds)} GPU-h</dd>
                </div>
                <div>
                  <dt>Reserved</dt>
                  <dd>{hours(budget.reserved_seconds)} GPU-h</dd>
                </div>
                <div>
                  <dt>Available</dt>
                  <dd>{hours(budget.available_seconds)} GPU-h</dd>
                </div>
              </dl>
              <p className="muted">
                Resets {date(budget.reset_at, policy.timezone)}. Outstanding allocations carry
                across resets. Unknown accounting: {hours(budget.unknown_seconds)} GPU-h.
              </p>
              {budget.anomalies.map((a) => (
                <p className="notice warning" key={a.intent_id}>
                  {a.reason}
                </p>
              ))}
            </section>
          )}
          {(view?.stage_holds?.length || 0) > 0 && (
            <section>
              <h3>Held stages</h3>
              {view?.stage_holds?.map((s) => (
                <p key={s.experiment_id + s.stage_id}>
                  <button className="text-button" onClick={() => open(s.experiment_id)}>
                    {s.stage_id}
                  </button>{' '}
                  · {waiting(s.reason)}
                </p>
              ))}
            </section>
          )}
          {(view?.experiments?.length || 0) > 0 && (
            <section>
              <h3>Linked experiments</h3>
              <ul className="autopilot-experiments">
                {view?.experiments?.map((e) => (
                  <li key={e.experiment_id}>
                    <button className="text-button" onClick={() => open(e.experiment_id)}>
                      {e.experiment_id.slice(0, 8)}
                    </button>
                    <span>
                      {e.hold_reason === 'cancellation_pending'
                        ? 'Cancellation requested; awaiting confirmation'
                        : e.hold_reason === 'cancellation_unconfirmed'
                          ? 'Cancellation unconfirmed'
                          : label(e.phase)}
                      {e.deferred ? ' · deferred' : ''}
                      {e.rationale ? ` · ${e.rationale}` : ''}
                    </span>
                    {!['complete', 'cancelled'].includes(e.phase) &&
                      (() => {
                        const inFlight = ['resume', 'defer', 'steer', 'abandon'].find((op) =>
                          working(
                            actionOf('control', { experiment_id: e.experiment_id, control: op }),
                          ),
                        );
                        const toggle = e.deferred ? 'resume' : 'defer';
                        const choose = (operation: string) => {
                          setControl(
                            control?.eid === e.experiment_id && control.operation === operation
                              ? null
                              : { eid: e.experiment_id, operation },
                          );
                          setText('');
                        };
                        return inFlight && control?.eid !== e.experiment_id ? (
                          <span className="autopilot-row-status" role="status">
                            <Spinner />
                            {controlVerb[inFlight][1]} waiting for the executor
                          </span>
                        ) : (
                          <div>
                            {[toggle, 'steer', 'abandon'].map((operation) => (
                              <button
                                key={operation}
                                className="secondary"
                                disabled={busy || pending.length > 0}
                                aria-expanded={
                                  control?.eid === e.experiment_id &&
                                  control.operation === operation
                                }
                                onClick={() => choose(operation)}
                              >
                                {controlVerb[operation][0]}
                              </button>
                            ))}
                          </div>
                        );
                      })()}
                    {controlFormFor(e.experiment_id)}
                    {refusal(e.experiment_id)}
                  </li>
                ))}
              </ul>
            </section>
          )}
          {!!(view?.documents?.length || view?.downloads?.length) && (
            <section>
              <h3>Saved documents and files</h3>
              <ul className="autopilot-documents">
                {view?.documents?.map((d) => {
                  const file = download('document', d.name);
                  return (
                    <li key={d.name}>
                      <FileText size={16} />
                      <button
                        className="text-button"
                        disabled={!file?.available}
                        title={file?.available ? undefined : 'Document is not available'}
                        onClick={async () => {
                          try {
                            const response = await fetch(`/api/blobs/${file?.blob_id}`, {
                              credentials: 'same-origin',
                            });
                            if (!response.ok) throw new Error('Document is not available');
                            setDoc({ ...d, content: await response.text() });
                          } catch (e) {
                            setError(String(e));
                          }
                        }}
                      >
                        {label(d.name)} · v{d.version}
                      </button>
                      {file?.available && (
                        <a
                          href={`/api/blobs/${file.blob_id}`}
                          download={d.name}
                          aria-label={`Download ${d.name}`}
                        >
                          <Download size={15} />
                        </a>
                      )}
                    </li>
                  );
                })}
              </ul>
              {doc && (
                <details open>
                  <summary>
                    {doc.name} · v{doc.version}
                  </summary>
                  <pre className="autopilot-document">{doc.content}</pre>
                  <button className="secondary" onClick={() => setDoc(null)}>
                    Close document
                  </button>
                </details>
              )}
              {(() => {
                const paper = download('file');
                return paper?.available ? (
                  <a
                    className="secondary"
                    href={`/api/blobs/${paper.blob_id}`}
                    download="paper.pdf"
                  >
                    <Download size={16} />
                    Download saved paper
                  </a>
                ) : paper ? (
                  <p className="muted">The saved paper is unavailable for download.</p>
                ) : null;
              })()}
              {download('handoff')?.available && (
                <a
                  className="secondary"
                  href={`/api/blobs/${download('handoff')?.blob_id}`}
                  download="autopilot-handoff.zip"
                >
                  <Download size={16} />
                  Download current handoff
                </a>
              )}
              {run.handoff && (
                <p className="notice">
                  {run.status === 'handoff_ready'
                    ? 'Controller reports a review-ready draft.'
                    : 'Handoff includes known gaps and missing deliverables.'}{' '}
                  Researcher judgment is required before submission.
                </p>
              )}
            </section>
          )}
          {!control && !['draft', 'completed', 'stopped'].includes(run.status) && (
            <section className="autopilot-guidance" aria-labelledby="autopilot-guidance-heading">
              <h3 id="autopilot-guidance-heading">Project guidance and questions</h3>
              <p className="muted">
                Steer Autopilot within the saved policy. Budget and deadline changes use Review
                policy. An advisory message does not cancel work.
              </p>
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void send('message', { text });
                }}
              >
                <label>
                  Message to Autopilot
                  <textarea
                    required
                    rows={3}
                    value={text}
                    onChange={(e) => setText(e.target.value)}
                  />
                </label>
                <button className="primary" disabled={busy || pending.length > 0 || !text.trim()}>
                  {working('message') && <Spinner />}
                  {working('message') ? 'Sending…' : 'Send to Autopilot'}
                </button>
              </form>
              {!!(view?.messages?.length || view?.responses?.length) && (
                <details className="autopilot-disclosure">
                  <summary>
                    Earlier guidance (
                    {(view?.messages?.length || 0) + (view?.responses?.length || 0)})
                    <ChevronDown size={14} className="autopilot-disclosure-marker" />
                  </summary>
                  {view?.messages
                    ?.slice()
                    .reverse()
                    .map((m) => (
                      <p className="autopilot-message" key={m.seq}>
                        <strong>Researcher:</strong> {String(saved(m.document).text ?? '')}
                      </p>
                    ))}
                  {view?.responses
                    ?.slice()
                    .reverse()
                    .map((response) => (
                      <p className="autopilot-message" key={response.id}>
                        <strong>Autopilot:</strong> {String(saved(response.result).summary ?? '')}
                      </p>
                    ))}
                </details>
              )}
            </section>
          )}
          {!!(view?.backlog?.length || view?.decisions?.length) && (
            <section className="autopilot-record" aria-labelledby="autopilot-record-heading">
              <h3 id="autopilot-record-heading">Background record</h3>
              <p className="muted small">
                Autopilot's investigation notes and decisions for this run.
              </p>
              {!!view?.backlog?.length && (
                <details className="autopilot-disclosure">
                  <summary>
                    Investigation backlog ({view.backlog.length})
                    <ChevronDown size={14} className="autopilot-disclosure-marker" />
                  </summary>
                  {view.backlog.map((item) => (
                    <article key={item.id}>
                      <h4>{item.document.question || 'Saved item'}</h4>
                      <p>
                        {[
                          item.document.status,
                          item.document.priority !== undefined &&
                            `priority ${item.document.priority}`,
                          item.document.review_at &&
                            `review ${date(item.document.review_at, policy.timezone)}`,
                        ]
                          .filter(Boolean)
                          .join(' · ')}
                      </p>
                      {item.document.stop_condition && (
                        <p>Stop condition: {item.document.stop_condition}</p>
                      )}
                    </article>
                  ))}
                </details>
              )}
              {!!view?.decisions?.length && (
                <details className="autopilot-disclosure">
                  <summary>
                    Research decisions ({view.decisions.length})
                    <ChevronDown size={14} className="autopilot-disclosure-marker" />
                  </summary>
                  {view.decisions.map((d) => (
                    <p key={d.id}>
                      {date(d.created_at)} ·{' '}
                      {d.document?.arguments?.rationale ||
                        d.document?.arguments?.reason ||
                        label(d.document?.name || 'Decision')}{' '}
                      <span className="muted">
                        ({(d.author || '').startsWith('agent:') ? 'Autopilot' : 'Researcher'})
                      </span>
                    </p>
                  ))}
                </details>
              )}
            </section>
          )}
        </>
      )}
    </section>
  );
}
