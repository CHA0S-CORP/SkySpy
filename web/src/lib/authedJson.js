// Small JSON fetch helpers for screens that talk to the API with plain fetch
// (React Query queryFns that resolve to a fallback instead of throwing).
//
// They attach the JWT (and refresh + retry once on 401) via authFetch, and —
// unlike the ad-hoc `fetch(url)` they replace — do not swallow an auth denial
// silently: a 401/403 raises one visible notice so an empty screen is
// explained instead of looking like "no data".
import { authFetch } from './tokenRefresh';
import { toast } from '../components/v2/primitives/Toast';

// One notice per endpoint per page load (polling queries would otherwise
// re-toast on every refetch), and never more than one every few seconds.
const NOTICE_MIN_GAP_MS = 5000;
const noticedKeys = new Set();
let lastNoticeAt = 0;

function noticeKey(url) {
  return String(url).split('?')[0];
}

/** Tell the user that data was withheld for auth reasons (deduplicated). */
export function reportAuthDenied(status, url = '') {
  const key = noticeKey(url);
  if (noticedKeys.has(key)) return;
  noticedKeys.add(key);
  const now = Date.now();
  if (now - lastNoticeAt < NOTICE_MIN_GAP_MS) return;
  lastNoticeAt = now;
  toast(
    status === 403
      ? "You don't have permission to view some of this data"
      : 'Sign in to view some of this data'
  );
}

const isDenied = (status) => status === 401 || status === 403;

/**
 * GET JSON with auth. Resolves to `fallback` on any failure.
 * @template T
 * @param {string} url
 * @param {T} [fallback]
 * @param {RequestInit} [init]
 * @returns {Promise<any|T>}
 */
export async function getJsonAuthed(url, fallback = null, init = {}) {
  try {
    const res = await authFetch(url, init);
    if (!res.ok) {
      if (isDenied(res.status)) reportAuthDenied(res.status, url);
      return fallback;
    }
    const ct = res.headers.get('content-type');
    if (!ct || !ct.includes('application/json')) return fallback;
    return await res.json();
  } catch {
    return fallback;
  }
}

/**
 * POST with auth (optional JSON body). Returns the Response, or null on a
 * network error. Auth denials are reported; callers still check `res.ok`.
 * @param {string} url
 * @param {unknown} [body]
 * @returns {Promise<Response|null>}
 */
export async function postAuthed(url, body) {
  try {
    const res = await authFetch(url, {
      method: 'POST',
      ...(body !== undefined
        ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
        : {}),
    });
    if (isDenied(res.status)) reportAuthDenied(res.status, url);
    return res;
  } catch {
    return null;
  }
}

/** Test hook. */
export function _resetAuthNoticeForTests() {
  noticedKeys.clear();
  lastNoticeAt = 0;
}
