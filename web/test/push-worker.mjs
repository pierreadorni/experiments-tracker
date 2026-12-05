import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import vm from 'node:vm';
const code = await readFile(new URL('../public/sw.js', import.meta.url), 'utf8');
const id = '11a87d3b-7016-4f4f-9a27-6d2d54d43dad';
function worker(existing = []) {
  const listeners = {},
    notices = [],
    navigations = [],
    badges = [];
  const client = {
    url: 'https://private.test/',
    navigate: async (url) => navigations.push(url),
    focus: async () => {},
  };
  const self = {
    location: { origin: 'https://private.test' },
    addEventListener: (event, callback) => (listeners[event] = callback),
    registration: {
      getNotifications: async ({ tag } = {}) =>
        existing.filter((n) => !tag || !n.tag || n.tag === tag),
      showNotification: async (title, options) => notices.push({ title, ...options }),
    },
    clients: { matchAll: async () => [client], openWindow: async (url) => navigations.push(url) },
    navigator: { setAppBadge: async (...count) => badges.push(count) },
  };
  vm.runInNewContext(code, { self, URL, caches: {} });
  async function push(data) {
    let pending;
    listeners.push({ data: { json: () => data }, waitUntil: (promise) => (pending = promise) });
    await pending;
  }
  async function click(data) {
    let pending,
      closed = false;
    listeners.notificationclick({
      notification: { data, close: () => (closed = true) },
      waitUntil: (promise) => (pending = promise),
    });
    await pending;
    return closed;
  }
  return { push, click, notices, navigations, badges };
}
test('one experiment tag carries quiet stage changes and explicit alerts without private fetches', async () => {
  const w = worker();
  const data = {
    experiment_id: id,
    revision: 1,
    title: 'Synthetic experiment',
    body: 'Fit · Running',
    url: `/?project=demo&experiment=${id}`,
    alert: false,
  };
  await w.push(data);
  await w.push({ ...data, revision: 2, body: 'Report ready', alert: true });
  assert.equal(w.notices[0].tag, w.notices[1].tag);
  assert.equal(w.notices[0].silent, true);
  assert.equal(w.notices[0].renotify, false);
  assert.equal(w.notices[1].silent, false);
  assert.equal(w.notices[1].renotify, true);
  assert.equal(w.notices[1].data.revision, 2);
});
test('delayed updates preserve a newer visible notification while still showing a notification', async () => {
  const w = worker([
    { title: 'Current', body: 'Report ready', data: { revision: 5, url: '/?project=demo' } },
  ]);
  await w.push({ experiment_id: id, revision: 2, title: 'Older', body: 'Training', alert: true });
  assert.equal(w.notices[0].title, 'Current');
  assert.equal(w.notices[0].data.revision, 5);
  assert.equal(w.notices[0].renotify, false);
});
test('notification click reuses an app window and refuses external navigation', async () => {
  const w = worker();
  assert.equal(await w.click({ url: `/?project=demo&experiment=${id}` }), true);
  assert.equal(w.navigations[0], `https://private.test/?project=demo&experiment=${id}`);
  await w.click({ url: 'https://evil.test/' });
  assert.equal(w.navigations.length, 1);
  await w.push({ url: 'https://evil.test/' });
  assert.equal(w.notices[0].data.url, '/');
});
test('a needs-you push flags the app icon; a new report or a quiet redisplay does not', async () => {
  const w = worker();
  const link = `/?project=demo&experiment=${id}`;
  await w.push({ experiment_id: id, revision: 1, url: `${link}&report=2`, alert: true });
  assert.equal(w.badges.length, 0);
  await w.push({ experiment_id: id, revision: 2, url: `${link}&focus=question`, alert: true });
  // No count: the open app replaces the flag with the exact needs-you count.
  assert.deepEqual(w.badges, [[]]);
  assert.equal(w.notices[1].tag, `experiment:${id}`);
  const quiet = worker([
    { title: 'Newer', body: 'Report v3 ready', data: { revision: 9, url: link } },
  ]);
  await quiet.push({ experiment_id: id, revision: 3, url: `${link}&focus=failed`, alert: true });
  assert.equal(quiet.badges.length, 0);
});
test('Autopilot notices are tagged per project and never compare revisions across projects', async () => {
  const w = worker([
    { tag: 'autopilot:first', title: 'First', body: 'Input', data: { revision: 90, url: '/' } },
  ]);
  const url = '/?project=second&view=memory';
  await w.push({
    experiment_id: '',
    key: 'autopilot:second',
    revision: 2,
    title: 'Second',
    url,
    alert: true,
  });
  assert.equal(w.notices[0].tag, 'autopilot:second');
  assert.equal(w.notices[0].title, 'Second');
  assert.equal(w.notices[0].renotify, true);
  await w.push({ experiment_id: '', key: 'other:x', revision: 1, url, alert: true });
  assert.equal(w.notices[1].tag, 'experimenttracker');
});
