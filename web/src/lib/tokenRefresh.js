// Single source of truth for refreshing the JWT pair and for making
// authenticated fetches that survive an expired access token.
//
// Why this lives outside AuthContext: the API client (lib/api.js), the admin
// client and the plain-fetch screens all need "401 -> refresh -> retry once",
// and they have no access to React context. AuthContext delegates here too, so
// there is exactly one refresh in flight per tab.
//
// Cross-tab: the backend rotates AND blacklists refresh tokens, so two tabs
// posting the same refresh token means the loser gets a 401. Refreshes are
// therefore serialized across tabs with the Web Locks API, and the loser
// re-reads storage for the token the winner stored instead of logging out.
import { getStoredTokens, storeTokens, clearTokens } from '../contexts/auth/tokenStorage';
import { isTokenExpired } from '../contexts/auth/jwtUtils';
import { API_BASE_URL } from '../utils/config';

const LOCK_NAME = 'skyspy-token-refresh';

/** @typedef {'ok'|'invalid'|'error'|'none'} RefreshResult */

/** @type {Promise<RefreshResult>|null} */
let inflight = null;

const refreshedListeners = new Set();
const lostListeners = new Set();

function emit(listeners, payload) {
  for (const cb of listeners) {
    try {
      cb(payload);
    } catch {
      /* a listener must never break the refresh path */
    }
  }
}

/** Subscribe to "a new access token was stored". Returns an unsubscribe fn. */
export function onTokensRefreshed(cb) {
  refreshedListeners.add(cb);
  return () => refreshedListeners.delete(cb);
}

/** Subscribe to "the session is gone (refresh token rejected)". */
export function onAuthLost(cb) {
  lostListeners.add(cb);
  return () => lostListeners.delete(cb);
}

/** Run `fn` under a cross-tab lock when the browser supports it. */
function withCrossTabLock(fn) {
  const locks = typeof navigator !== 'undefined' ? navigator.locks : null;
  if (locks && typeof locks.request === 'function') {
    return locks.request(LOCK_NAME, fn);
  }
  return fn();
}

async function readJson(response) {
  const ct = response.headers?.get?.('content-type');
  if (!ct || !ct.includes('application/json')) return null;
  try {
    return await response.json();
  } catch {
    return null;
  }
}

/**
 * @param {string|null} requestedWith - refresh token seen when the refresh was requested
 * @returns {Promise<RefreshResult>}
 */
async function doRefresh(requestedWith) {
  const { accessToken, refreshToken } = getStoredTokens();
  if (!refreshToken) return 'none';

  // Another tab refreshed while we waited for the lock: adopt its tokens.
  if (requestedWith && refreshToken !== requestedWith && accessToken) {
    if (!isTokenExpired(accessToken, 0)) {
      emit(refreshedListeners, accessToken);
      return 'ok';
    }
  }

  let response;
  try {
    response = await fetch(`${API_BASE_URL}/api/v1/auth/refresh`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh: refreshToken }),
    });
  } catch {
    // Offline / DNS / connection reset: the session is still valid.
    return 'error';
  }

  if (response.ok) {
    const data = await readJson(response);
    if (!data || !data.access) return 'error';
    storeTokens(data.access, data.refresh);
    emit(refreshedListeners, data.access);
    return 'ok';
  }

  // Only the refresh endpoint itself saying "this token is no good" ends the
  // session. 429 (throttle) and 5xx (API restarting) are transient.
  if (response.status === 401 || response.status === 400) {
    const current = getStoredTokens();
    if (current.refreshToken && current.refreshToken !== refreshToken) {
      // A newer token landed in storage while our request was in flight (a tab
      // without Web Locks, or the OIDC popup). Keep it.
      if (current.accessToken) emit(refreshedListeners, current.accessToken);
      return 'ok';
    }
    clearTokens();
    emit(lostListeners, undefined);
    return 'invalid';
  }

  return 'error';
}

/**
 * Refresh the access token. Single-flight within the tab and serialized across
 * tabs.
 *   'ok'      - a fresh access token is in storage
 *   'invalid' - the refresh token was rejected; tokens were cleared
 *   'error'   - transient failure (network, 5xx, 429); tokens untouched
 *   'none'    - no refresh token stored
 * @returns {Promise<RefreshResult>}
 */
export function refreshTokens() {
  if (inflight) return inflight;
  const requestedWith = getStoredTokens().refreshToken;
  if (!requestedWith) return Promise.resolve('none');

  const run = Promise.resolve()
    .then(() => withCrossTabLock(() => doRefresh(requestedWith)))
    .catch(() => /** @type {RefreshResult} */ ('error'))
    .finally(() => {
      if (inflight === run) inflight = null;
    });
  inflight = run;
  return run;
}

function buildHeaders(headers, token) {
  const source =
    typeof Headers !== 'undefined' && headers instanceof Headers
      ? Object.fromEntries(headers.entries())
      : headers || {};
  const out = {};
  for (const [key, value] of Object.entries(source)) {
    if (key.toLowerCase() !== 'authorization') out[key] = value;
  }
  if (token) out.Authorization = `Bearer ${token}`;
  return out;
}

function isSameOrigin(input) {
  if (typeof window === 'undefined' || !window.location) return true;
  try {
    const raw = typeof input === 'string' ? input : input?.url || String(input);
    return new URL(raw, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

/**
 * `fetch` with the JWT bearer attached and one transparent retry after a 401.
 *
 * An expired bearer makes DRF's JWTAuthentication answer 401 even on public
 * endpoints, so the retry matters for anonymous-readable data too: after a
 * successful refresh the request is replayed with the new token, and after a
 * rejected refresh it is replayed without one (the anonymous view).
 *
 * @param {RequestInfo|URL} input
 * @param {RequestInit} [init]
 * @returns {Promise<Response>}
 */
export async function authFetch(input, init = {}) {
  // Never hand the bearer to another origin (e.g. a user-typed API base URL).
  if (!isSameOrigin(input)) return fetch(input, init);
  const sentToken = getStoredTokens().accessToken;
  const response = await fetch(input, { ...init, headers: buildHeaders(init.headers, sentToken) });
  if (response.status !== 401 || !sentToken) return response;

  // If storage already holds a different token, another request refreshed
  // while this one was in flight: just replay with it.
  let current = getStoredTokens().accessToken;
  if (current === sentToken) {
    const result = await refreshTokens();
    if (result === 'error') return response;
    current = getStoredTokens().accessToken;
    if (current === sentToken) return response;
  }
  return fetch(input, { ...init, headers: buildHeaders(init.headers, current) });
}

/** Test hook: drop any in-flight refresh and all listeners. */
export function _resetTokenRefreshForTests() {
  inflight = null;
  refreshedListeners.clear();
  lostListeners.clear();
}
