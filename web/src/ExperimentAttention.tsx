import { AttentionDot } from './AttentionMarks';
import { attentionHeading, pendingAcknowledgement, pendingMute } from './attention';
import { holdExplanation, holdGuidance, holdTitle } from './holds';
import { experimentKey, send, usePendingCommands } from './relay';
import type { Experiment } from './types';

type Act = (fn: () => Promise<void>) => Promise<boolean>;

// Synced on every device: a muted experiment never pushes, but its dots still show.
export function MuteExperiment({ exp, act, busy }: { exp: Experiment; act: Act; busy: boolean }) {
  const queued = pendingMute(usePendingCommands(), exp.id);
  if (!exp.attention) return null;
  const muted = queued ?? exp.attention.muted;
  const hint = `mute-hint-${exp.id}`;
  return (
    <div className="experiment-mute">
      <label className="switch-field">
        <input
          type="checkbox"
          role="switch"
          checked={muted}
          disabled={busy || queued !== null}
          aria-describedby={hint}
          onChange={(event) => {
            const next = event.target.checked;
            void act(async () => {
              await send('notifications', experimentKey(exp.id), { muted: next });
            });
          }}
        />
        Mute notifications
      </label>
      <span id={hint} className="muted small">
        {queued !== null
          ? 'Saved; waiting for the executor to apply it.'
          : muted
            ? 'No push about this experiment on any device. Its dots still show here.'
            : 'Devices that allow notifications are told when it needs you or a report is ready.'}
      </span>
    </div>
  );
}

// The needs-you item the decision panel does not already show: a turn waiting for the owner,
// a plan review, a stop or a refused command. Stops and refusals can be acknowledged.
export function NeedsYouNotice({ exp, act, busy }: { exp: Experiment; act: Act; busy: boolean }) {
  const pending = usePendingCommands();
  const item = exp.attention?.needs_you;
  if (!item || item.kind === 'question' || item.kind === 'approval') return null;
  const acknowledging = pendingAcknowledgement(pending, exp.id, item.id);
  const hold = item.kind === 'hold' && exp.hold_reason ? exp.hold_reason : null;
  return (
    <section
      className="notice attention-notice"
      aria-labelledby="needs-you-heading"
      data-attention-target=""
      tabIndex={-1}
    >
      <strong id="needs-you-heading">
        <AttentionDot tone="needs" label="Needs you:" />
        {hold ? holdTitle(hold) : attentionHeading[item.kind]}
      </strong>
      <span>{hold ? exp.error || holdExplanation(hold) : item.text}</span>
      {hold && <span>{holdGuidance(hold)}</span>}
      {item.kind === 'owner_turn' && (
        <span>Reply with an instruction in Steer the agent below.</span>
      )}
      {(item.acknowledgeable || item.kind === 'owner_turn') && (
        <div className="attention-actions">
          {item.kind === 'owner_turn' && (
            <button
              type="button"
              className="secondary"
              onClick={() => {
                // The steering field of a running contract-4 experiment (Steering.tsx).
                const field = document.getElementById(`steering-${exp.id}`);
                field?.scrollIntoView({ block: 'center' });
                field?.focus({ preventScroll: true });
              }}
            >
              Reply
            </button>
          )}
          {item.acknowledgeable && (
            <>
              <button
                type="button"
                className="secondary"
                disabled={busy || acknowledging}
                onClick={() =>
                  void act(async () => {
                    await send('attention_ack', experimentKey(exp.id), { id: item.id });
                  })
                }
              >
                {acknowledging ? 'Acknowledgement saved' : 'Acknowledge'}
              </button>
              <small>
                {acknowledging
                  ? 'Waiting for the executor to apply it.'
                  : 'Clears the red dot. Nothing is retried or resumed.'}
              </small>
            </>
          )}
        </div>
      )}
    </section>
  );
}
