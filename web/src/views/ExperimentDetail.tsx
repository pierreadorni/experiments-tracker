import { useEffect, useRef, useState } from 'react';
import { Badge } from '../Badge';
import { Conversation } from '../Conversation';
import { Description } from '../Description';
import { ExperimentActions } from '../ExperimentActions';
import { MuteExperiment, NeedsYouNotice } from '../ExperimentAttention';
import { AttentionDot } from '../AttentionMarks';
import { BranchIntegration } from '../Integration';
import { StageTimeline } from '../Progress';
import { Protocol } from '../Protocol';
import { Report } from '../Report';
import { ResearchProgress } from '../ResearchProgress';
import { Select } from '../Select';
import { DeclineWithReason, SteerAgent } from '../Steering';
import { experimentKey } from '../relay';
import { CommandError, CommandLabel } from '../Spinner';
import { useCommand, type CommandState } from '../useCommand';
import { downloadEvidenceBundle } from '../evidence';
import { date, experimentTitle, pretty, researchRequestQuestion, terminal } from '../format';
import { holdExplanation, holdGuidance, holdTitle } from '../holds';
import { timelineStages } from '../progress';
import { leadRunId } from '../lead';
import { Experiment } from '../types';
import {
  ArrowLeft,
  ArrowRight,
  Clock3,
  Download,
  FileCode2,
  FileJson,
  FileText,
  MessageSquare,
  Pause,
  Pencil,
  Play,
  Plus,
  Trash2,
  X,
} from 'lucide-react';
import type { ViewProps } from './props';

