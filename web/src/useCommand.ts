import { useEffect, useReducer, useRef } from 'react';
import { claim, onRejection, pendingNow, release, send, usePendingCommands } from './relay';

// One control's command: 'sending' while the request is in flight, 'waiting' until the
// executor applies it and the page shows the result, then 'idle' again.
export type CommandState = 'idle' | 'sending' | 'waiting';
type Options = {
  // Runs once the executor has applied the command and the view caught up.
  onApplied?: () => void;
  // Runs after the request is saved, e.g. to refresh the page's view.
  after?: () => unknown;
};

/**
 * Sends executor commands for the controls of one component and keeps each action's
 * progress and refusal beside the control that sent it. A refusal claimed here is not
 * repeated in the page-wide banner; one that settles after unmount still reaches it.
 */
export function useCommand() {
  const pending = usePendingCommands();
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const sending = useRef(new Set<string>());
  const ids = useRef(new Map<string, string>()); // action -> request id
  const applied = useRef(new Map<string, () => void>()); // request id -> callback
  const errors = useRef(new Map<string, string>());
  const refused = useRef(new Set<string>());
  // Every request this component sent, so a late refusal still finds its control.
  const sentBy = useRef(new Map<string, string>()); // request id -> action

  useEffect(
    () =>
      onRejection((receipt) => {
        const action = sentBy.current.get(receipt.request_id);
        if (!action) return;
        refused.current.add(receipt.request_id);
        errors.current.set(action, receipt.error || 'The executor refused this command.');
        rerender();
      }),
    [],
  );
  // A tracked command that left the pending list without a refusal was applied. It can
  // leave before the request resolves here (a local host applies at once), so this also
  // runs right after a command is recorded.
  const sweep = () => {
    const now = pendingNow();
    let changed = false;
    for (const [action, id] of ids.current) {
      if (now.some((c) => c.request_id === id)) continue;
      ids.current.delete(action);
      if (!refused.current.has(id)) applied.current.get(id)?.();
      applied.current.delete(id);
      changed = true;
    }
    if (changed) rerender();
  };
  useEffect(sweep, [pending]);
  useEffect(() => {
    const own = sentBy.current;
    // Refusals that settle after this control is gone go to the page-wide banner.
    return () => own.forEach((_, id) => release(id));
  }, []);

  const run = async (
    action: string,
    kind: string,
    target: string | null,
    payload: Record<string, unknown> = {},
    options: Options = {},
  ) => {
    if (sending.current.has(action)) return false;
    sending.current.add(action);
    errors.current.delete(action);
    rerender();
    try {
      const receipt = await send(kind, target, payload);
      claim(receipt.request_id);
      if (options.onApplied) applied.current.set(receipt.request_id, options.onApplied);
      ids.current.set(action, receipt.request_id);
      sentBy.current.set(receipt.request_id, action);
      sweep();
      await options.after?.();
      return true;
    } catch (e) {
      errors.current.set(action, e instanceof Error ? e.message : 'The command was not saved.');
      return false;
    } finally {
      sending.current.delete(action);
      rerender();
    }
  };
  const state = (action: string): CommandState =>
    sending.current.has(action)
      ? 'sending'
      : ids.current.has(action) && pending.some((c) => c.request_id === ids.current.get(action))
        ? 'waiting'
        : 'idle';
  return {
    run,
    state,
    // Busy covers both phases: the control should not be used again until the view catches up.
    busy: (action: string) => state(action) !== 'idle',
    error: (action: string) => errors.current.get(action) || null,
    clear: (action: string) => {
      if (errors.current.delete(action)) rerender();
    },
  };
}
