import type { AttentionCounts } from './attention';
import { plural } from './attention';

// Red marks something blocked on the owner, accent an unread report. Every mark names itself
// for screen readers; colour is never the only signal.
export type Tone = 'needs' | 'unread';

export function AttentionDot({ tone, label }: { tone: Tone; label: string }) {
  return (
    <span className={`attention-dot ${tone}`}>
      <span className="sr-only">{label}</span>
    </span>
  );
}

export function AttentionCount({
  tone,
  count,
  label,
}: {
  tone: Tone;
  count: number;
  label: string;
}) {
  return (
    <span className={`attention-count ${tone}`}>
      <span className={`attention-dot ${tone}`} aria-hidden="true" />
      <span aria-hidden="true">{count}</span>
      <span className="sr-only">{label}</span>
    </span>
  );
}

// A project's marks in the project picker: what needs the owner (Autopilot questions included)
// and how many reports are unread.
export function ProjectMarks({ counts }: { counts: AttentionCounts | undefined }) {
  const needs = (counts?.needsYou || 0) + (counts?.autopilot || 0);
  const unread = counts?.newReports || 0;
  if (!needs && !unread) return null;
  return (
    <span className="attention-marks">
      {needs > 0 && (
        <AttentionCount tone="needs" count={needs} label={plural(needs, 'needs you', 'need you')} />
      )}
      {unread > 0 && (
        <AttentionCount
          tone="unread"
          count={unread}
          label={plural(unread, 'new report', 'new reports')}
        />
      )}
    </span>
  );
}