export function ExperimentDetail(
  props: Pick<
    ViewProps,
    | 'answer'
    | 'busy'
    | 'choose'
    | 'compactViews'
    | 'conversationOpen'
    | 'deleting'
    | 'experiments'
    | 'focusAttention'
    | 'markReportSeen'
    | 'note'
    | 'reload'
    | 'report'
    | 'reportOptions'
    | 'setAnswer'
    | 'setCancelTarget'
    | 'setConversationOpen'
    | 'setDeleteTarget'
    | 'setError'
    | 'setFocusAttention'
    | 'setNote'
    | 'setReportChoice'
    | 'setSelected'
    | 'setTab'
    | 'stageExecutionAvailable'
    | 'status'
    | 'tab'
    | 'theme'
  > & { exp: Experiment },
) {
  const {
    answer,
    busy,
    choose,
    compactViews,
    conversationOpen,
    deleting,
    exp,
    experiments,
    focusAttention,
    markReportSeen,
    note,
    reload,
    report,
    reportOptions,
    setAnswer,
    setCancelTarget,
    setConversationOpen,
    setDeleteTarget,
    setError,
    setFocusAttention,
    setNote,
    setReportChoice,
    setSelected,
    setTab,
    stageExecutionAvailable,
    status,
    tab,
    theme,
  } = props;
  const [titleDraft, setTitleDraft] = useState<{ id: string; value: string } | null>(null);
  // Each control keeps its own progress and refusal; actions are scoped to this experiment.
  const cmd = useCommand();
  const key = experimentKey(exp.id);
  const k = (action: string) => `${exp.id}:${action}`;
  const command = (
    action: string,
    kind: string,
    payload: Record<string, unknown> = {},
    onApplied?: () => void,
  ) => cmd.run(k(action), kind, key, payload, { after: reload, onApplied });
  // A command saved by an earlier visit (or another tab) still shows as waiting.
  const shown = (action: string, saved: boolean): CommandState =>
    cmd.state(k(action)) === 'idle' && saved ? 'waiting' : cmd.state(k(action));
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const actionsTrigger = useRef<HTMLButtonElement>(null);
  const editingTitle = titleDraft?.id === exp.id ? titleDraft : null;
  const titlePending = exp.pending_commands?.some((command) => command.kind === 'edit_title');
  const pendingRequest = exp.pending_request;
  const orchestratorRequest = pendingRequest?.respondent === 'orchestrator';
  const approvalRequest = pendingRequest?.method.includes('Approval');
  const [ownerOverride, setOwnerOverride] = useState<string | null>(null);
  const answerPending = exp.pending_commands?.some((command) => command.kind === 'answer');
  const canAnswer =
    pendingRequest &&
    !pendingRequest.expired &&
    !pendingRequest.answer &&
    !answerPending &&
    (!orchestratorRequest || ownerOverride === pendingRequest.id);
  const needsYou =
    pendingRequest &&
    !pendingRequest.expired &&
    !pendingRequest.answer &&
    !answerPending &&
    !orchestratorRequest;
  const answerActions = [
    'answer:accept',
    'answer:decline',
    'answer:cancel',
    'answer:reason',
    'answer:text',
  ];
  const answering = answerActions.some((a) => cmd.busy(k(a)));
  const answerError = answerActions.map((a) => cmd.error(k(a))).find(Boolean) || null;
  const attention = exp.attention;
  const holdNeedsYou = attention?.needs_you?.kind === 'hold';
  const reportVersion = reportOptions.find((r) => r.id === report?.id)?.version;
  // A push deep link asked for the item that needs the owner: bring it into view once.
  useEffect(() => {
    if (!focusAttention) return;
    const target = document.querySelector<HTMLElement>('[data-attention-target]');
    if (target) {
      const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
      target.scrollIntoView({ block: 'start', behavior: still ? 'auto' : 'smooth' });
      target.focus({ preventScroll: true });
    }
    setFocusAttention(null);
  }, [focusAttention, exp.id, setFocusAttention]);
  // Owner attention commands show their own pending state where they were made.
  const savedAction = (...actions: string[]) =>
    Boolean(exp.pending_commands?.some((c) => c.action && actions.includes(c.action)));
  const agentState = shown('agent', savedAction('pause_agent', 'resume_agent'));
  const computeState = shown('compute', savedAction('pause_new_compute', 'resume_new_compute'));
  const waitingCommands = (exp.pending_commands || []).filter(
    (c) => !['report_seen', 'notifications', 'attention_ack'].includes(c.kind),
  );
  const closeTitleEditor = () => {
    setTitleDraft(null);
    actionsTrigger.current?.focus();
  };
  return (
    <>
      <button className="back" onClick={() => setSelected(null)}>
        <ArrowLeft size={16} />
        All experiments
      </button>
      <div className="detail-heading">
        <div className="title-row">
          <h1>{experimentTitle(exp)}</h1>
          <ExperimentActions triggerRef={actionsTrigger}>
            <button
              className="text-button"
              disabled={busy || !status?.experiment_title_editing || titlePending}
              title={
                status?.experiment_title_editing
                  ? undefined
                  : 'Install the executor update to enable title editing'
              }
              onClick={() => {
                setError(null);
                setTitleDraft({ id: exp.id, value: experimentTitle(exp).slice(0, 100) });
              }}
            >
              <Pencil size={15} />
              Edit title
            </button>
            {!['complete', 'cancelled'].includes(exp.phase) && (
              <button
                className="text-button delete-experiment"
                disabled={
                  busy ||
                  !status?.experiment_cancellation ||
                  Boolean(exp.pending_commands?.some((c) => c.action === 'cancel'))
                }
                title={
                  status?.experiment_cancellation
                    ? 'Stop work and pending transfers'
                    : 'Install the executor update to enable cancellation'
                }
                onClick={() => {
                  setError(null);
                  setCancelTarget(exp);
                }}
              >
                <X size={15} />
                {exp.pending_commands?.some((c) => c.action === 'cancel')
                  ? 'Cancellation pending'
                  : 'Cancel experiment'}
              </button>
            )}
            {terminal.includes(exp.phase) && (
              <button
                className="text-button delete-experiment"
                disabled={
                  busy ||
                  deleting?.eid === exp.id ||
                  ['cancellation_pending', 'cancellation_unconfirmed'].includes(
                    exp.hold_reason || '',
                  ) ||
                  exp.report_versions?.some((r) =>
                    ['queued', 'building', 'publishing'].includes(r.state),
                  ) ||
                  exp.jobs.some((j) => ['submitting', 'submitted'].includes(j.state)) ||
                  exp.agent_actions.some((a) =>
                    ['dispatching', 'running', 'uncertain'].includes(a.state),
                  ) ||
                  exp.conversation?.some((m) => ['running', 'uncertain'].includes(m.state)) ||
                  Boolean(exp.pending_messages?.length)
                }
                onClick={() => {
                  setError(null);
                  setDeleteTarget(exp);
                }}
              >
                <Trash2 size={15} />
                {deleting?.eid === exp.id ? 'Deletion pending' : 'Delete experiment'}
              </button>
            )}
          </ExperimentActions>
        </div>
        {editingTitle && (
          <form
            className="title-editor"
            onSubmit={async (event) => {
              event.preventDefault();
              const title = editingTitle.value.trim();
              if (!title || cmd.busy(k('title')) || titlePending) return;
              if (await command('title', 'edit_title', { title })) closeTitleEditor();
            }}
            onKeyDown={(event) => {
              if (event.key === 'Escape' && !cmd.busy(k('title'))) closeTitleEditor();
            }}
          >
            <label htmlFor="experiment-title">Experiment title</label>
            <input
              id="experiment-title"
              autoFocus
              required
              maxLength={100}
              value={editingTitle.value}
              onFocus={(event) => event.currentTarget.select()}
              onChange={(event) => setTitleDraft({ id: exp.id, value: event.target.value })}
              disabled={cmd.busy(k('title'))}
            />
            <div className="title-editor-buttons">
              <button
                type="button"
                className="text-button"
                onClick={closeTitleEditor}
                disabled={cmd.busy(k('title'))}
              >
                Cancel
              </button>
              <button
                className="primary"
                disabled={!editingTitle.value.trim() || cmd.busy(k('title')) || titlePending}
              >
                <CommandLabel state={cmd.state(k('title'))} idle="Save title" sending="Saving…" />
              </button>
            </div>
            <CommandError message={cmd.error(k('title'))} />
          </form>
        )}
        <div className="detail-meta">
          <Badge exp={exp} />
          {leadRunId(exp.contract) && <span>Autopilot lead</span>}
          {Boolean(exp.contract.synthetic_demo) && <span>Synthetic experiment</span>}
          <span>
            <Clock3 size={14} />
            {date(exp.created_at)}
          </span>
        </div>
        {experimentTitle(exp) !== exp.brief && (
          <Description key={`description:${exp.id}`} text={exp.brief} />
        )}
        <MuteExperiment key={`mute:${exp.id}`} exp={exp} reload={reload} />
      </div>
      {exp.reference_experiment_id && (
        <p className="reference-link">
          Reference result{' '}
          <button
            className="text-button"
            disabled={!experiments.some((e) => e.id === exp.reference_experiment_id)}
            onClick={() => choose(exp.reference_experiment_id!)}
          >
            {exp.reference_experiment_id.slice(0, 8)} <ArrowRight size={14} />
          </button>
        </p>
      )}
      {exp.replaces_experiment_id && (
        <p className="reference-link">
          Corrected run ·{' '}
          <button className="text-button" onClick={() => choose(exp.replaces_experiment_id!)}>
            View earlier experiment <ArrowRight size={14} />
          </button>
        </p>
      )}
      {exp.steering
        ?.filter((item) => item.replacement_experiment_id)
        .map((item) => (
          <p className="reference-link" key={item.request_id}>
            Restarted with your correction ·{' '}
            <button className="text-button" onClick={() => choose(item.replacement_experiment_id!)}>
              Open replacement experiment <ArrowRight size={14} />
            </button>
          </p>
        ))}
      {Boolean(waitingCommands.length) && (
        <section className="notice warning" role="status">
          <strong>Waiting for executor</strong>
          <span>
            {waitingCommands
              .map((c) =>
                c.action
                  ? pretty(c.action)
                  : c.kind === 'edit_title'
                    ? 'Edit title'
                    : c.kind === 'create'
                      ? 'New experiment'
                      : c.kind === 'note'
                        ? 'Note delivery'
                        : c.kind === 'delete'
                          ? 'Delete experiment'
                          : c.kind === 'plan_review'
                            ? 'Plan review'
                            : c.kind === 'steer'
                              ? 'Steering instruction'
                              : c.kind === 'discuss'
                                ? 'Conversation message'
                                : c.kind === 'integrate'
                                  ? 'Integration request'
                                  : c.kind === 'revert_integration'
                                    ? 'Integration revert'
                                    : c.kind === 'approve_integration'
                                      ? 'Integration approval'
                                      : c.kind === 'dont_merge'
                                        ? 'Don’t merge update'
                                        : 'Answer delivery',
              )
              .join(' · ')}
            . Saved; {status?.executor_id || 'the executor'} has not applied{' '}
            {waitingCommands.length === 1 ? 'it' : 'them'} yet.
          </span>
        </section>
      )}
      <NeedsYouNotice key={`needs:${exp.id}`} exp={exp} reload={reload} />
      {exp.hold_reason && !holdNeedsYou && (
        <div className="notice warning" role="status">
          <strong>{holdTitle(exp.hold_reason)}</strong>
          <span>{exp.error || holdExplanation(exp.hold_reason)}</span>
          <span>{holdGuidance(exp.hold_reason)}</span>
        </div>
      )}
      <BranchIntegration
        key={exp.id}
        exp={exp}
        status={status}
        busy={busy}
        error={
          cmd.error(k('integrate')) || cmd.error(k('revert')) || cmd.error(k('approve')) || null
        }
        flagSending={cmd.state(k('dont_merge')) === 'sending'}
        flagError={cmd.error(k('dont_merge'))}
        onIntegrate={(reason) => command('integrate', 'integrate', reason ? { reason } : {})}
        onRevert={() => command('revert', 'revert_integration', {})}
        onApprove={(approval) =>
          command('approve', 'approve_integration', { action: 'approve', ...approval })
        }
        onDontMerge={(value) => command('dont_merge', 'dont_merge', { value })}
      />
      <div
        className={`experiment-workspace ${conversationOpen && exp.phase === 'complete' ? 'with-conversation' : ''}`}
      >
        <div className="experiment-pane">
          {pendingRequest && (
            <section
              className={`panel decision ${needsYou ? 'needs-you' : ''}`}
              aria-labelledby="pending-request-heading"
              data-attention-target={needsYou ? '' : undefined}
              tabIndex={needsYou ? -1 : undefined}
            >
              <h2 id="pending-request-heading">
                {pendingRequest.expired
                  ? 'Expired agent request'
                  : pendingRequest.answer
                    ? pendingRequest.answer_source?.kind === 'orchestrator'
                      ? 'Answered by the project orchestrator'
                      : 'Answer saved'
                    : answerPending
                      ? 'Answer queued'
                      : orchestratorRequest
                        ? 'Waiting for the project orchestrator'
                        : 'Codex needs your decision'}
              </h2>
              {pendingRequest.expired && (
                <p>Use the runbook to reconcile this request from a previous connection.</p>
              )}
              {exp.contract?.execution_contract === 4 ? (
                <div className="research-decision-summary">
                  {researchRequestQuestion(pendingRequest.params) && (
                    <p>{researchRequestQuestion(pendingRequest.params)}</p>
                  )}
                  {typeof (pendingRequest.params as { objective?: unknown })?.objective ===
                    'string' && (
                    <p>
                      <strong>Proposed objective:</strong>{' '}
                      {(pendingRequest.params as { objective: string }).objective}
                    </p>
                  )}
                  {approvalRequest &&
                    pendingRequest.answer &&
                    pendingRequest.answer_source?.kind !== 'orchestrator' && (
                      <p>
                        <strong>Your decision:</strong> {pendingRequest.answer}
                        {pendingRequest.answer_reason && ` — ${pendingRequest.answer_reason}`}
                      </p>
                    )}
                  {approvalRequest && !pendingRequest.answer && (
                    <p className="muted">
                      This decision applies only to the exact request and proposed objective shown
                      above.
                    </p>
                  )}
                </div>
              ) : (
                <pre>{JSON.stringify(pendingRequest.params, null, 2)}</pre>
              )}
              {orchestratorRequest &&
                approvalRequest &&
                !pendingRequest.expired &&
                !pendingRequest.answer &&
                !answerPending &&
                ownerOverride !== pendingRequest.id && (
                  <button type="button" onClick={() => setOwnerOverride(pendingRequest.id)}>
                    Review as owner
                  </button>
                )}
              {canAnswer && (
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void command('answer:text', 'answer', {
                      pending_request_id: pendingRequest.id,
                      answer,
                    }).then((saved) => {
                      if (saved) setAnswer('');
                    });
                  }}
                >
                  <label htmlFor="answer">
                    {approvalRequest
                      ? 'Decision: accept, decline, or cancel'
                      : 'Your answer (multiple questions: JSON keyed by question ID)'}
                  </label>
                  {exp.contract?.execution_contract === 4 && approvalRequest ? (
                    <div className="plan-actions">
                      {(
                        [
                          ['accept', 'Accept', 'Accepting…'],
                          ['decline', 'Decline', 'Declining…'],
                          ['cancel', 'Cancel request', 'Cancelling…'],
                        ] as const
                      ).map(([decision, idle, sending]) => (
                        <button
                          className={decision === 'accept' ? 'primary' : undefined}
                          type="button"
                          key={decision}
                          disabled={answering}
                          onClick={() =>
                            void command(`answer:${decision}`, 'answer', {
                              pending_request_id: pendingRequest.id,
                              answer: decision,
                            })
                          }
                        >
                          <CommandLabel
                            state={cmd.state(k(`answer:${decision}`))}
                            idle={idle}
                            sending={sending}
                          />
                        </button>
                      ))}
                      <DeclineWithReason
                        busy={answering}
                        sending={cmd.busy(k('answer:reason'))}
                        available={Boolean(status?.research_steering)}
                        onDecline={(reason) =>
                          command('answer:reason', 'answer', {
                            pending_request_id: pendingRequest.id,
                            answer: 'decline',
                            reason,
                          })
                        }
                      />
                    </div>
                  ) : (
                    <>
                      <input
                        id="answer"
                        value={answer}
                        onChange={(e) => setAnswer(e.target.value)}
                        required
                      />
                      <button className="primary" disabled={answering}>
                        <CommandLabel
                          state={cmd.state(k('answer:text'))}
                          idle="Send answer"
                          sending="Sending…"
                        />
                      </button>
                    </>
                  )}
                </form>
              )}
              <CommandError message={answerError} />
            </section>
          )}
          <div className="tabbar">
            <div
              className="tabs"
              role="tablist"
              aria-label="Experiment views"
              onKeyDown={(event) => {
                if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
                const buttons = [
                  ...event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]'),
                ].filter((button) => button.getClientRects().length);
                const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
                const next =
                  event.key === 'Home'
                    ? 0
                    : event.key === 'End'
                      ? buttons.length - 1
                      : (index + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) %
                        buttons.length;
                event.preventDefault();
                buttons[next].click();
                buttons[next].focus();
              }}
            >
              {['Progress', 'Report', 'Notes', 'Protocol', 'Evidence'].map((t) => (
                <button
                  key={t}
                  id={`tab-${t}`}
                  role="tab"
                  aria-selected={tab === t}
                  tabIndex={
                    tab === t ||
                    (compactViews && ['Protocol', 'Evidence'].includes(tab) && t === 'Progress')
                      ? 0
                      : -1
                  }
                  className={`${tab === t ? 'selected' : ''} ${['Protocol', 'Evidence'].includes(t) ? 'secondary-tab' : ''}`}
                  onClick={() => setTab(t)}
                >
                  {t}
                  {t === 'Notes' && exp.notes.length > 0 && <span>{exp.notes.length}</span>}
                  {t === 'Report' && attention?.unread_report && (
                    <AttentionDot tone="unread" label="New report" />
                  )}
                </button>
              ))}
              <Select
                label="More experiment views"
                className={`more-views ${['Protocol', 'Evidence'].includes(tab) ? 'current' : ''}`}
                value={tab}
                displayValue={['Protocol', 'Evidence'].includes(tab) ? tab : 'More'}
                options={['Protocol', 'Evidence'].map((value) => ({ value, label: value }))}
                onChange={setTab}
              />
            </div>
            {exp.phase === 'complete' && (
              <button
                className={`discuss-button ${conversationOpen ? 'active' : ''}`}
                aria-label="Discuss results"
                aria-expanded={conversationOpen}
                onClick={() => setConversationOpen(!conversationOpen)}
              >
                <MessageSquare size={17} />
                <span>Discuss</span>
              </button>
            )}
          </div>
          <div role="tabpanel" aria-labelledby={`tab-${tab}`}>
            {tab === 'Progress' && exp.contract?.execution_contract === 4 && (
              <ResearchProgress exp={exp} onOpenReport={() => setTab('Report')} />
            )}
            {tab === 'Progress' && exp.contract?.execution_contract !== 4 && (
              <div className="progress-view">
                <section className="panel progress-panel" aria-label="Progress">
                  <div className="section-heading">
                    <span className="muted">
                      {(timelineStages(exp).length === 0 ||
                        (exp.recipe_id === 'agent_experiment_v1' &&
                          !exp.snapshot &&
                          !exp.plan_review?.stages.length)) &&
                      !terminal.includes(exp.phase)
                        ? exp.plan_review?.state === 'awaiting_review'
                          ? 'Plan ready for review'
                          : 'Defining stages…'
                        : 'Stages'}
                    </span>
                  </div>
                  <StageTimeline key={exp.id} exp={exp} status={status} />
                </section>
                {!['complete', 'cancelled'].includes(exp.phase) && (
                  <section className="panel control-panel">
                    <h3>Automation controls</h3>
                    {!terminal.includes(exp.phase) && (
                      <>
                        <button
                          disabled={agentState !== 'idle' || !stageExecutionAvailable}
                          onClick={() =>
                            void command('agent', 'action', {
                              action: exp.pause_agent ? 'resume_agent' : 'pause_agent',
                            })
                          }
                        >
                          <CommandLabel
                            state={agentState}
                            icon={exp.pause_agent ? <Play size={16} /> : <Pause size={16} />}
                            idle={exp.pause_agent ? 'Resume agent work' : 'Pause agent work'}
                            sending={
                              exp.pause_agent ? 'Resuming agent work…' : 'Pausing agent work…'
                            }
                          />
                        </button>
                        <button
                          disabled={computeState !== 'idle' || !stageExecutionAvailable}
                          onClick={() =>
                            void command('compute', 'action', {
                              action: exp.pause_compute
                                ? 'resume_new_compute'
                                : 'pause_new_compute',
                            })
                          }
                        >
                          <CommandLabel
                            state={computeState}
                            icon={exp.pause_compute ? <Play size={16} /> : <Pause size={16} />}
                            idle={exp.pause_compute ? 'Resume new compute' : 'Pause new compute'}
                            sending={
                              exp.pause_compute ? 'Resuming new compute…' : 'Pausing new compute…'
                            }
                          />
                        </button>
                        <CommandError message={cmd.error(k('agent')) || cmd.error(k('compute'))} />
                        <small>
                          Running scheduler jobs keep going. These controls never cancel a job.
                        </small>
                      </>
                    )}
                  </section>
                )}
              </div>
            )}
            {tab === 'Evidence' && (
              <section className="panel">
                <div className="section-heading">
                  <h2>
                    {exp.contract.execution_contract === 3
                      ? 'Published results & files'
                      : 'Validated artifacts'}
                  </h2>
                  {exp.phase === 'complete' && (
                    <button
                      className="text-button"
                      disabled={downloading}
                      onClick={async () => {
                        setDownloading(true);
                        setDownloadError(null);
                        try {
                          await downloadEvidenceBundle(exp);
                        } catch (e) {
                          setDownloadError(e instanceof Error ? e.message : String(e));
                        } finally {
                          setDownloading(false);
                        }
                      }}
                    >
                      <CommandLabel
                        state={downloading ? 'sending' : 'idle'}
                        icon={<Download size={17} />}
                        idle={
                          exp.contract.execution_contract === 3
                            ? 'Download results'
                            : 'Download evidence bundle'
                        }
                        sending="Checking files…"
                      />
                    </button>
                  )}
                </div>
                <CommandError message={downloadError} />
                <p className="muted">
                  {exp.contract.execution_contract === 3 ? (
                    'Small displayed results and files are retained here. Downloads contain published objects and task context.'
                  ) : (
                    <>
                      Evidence revision {exp.evidence_revision}. The bundle is verified against the
                      saved file hashes.
                    </>
                  )}
                </p>
                {exp.artifacts.map((a) => (
                  <a
                    className="artifact-row"
                    key={a.id}
                    href={`/api/blobs/${a.id}`}
                    target="_blank"
                    rel="noreferrer"
                  >
                    {a.name.endsWith('.json') ? (
                      <FileJson size={20} />
                    ) : /\.(py|js|ts|sh)$/.test(a.name) ? (
                      <FileCode2 size={20} />
                    ) : (
                      <FileText size={20} />
                    )}
                    <div>
                      <strong>{a.name}</strong>
                    </div>
                    <span className="file-size">{(a.size / 1024).toFixed(1)} KiB</span>
                    <span className="muted small">
                      {status?.host === 'gateway'
                        ? a.remote_published
                          ? 'Published'
                          : 'Upload pending'
                        : exp.contract.execution_contract === 3
                          ? 'Registered'
                          : 'Local validated'}
                    </span>
                    <Download size={17} />
                  </a>
                ))}
                {exp.artifacts.length > 0 && (
                  <details className="technical-details">
                    <summary>Artifact identities & hashes</summary>
                    {exp.artifacts.map((a) => (
                      <dl className="protocol-list" key={a.id}>
                        <div>
                          <dt>{a.name}</dt>
                          <dd>
                            {a.id}
                            <br />
                            SHA-256 {a.sha256}
                          </dd>
                        </div>
                      </dl>
                    ))}
                  </details>
                )}
                {!exp.artifacts.length && <p>No registered files yet.</p>}
              </section>
            )}
            {tab === 'Report' && (
              <section className="panel report-panel">
                {report ? (
                  <>
                    <div className="report-toolbar">
                      {reportOptions.length > 1 && (
                        <Select
                          label="Report version"
                          value={report.id}
                          onChange={setReportChoice}
                          options={reportOptions.map((r) => ({
                            value: r.id,
                            label:
                              r.version === 1 ? 'Original · version 1' : `Version ${r.version}`,
                          }))}
                        />
                      )}
                      <a
                        className="text-button"
                        href={`/api/blobs/${report.id}`}
                        target="_blank"
                        rel="noreferrer"
                        onClick={() => {
                          if (reportVersion) void markReportSeen(exp, reportVersion);
                        }}
                      >
                        Open report <ArrowRight size={16} />
                      </a>
                    </div>
                    {exp.report_versions
                      ?.filter((r) => r.state !== 'ready')
                      .map((r) => (
                        <p className="muted small" key={r.version}>
                          Report version {r.version}:{' '}
                          {r.state === 'failed' ? r.error : pretty(r.state)}
                        </p>
                      ))}
                    <Report
                      id={report.id}
                      theme={theme}
                      onOpen={() => {
                        if (reportVersion) void markReportSeen(exp, reportVersion);
                      }}
                    />
                  </>
                ) : (
                  <div className="empty">
                    <FileText size={32} />
                    <h3>Interpretation is still pending.</h3>
                    <p>The final report will appear here when interpretation is ready.</p>
                  </div>
                )}
              </section>
            )}
            {tab === 'Notes' && (
              <section className="panel notes-panel">
                <h2>Notes</h2>
                {exp.notes.map((n) => (
                  <article className="note" key={n.id}>
                    <div>
                      <strong>{n.author}</strong>
                      <small>{date(n.created_at)}</small>
                    </div>
                    <p>{n.text}</p>
                  </article>
                ))}
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    const text = note;
                    // The draft stays until the note is applied, so a refusal never loses it.
                    void command('note', 'note', { text }, () =>
                      setNote((current) => (current === text ? '' : current)),
                    );
                  }}
                >
                  <label htmlFor="note">Add a note</label>
                  <textarea
                    id="note"
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                    maxLength={10000}
                    required
                    readOnly={cmd.busy(k('note'))}
                    placeholder="An observation, question, or reminder…"
                  />
                  <button className="primary" disabled={cmd.busy(k('note')) || !note.trim()}>
                    <CommandLabel
                      state={cmd.state(k('note'))}
                      idle="Save note"
                      sending="Saving…"
                      waiting="Saving note…"
                    />
                    {!cmd.busy(k('note')) && <Plus size={16} />}
                  </button>
                  {cmd.state(k('note')) === 'waiting' && (
                    <p className="muted small" role="status">
                      Saved. The note appears above once the executor applies it.
                    </p>
                  )}
                  <CommandError message={cmd.error(k('note'))} />
                </form>
              </section>
            )}
            {tab === 'Protocol' && <Protocol exp={exp} />}
          </div>
          {exp.contract?.execution_contract === 4 &&
            !terminal.includes(exp.phase) &&
            !exp.deleted_at && (
              <SteerAgent
                key={`steer:${exp.id}`}
                exp={exp}
                busy={false}
                available={Boolean(status?.research_steering)}
                queued={Boolean(exp.pending_commands?.some((c) => c.kind === 'steer'))}
                state={cmd.state(k('steer'))}
                error={cmd.error(k('steer'))}
                onSend={(text, applied) =>
                  command('steer', 'steer', { text, mode: 'later' }, applied)
                }
              />
            )}
        </div>
        {exp.phase === 'complete' && (
          <Conversation
            key={exp.id}
            open={conversationOpen}
            exp={exp}
            status={status}
            reload={reload}
            openExperiment={choose}
            close={() => setConversationOpen(false)}
            openReport={(version) => {
              const report = exp.report_versions?.find((r) => r.version === version);
              setReportChoice(report?.report_artifact_id || null);
              setTab('Report');
            }}
          />
        )}
      </div>
    </>
  );
}
