import { useState } from 'react';
import { ArrowRight } from 'lucide-react';
import type { Experiment } from './types';
import { CommandError, CommandLabel } from './Spinner';
import type { CommandState } from './useCommand';

/** The executor bounds contract-4 steering and decline reasons to 1000 UTF-8 bytes. */
export const MAX_GUIDANCE_BYTES = 1000;

export function guidanceBytes(text: string) {
  return new TextEncoder().encode(text.trim()).length;
}

const LIVE_TURN_STATES = ['dispatching', 'running', 'uncertain'];

/** Where a new steering message goes in contract 4, from the saved published state. */
export function steeringTarget(exp: Experiment) {
  const pending = exp.pending_request;
  if (pending && !pending.expired && !pending.answer) return 'decision' as const;
  if (exp.pause_agent) return 'paused' as const;
  if (exp.research_turns?.some((turn) => LIVE_TURN_STATES.includes(turn.state)))
    return 'running' as const;
  return 'idle' as const;
}

const TARGET_NOTE = {
  decision:
    'The agent is waiting for your decision above. This message reaches it with the turn after that decision; to change the proposed plan, decline it with a reason instead.',
  paused: 'The agent is paused. This message waits until you resume it.',
  running: 'The agent is working. This message is added to its current turn.',
  idle: 'The agent is idle. This message starts a new turn.',
};

export function steeringLabel(item: NonNullable<Experiment['steering']>[number]) {
  if (item.state === 'applied')
    return item.turn_id ? 'Added to the running turn' : 'Sent with a new turn';
  if (item.state === 'delivering') return 'Confirming delivery to the running turn';
  if (item.state === 'pending') return 'Waiting for the agent';
  if (item.state === 'discussion_queued') return 'Sent to the results discussion';
  return item.state.replace(/_/g, ' ');
}

export function SteerAgent({
  exp,
  busy,
  available,
  queued,
  state = 'idle',
  error = null,
  onSend,
}: {
  exp: Experiment;
  busy: boolean;
  available: boolean;
  queued: boolean;
  state?: CommandState;
  error?: string | null;
  onSend: (text: string, applied: () => void) => Promise<boolean>;
}) {
  const [text, setText] = useState('');
  const bytes = guidanceBytes(text);
  const recent = (exp.steering || []).filter((item) => item.mode === 'later').slice(-3);
  const target = steeringTarget(exp);
  return (
    <section className="panel steering-panel" aria-label="Steer the agent">
      <h3>Steer the agent</h3>
      {recent.length > 0 && (
        <ul className="steering-history">
          {recent.map((item) => (
            <li key={item.request_id}>
              <span className="muted small">{steeringLabel(item)}</span>
              <span>{item.text}</span>
            </li>
          ))}
        </ul>
      )}
      {queued && (
        <p className="notice" role="status">
          A steering message is saved on the gateway; the executor has not applied it yet.
        </p>
      )}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          const value = text.trim();
          if (!value || bytes > MAX_GUIDANCE_BYTES) return;
          // The message stays until the executor applies it, so a refusal never loses it.
          void onSend(value, () => setText((current) => (current.trim() === value ? '' : current)));
        }}
      >
        <label htmlFor={`steering-${exp.id}`}>Message to the agent</label>
        <textarea
          id={`steering-${exp.id}`}
          value={text}
          onChange={(event) => setText(event.target.value)}
          required
          rows={3}
          readOnly={state !== 'idle'}
          disabled={!available}
          placeholder="For example: run the new jobs on Jean Zay and copy the earlier checkpoints there first."
        />
        <p className="muted small steering-mode-note">
          {available
            ? TARGET_NOTE[target]
            : 'Install the executor update to steer a running experiment.'}{' '}
          <span className={bytes > MAX_GUIDANCE_BYTES ? 'over-limit' : undefined}>
            {bytes}/{MAX_GUIDANCE_BYTES} bytes
          </span>
        </p>
        <button
          className="primary"
          disabled={
            busy || state !== 'idle' || !available || !text.trim() || bytes > MAX_GUIDANCE_BYTES
          }
        >
          <CommandLabel
            state={state}
            idle="Send to the agent"
            sending="Sending…"
            waiting="Waiting for the executor…"
          />
          {state === 'idle' && <ArrowRight size={16} />}
        </button>
        <CommandError message={error} />
      </form>
    </section>
  );
}

export function DeclineWithReason({
  busy,
  sending = false,
  available,
  onDecline,
}: {
  busy: boolean;
  sending?: boolean;
  available: boolean;
  onDecline: (reason: string) => Promise<boolean>;
}) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState('');
  const bytes = guidanceBytes(reason);
  if (!available) return null;
  if (!open)
    return (
      <button type="button" className="text-button" disabled={busy} onClick={() => setOpen(true)}>
        Decline with a reason…
      </button>
    );
  return (
    <div className="plan-feedback">
      <label htmlFor="decline-reason">What should the agent change?</label>
      <textarea
        id="decline-reason"
        autoFocus
        rows={3}
        value={reason}
        onChange={(event) => setReason(event.target.value)}
        placeholder="For example: this project now runs on Jean Zay; plan the jobs there."
      />
      <div>
        <button
          type="button"
          className="primary"
          disabled={busy || !reason.trim() || bytes > MAX_GUIDANCE_BYTES}
          onClick={() =>
            void onDecline(reason.trim()).then((saved) => {
              if (saved) {
                setReason('');
                setOpen(false);
              }
            })
          }
        >
          <CommandLabel
            state={sending ? 'sending' : 'idle'}
            idle="Decline with reason"
            sending="Declining…"
          />
        </button>
        <button
          type="button"
          className="text-button"
          disabled={busy}
          onClick={() => setOpen(false)}
        >
          Back
        </button>
        <span className={`muted small ${bytes > MAX_GUIDANCE_BYTES ? 'over-limit' : ''}`}>
          {bytes}/{MAX_GUIDANCE_BYTES} bytes
        </span>
      </div>
    </div>
  );
}
