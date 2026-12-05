import { useEffect, useState } from 'react';
import { api, RequestError } from './api';
import { staleNotification, type AttentionCounts } from './attention';
import type { Experiment } from './types';

// The device-wide follow key: every experiment in every project, including later ones.
const ALL = 'all';

export async function forgetNotificationDevice() {
  if (!('serviceWorker' in navigator)) return;
  const registration = await navigator.serviceWorker.getRegistration();
  const subscription = await registration?.pushManager?.getSubscription();
  if (!subscription) return;
  await api('/api/push/forget', {
    method: 'POST',
    body: JSON.stringify({ endpoint: subscription.endpoint }),
  });
  for (const notice of await registration!.getNotifications()) notice.close();
  await subscription.unsubscribe();
  await setBadge(0);
}

type BadgeNavigator = Navigator & {
  setAppBadge?: (count?: number) => Promise<void>;
  clearAppBadge?: () => Promise<void>;
};
// The installed app icon carries the needs-you count where the platform supports badges.
export async function setBadge(count: number) {
  const nav = navigator as BadgeNavigator;
  try {
    if (count > 0) await nav.setAppBadge?.(count);
    else await nav.clearAppBadge?.();
  } catch {
    // Badging is optional; a refusal (for example without notification permission) is ignored.
  }
}

// On open and when the app becomes visible: close shown notifications about something that no
// longer waits, and set the icon badge to the needs-you count.
export async function syncDeviceNotifications(
  experiments: Experiment[],
  counts: Map<string, AttentionCounts>,
  needsYou: number,
) {
  await setBadge(needsYou);
  if (!('serviceWorker' in navigator) || !window.isSecureContext) return;
  try {
    const registration = await navigator.serviceWorker.getRegistration();
    for (const notice of (await registration?.getNotifications()) || [])
      if (staleNotification(notice, experiments, counts)) notice.close();
  } catch {
    // Notifications stay as they are when the worker is unavailable.
  }
}

function installedOnIOS() {
  const ios =
    /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  return (
    !ios ||
    window.matchMedia('(display-mode: standalone)').matches ||
    Boolean((navigator as Navigator & { standalone?: boolean }).standalone)
  );
}

async function setFollow(subscription: PushSubscription, key: string, following: boolean) {
  return api<{ following: boolean }>(`/api/push/follows/${encodeURIComponent(key)}`, {
    method: 'POST',
    body: JSON.stringify({
      schema_version: 1,
      request_id: crypto.randomUUID(),
      subscription: subscription.toJSON(),
      following,
    }),
  });
}

// "Notify this device": one device-wide follow covers every experiment in every project.
export function NotifyDevice() {
  const [available, setAvailable] = useState<boolean | null>(null);
  const [publicKey, setPublicKey] = useState('');
  const [following, setFollowing] = useState(false);
  const [legacy, setLegacy] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [permission, setPermission] = useState(
    typeof Notification === 'undefined' ? 'unsupported' : Notification.permission,
  );
  const supported =
    'serviceWorker' in navigator &&
    'PushManager' in window &&
    'Notification' in window &&
    window.isSecureContext;
  useEffect(() => {
    let active = true;
    async function refresh() {
      try {
        const config = await api<{ available: boolean; public_key: string | null }>(
          '/api/push/config',
        );
        if (!active) return;
        setAvailable(config.available);
        setPublicKey(config.public_key || '');
        if (!config.available || !supported) return;
        const registration = await navigator.serviceWorker.ready;
        const subscription = await registration.pushManager.getSubscription();
        if (!subscription) return;
        if (Notification.permission === 'denied') {
          await forgetNotificationDevice();
          return;
        }
        const status = await api<{ keys: string[] }>('/api/push/follows/status', {
          method: 'POST',
          body: JSON.stringify({ endpoint: subscription.endpoint }),
        });
        if (!active) return;
        setFollowing(status.keys.includes(ALL));
        setLegacy(status.keys.filter((key) => key.startsWith('experiment:')));
      } catch (e) {
        if (!active) return;
        setAvailable(false);
        if (!(e instanceof RequestError && e.status === 404))
          setError('Could not load notification settings. Reopen Settings to retry.');
      }
    }
    void refresh();
    return () => {
      active = false;
    };
  }, [supported]);
  async function toggle(next: boolean) {
    setBusy(true);
    setError('');
    try {
      // Request permission directly from this user gesture, before awaiting network or worker readiness.
      let allowed = Notification.permission;
      if (next && allowed === 'default') allowed = await Notification.requestPermission();
      setPermission(allowed);
      if (next && allowed !== 'granted')
        throw new Error('Allow notifications in your browser or phone settings, then try again.');
      const registration = await navigator.serviceWorker.ready;
      let subscription = await registration.pushManager.getSubscription();
      if (next && !subscription) {
        const key = Uint8Array.from(
          atob(publicKey.replaceAll('-', '+').replaceAll('_', '/')),
          (c) => c.charCodeAt(0),
        );
        subscription = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: key,
        });
      }
      if (!subscription) {
        setFollowing(false);
        return;
      }
      const result = await setFollow(subscription, ALL, next);
      setFollowing(result.following);
      if (!result.following) {
        // Off means off: earlier per-experiment follows on this device stop too.
        for (const key of legacy) await setFollow(subscription, key, false);
        setLegacy([]);
        for (const notice of await registration.getNotifications()) notice.close();
        await setBadge(0);
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not update notifications. Try again.');
    } finally {
      setBusy(false);
    }
  }
  const install = supported && !installedOnIOS();
  const guidance = busy
    ? 'Updating notifications…'
    : available === null
      ? 'Checking notification settings…'
      : available === false
        ? 'Push notifications are not set up for this workspace.'
        : !supported
          ? 'Push notifications are unavailable in this browser.'
          : install
            ? 'On iPhone, add this app to your Home Screen to enable notifications.'
            : permission === 'denied'
              ? 'Notifications are blocked in your browser settings.'
              : following
                ? 'This device is notified when any experiment needs you or has a new report, except muted experiments.'
                : 'Get a notification on this device when any experiment needs you or has a new report.';
  return (
    <div className="notify-device">
      <label className="switch-field">
        <input
          type="checkbox"
          role="switch"
          checked={following}
          disabled={busy || !available || !supported || install}
          aria-describedby="notify-device-guidance"
          onChange={(event) => void toggle(event.target.checked)}
        />
        Notify this device
      </label>
      <p id="notify-device-guidance" className="muted small">
        {guidance}
      </p>
      {error && (
        <p className="notification-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
