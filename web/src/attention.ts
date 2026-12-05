import type { PendingCommand } from './relay';
import type { Attention, AttentionKind, Experiment, Project } from './types';

// Owner attention as the executor publishes it (src/experimenttracker/attention.py), with this
// page's own queued commands applied: an opened report clears its dot at once; a mute or an
// acknowledgement waits for the executor's saved outcome.

const experimentTarget = (id: string) => `experiment:${id}`;
const projectOf = (exp: Pick<Experiment, 'project_id'>) => exp.project_id || 'test-project';

export const attentionOf = (exp: Pick<Experiment, 'attention'>): Attention | null =>
  exp.attention ?? null;

// The highest report version this page has asked the executor to mark as seen.
export function pendingReportSeen(commands: PendingCommand[], id: string) {
  let seen = 0;
  for (const c of commands)
    if (c.kind === 'report_seen' && c.target === experimentTarget(id)) {
      const version = Number(c.payload?.version);
      if (Number.isSafeInteger(version)) seen = Math.max(seen, version);
    }
  return seen;
}

// The mute state a queued `notifications` command asks for, or null when none is queued.
export function pendingMute(commands: PendingCommand[], id: string): boolean | null {
  const queued = commands.filter(
    (c) =>
      c.kind === 'notifications' &&
      c.target === experimentTarget(id) &&
      typeof c.payload?.muted === 'boolean',
  );
  return queued.length ? Boolean(queued.at(-1)!.payload!.muted) : null;
}

export function pendingAcknowledgement(commands: PendingCommand[], id: string, item: string) {
  return commands.some(
    (c) =>
      c.kind === 'attention_ack' && c.target === experimentTarget(id) && c.payload?.id === item,
  );
}

export function withPendingAttention(
  experiments: Experiment[],
  commands: PendingCommand[],
): Experiment[] {
  return experiments.map((exp) => {
    const unread = exp.attention?.unread_report;
    if (!unread || pendingReportSeen(commands, exp.id) < unread.version) return exp;
    return { ...exp, attention: { ...exp.attention!, unread_report: null } };
  });
}

export type AttentionCounts = { needsYou: number; newReports: number; autopilot: number };

// Per project: experiments that need the owner or carry an unread report (from the experiment
// views, so a locally opened report clears at once) and unresolved Autopilot notices (from the
// `projects` view).
export function projectCounts(
  experiments: Experiment[],
  projects: Pick<Project, 'id' | 'attention'>[] = [],
): Map<string, AttentionCounts> {
  const counts = new Map<string, AttentionCounts>();
  const entry = (project: string) => {
    let found = counts.get(project);
    if (!found) counts.set(project, (found = { needsYou: 0, newReports: 0, autopilot: 0 }));
    return found;
  };
  for (const exp of experiments) {
    const attention = attentionOf(exp);
    if (!attention?.needs_you && !attention?.unread_report) continue;
    const found = entry(projectOf(exp));
    if (attention.needs_you) found.needsYou++;
    if (attention.unread_report) found.newReports++;
  }
  for (const project of projects)
    if (project.attention?.autopilot_notices)
      entry(project.id).autopilot = project.attention.autopilot_notices;
  return counts;
}

export const totalNeedsYou = (counts: Map<string, AttentionCounts>) =>
  [...counts.values()].reduce((sum, c) => sum + c.needsYou, 0);

// What needs the owner outside the view on screen: the hamburger carries a dot for it.
export function needsYouElsewhere(
  counts: Map<string, AttentionCounts>,
  view: { projectId: string; page: string; experiment?: Experiment },
) {
  let total = 0;
  for (const [project, c] of counts) {
    let here = 0;
    if (project === view.projectId) {
      if (view.page === 'experiments')
        here = view.experiment ? (attentionOf(view.experiment)?.needs_you ? 1 : 0) : c.needsYou;
      else if (view.page === 'memory') here = c.autopilot;
    }
    total += c.needsYou + c.autopilot - here;
  }
  return total;
}

export const documentTitle = (needsYou: number) =>
  needsYou > 0 ? `(${needsYou}) ExperimentTracker` : 'ExperimentTracker';

const prefix: Record<AttentionKind, string> = {
  question: 'Asks',
  approval: 'Approval needed',
  owner_turn: 'Needs you',
  plan_review: 'Plan ready for review',
  failed: 'Stopped',
  hold: 'Stopped',
  command_rejected: 'Command refused',
};

// The reason under an experiment title, e.g. "Asks: …" or "New report v3".
export function attentionReason(
  attention: Attention | null,
): { tone: 'needs' | 'unread'; label: string; text: string } | null {
  if (attention?.needs_you)
    return {
      tone: 'needs',
      label: `${prefix[attention.needs_you.kind]}:`,
      text: attention.needs_you.text,
    };
  if (attention?.unread_report)
    return { tone: 'unread', label: `New report v${attention.unread_report.version}`, text: '' };
  return null;
}

export const attentionHeading: Record<AttentionKind, string> = {
  question: 'Codex needs your answer',
  approval: 'Codex needs your decision',
  owner_turn: 'The agent needs you',
  plan_review: 'Plan ready for review',
  failed: 'Experiment stopped',
  hold: 'Experiment stopped',
  command_rejected: 'Command refused',
};

export const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

// Deep links from a push: `focus=<kind>` scrolls to the item, `report=<version>` opens it.
export function deepLink(search: string) {
  const params = new URLSearchParams(search);
  const version = Number(params.get('report'));
  return {
    experiment: params.get('experiment'),
    focus: params.get('focus'),
    report: Number.isSafeInteger(version) && version > 0 ? version : null,
  };
}

type ShownNotification = { close(): void; data?: { url?: string; experiment_id?: string | null } };

// A shown notification is stale once what it announced no longer waits: its experiment needs
// nothing (or is gone), its report was opened, or its project has no Autopilot notice left.
export function staleNotification(
  notice: ShownNotification,
  experiments: Experiment[],
  counts: Map<string, AttentionCounts>,
) {
  let link: URL;
  try {
    link = new URL(notice.data?.url || '/', 'https://app.invalid');
  } catch {
    return false;
  }
  const id = notice.data?.experiment_id || link.searchParams.get('experiment');
  if (!id) {
    const project = link.searchParams.get('project');
    if (link.searchParams.get('view') !== 'memory' || !project) return false;
    return !counts.get(project)?.autopilot;
  }
  const exp = experiments.find((e) => e.id === id);
  if (!exp) return true;
  const attention = attentionOf(exp);
  if (!attention) return false;
  const report = Number(link.searchParams.get('report'));
  if (link.searchParams.has('report'))
    return !attention.unread_report || attention.unread_report.version < report;
  if (link.searchParams.has('focus')) return !attention.needs_you;
  return !attention.needs_you && !attention.unread_report;
}
