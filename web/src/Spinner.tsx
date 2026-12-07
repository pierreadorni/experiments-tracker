import { LoaderCircle } from 'lucide-react';
import type { CommandState } from './useCommand';

// Marks a control whose command is saved but not yet reflected in the published view.
export function Spinner({ size = 15 }: { size?: number }) {
  return <LoaderCircle size={size} className="button-spinner" aria-hidden="true" />;
}

// A command button's content: its icon and label at rest, a spinner and progress label after.
export function CommandLabel({
  state,
  idle,
  sending,
  waiting = sending,
  icon,
}: {
  state: CommandState;
  idle: string;
  sending: string;
  waiting?: string;
  icon?: React.ReactNode;
}) {
  if (state === 'idle')
    return (
      <>
        {icon}
        {idle}
      </>
    );
  return (
    <>
      <Spinner />
      {state === 'sending' ? sending : waiting}
    </>
  );
}

// A refusal or failure shown beside the control that caused it.
export function CommandError({ message }: { message: string | null }) {
  return message ? (
    <p role="alert" className="command-error">
      {message}
    </p>
  ) : null;
}
