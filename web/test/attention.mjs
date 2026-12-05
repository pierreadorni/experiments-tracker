import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  attentionReason,
  deepLink,
  documentTitle,
  needsYouElsewhere,
  pendingAcknowledgement,
  pendingMute,
  projectCounts,
  staleNotification,
  totalNeedsYou,
  withPendingAttention,
} from '../src/attention.ts';

const question = {
  kind: 'question',
  text: 'Which dataset split?',
  id: 'request:1',
  acknowledgeable: false,
};
const stopped = { kind: 'failed', text: 'Job exited 1', id: 'failed:7', acknowledgeable: true };
const exp = (id, project, attention) => ({ id, project_id: project, attention });
const quiet = { needs_you: null, unread_report: null, muted: false };
const experiments = [
  exp('a', 'p1', { ...quiet, needs_you: question }),
  exp('b', 'p1', { ...quiet, unread_report: { version: 3 } }),
  exp('c', 'p2', { ...quiet, needs_you: stopped, unread_report: { version: 2 } }),
  exp('d', 'p2', quiet),
  { id: 'old', project_id: 'p2' }, // an older executor publishes no attention
];
const command = (kind, target, payload) => ({ request_id: kind + target, kind, target, payload });

test('opening a report clears its dot at once; an older version does not', () => {
  const seen = withPendingAttention(experiments, [
    command('report_seen', 'experiment:b', { version: 3 }),
    command('report_seen', 'experiment:c', { version: 1 }),
  ]);
  assert.equal(seen[1].attention.unread_report, null);
  assert.deepEqual(seen[2].attention.unread_report, { version: 2 });
  assert.equal(seen[2].attention.needs_you, stopped);
  assert.equal(seen[4], experiments[4]);
});

test('mute and acknowledgement wait for the saved outcome but report what is queued', () => {
  const pending = [
    command('notifications', 'experiment:a', { muted: true }),
    command('attention_ack', 'experiment:c', { id: 'failed:7' }),
  ];
  assert.equal(pendingMute(pending, 'a'), true);
  assert.equal(pendingMute(pending, 'b'), null);
  assert.equal(pendingAcknowledgement(pending, 'c', 'failed:7'), true);
  assert.equal(pendingAcknowledgement(pending, 'c', 'failed:8'), false);
});

test('counts per project include Autopilot notices; the title counts experiments only', () => {
  const counts = projectCounts(experiments, [
    { id: 'p1', attention: { needs_you: 1, unread_reports: 1, autopilot_notices: 0 } },
    { id: 'p3', attention: { needs_you: 0, unread_reports: 0, autopilot_notices: 2 } },
  ]);
  assert.deepEqual(counts.get('p1'), { needsYou: 1, newReports: 1, autopilot: 0 });
  assert.deepEqual(counts.get('p2'), { needsYou: 1, newReports: 1, autopilot: 0 });
  assert.deepEqual(counts.get('p3'), { needsYou: 0, newReports: 0, autopilot: 2 });
  assert.equal(totalNeedsYou(counts), 2);
  assert.equal(documentTitle(2), '(2) ExperimentTracker');
  assert.equal(documentTitle(0), 'ExperimentTracker');
});

test('the hamburger dot counts only what the current view does not show', () => {
  const counts = projectCounts(experiments, [
    { id: 'p1', attention: { needs_you: 0, unread_reports: 0, autopilot_notices: 1 } },
  ]);
  // p1 list shows a; p1's Autopilot notice and p2's stop are elsewhere.
  assert.equal(needsYouElsewhere(counts, { projectId: 'p1', page: 'experiments' }), 2);
  // On experiment a itself, nothing else in p1's list is hidden, but the notice still is.
  assert.equal(
    needsYouElsewhere(counts, { projectId: 'p1', page: 'experiments', experiment: experiments[0] }),
    2,
  );
  assert.equal(
    needsYouElsewhere(counts, { projectId: 'p1', page: 'experiments', experiment: experiments[1] }),
    3,
  );
  assert.equal(needsYouElsewhere(counts, { projectId: 'p1', page: 'memory' }), 2);
  assert.equal(needsYouElsewhere(counts, { projectId: 'p1', page: 'settings' }), 3);
});

test('row reasons name the thing that waits', () => {
  assert.deepEqual(attentionReason(experiments[0].attention), {
    tone: 'needs',
    label: 'Asks:',
    text: 'Which dataset split?',
  });
  assert.equal(attentionReason(experiments[2].attention).label, 'Stopped:');
  assert.deepEqual(attentionReason(experiments[1].attention), {
    tone: 'unread',
    label: 'New report v3',
    text: '',
  });
  assert.equal(attentionReason(quiet), null);
  assert.equal(attentionReason(null), null);
});

test('push deep links name the experiment and the item or report version', () => {
  assert.deepEqual(deepLink('?project=p&experiment=a&focus=question'), {
    experiment: 'a',
    focus: 'question',
    report: null,
  });
  assert.deepEqual(deepLink('?project=p&experiment=a&report=3'), {
    experiment: 'a',
    focus: null,
    report: 3,
  });
  assert.equal(deepLink('?report=x').report, null);
});

test('shown notifications close once what they announced no longer waits', () => {
  const counts = projectCounts(experiments, [
    { id: 'p3', attention: { needs_you: 0, unread_reports: 0, autopilot_notices: 1 } },
  ]);
  const notice = (url, experiment_id = null) => ({ close() {}, data: { url, experiment_id } });
  const stale = (n) => staleNotification(n, experiments, counts);
  assert.equal(stale(notice('/?project=p1&experiment=a&focus=question', 'a')), false);
  assert.equal(stale(notice('/?project=p1&experiment=b&focus=question', 'b')), true);
  assert.equal(stale(notice('/?project=p1&experiment=b&report=3', 'b')), false);
  // A newer unread report still waits; an opened one (none unread) does not.
  assert.equal(stale(notice('/?project=p1&experiment=c&report=1', 'c')), false);
  assert.equal(stale(notice('/?project=p2&experiment=d&report=1', 'd')), true);
  assert.equal(stale(notice('/?project=p1&experiment=gone&focus=failed', 'gone')), true);
  assert.equal(stale(notice('/?project=p2&experiment=old&focus=failed', 'old')), false);
  assert.equal(stale(notice('/?project=p3&view=memory')), false);
  assert.equal(stale(notice('/?project=p1&view=memory')), true);
  assert.equal(stale(notice('/')), false);
});
