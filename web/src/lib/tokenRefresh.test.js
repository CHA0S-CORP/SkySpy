import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
  refreshTokens,
  authFetch,
  onAuthLost,
  onTokensRefreshed,
  _resetTokenRefreshForTests,
} from './tokenRefresh';

const ACCESS = 'skyspy_access_token';
const REFRESH = 'skyspy_refresh_token';
const USER = 'skyspy_user';

function jwt(expInSeconds) {
  const b64 = (o) => btoa(JSON.stringify(o)).replace(/=+$/, '');
  const exp = Math.floor(Date.now() / 1000) + expInSeconds;
  return `${b64({ alg: 'HS256' })}.${b64({ exp })}.sig`;
}

function res(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => body,
  };
}

function authHeader(call) {
  return call[1]?.headers?.Authorization;
}

describe('tokenRefresh', () => {
  let store;
  let originalFetch;
  let originalLocalStorage;

  beforeEach(() => {
    store = new Map();
    originalLocalStorage = Object.getOwnPropertyDescriptor(window, 'localStorage');
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      value: {
        getItem: (k) => (store.has(k) ? store.get(k) : null),
        setItem: (k, v) => store.set(k, String(v)),
        removeItem: (k) => store.delete(k),
        clear: () => store.clear(),
      },
    });
    originalFetch = global.fetch;
    global.fetch = vi.fn();
    _resetTokenRefreshForTests();
  });

  afterEach(() => {
    global.fetch = originalFetch;
    if (originalLocalStorage) Object.defineProperty(window, 'localStorage', originalLocalStorage);
    vi.restoreAllMocks();
  });

  describe('refreshTokens', () => {
    it("resolves 'none' without a network call when no refresh token is stored", async () => {
      expect(await refreshTokens()).toBe('none');
      expect(global.fetch).not.toHaveBeenCalled();
    });

    it('stores the rotated pair and notifies listeners on success', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      const refreshed = vi.fn();
      onTokensRefreshed(refreshed);
      global.fetch.mockResolvedValueOnce(
        res(200, { access: 'new-access', refresh: 'new-refresh' })
      );

      expect(await refreshTokens()).toBe('ok');

      expect(store.get(ACCESS)).toBe('new-access');
      expect(store.get(REFRESH)).toBe('new-refresh');
      expect(refreshed).toHaveBeenCalledWith('new-access');
      const [url, init] = global.fetch.mock.calls[0];
      expect(url).toContain('/api/v1/auth/refresh');
      expect(JSON.parse(init.body)).toEqual({ refresh: 'old-refresh' });
      // The refresh token travels in the body only, never the URL.
      expect(url).not.toContain('old-refresh');
    });

    it('is single-flight: concurrent callers share one request', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      let release;
      global.fetch.mockReturnValueOnce(
        new Promise((resolve) => {
          release = () => resolve(res(200, { access: 'a2', refresh: 'r2' }));
        })
      );

      const calls = [refreshTokens(), refreshTokens(), refreshTokens()];
      await Promise.resolve();
      await Promise.resolve();
      release();

      expect(await Promise.all(calls)).toEqual(['ok', 'ok', 'ok']);
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it.each([401, 400])(
      'clears tokens only when the refresh endpoint answers %i',
      async (status) => {
        store.set(ACCESS, 'old-access');
        store.set(REFRESH, 'old-refresh');
        store.set(USER, '{"id":1}');
        const lost = vi.fn();
        onAuthLost(lost);
        global.fetch.mockResolvedValueOnce(res(status, { detail: 'Token is blacklisted' }));

        expect(await refreshTokens()).toBe('invalid');

        expect(store.has(ACCESS)).toBe(false);
        expect(store.has(REFRESH)).toBe(false);
        expect(store.has(USER)).toBe(false);
        expect(lost).toHaveBeenCalledTimes(1);
      }
    );

    it.each([500, 502, 503, 429])('keeps tokens on a transient %i', async (status) => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      const lost = vi.fn();
      onAuthLost(lost);
      global.fetch.mockResolvedValueOnce(res(status, {}));

      expect(await refreshTokens()).toBe('error');

      expect(store.get(ACCESS)).toBe('old-access');
      expect(store.get(REFRESH)).toBe('old-refresh');
      expect(lost).not.toHaveBeenCalled();
    });

    it('keeps tokens on a network error', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      global.fetch.mockRejectedValueOnce(new TypeError('Failed to fetch'));

      expect(await refreshTokens()).toBe('error');
      expect(store.get(REFRESH)).toBe('old-refresh');
    });

    it('can refresh again after a transient failure (in-flight slot is released)', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      global.fetch
        .mockResolvedValueOnce(res(503, {}))
        .mockResolvedValueOnce(res(200, { access: 'a2', refresh: 'r2' }));

      expect(await refreshTokens()).toBe('error');
      expect(await refreshTokens()).toBe('ok');
      expect(store.get(ACCESS)).toBe('a2');
    });

    it('does not log out when another tab stored a newer refresh token mid-request', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      const lost = vi.fn();
      onAuthLost(lost);
      global.fetch.mockImplementationOnce(async () => {
        // The other tab won the rotation while this request was in flight.
        store.set(ACCESS, 'other-tab-access');
        store.set(REFRESH, 'other-tab-refresh');
        return res(401, { detail: 'Token is blacklisted' });
      });

      expect(await refreshTokens()).toBe('ok');

      expect(store.get(ACCESS)).toBe('other-tab-access');
      expect(store.get(REFRESH)).toBe('other-tab-refresh');
      expect(lost).not.toHaveBeenCalled();
    });

    it('adopts tokens another tab stored while waiting for the cross-tab lock', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      const fresh = jwt(3600);
      const request = vi.fn(async (_name, fn) => {
        // Simulates the lock being held by another tab that refreshes first.
        store.set(ACCESS, fresh);
        store.set(REFRESH, 'other-tab-refresh');
        return fn();
      });
      const original = Object.getOwnPropertyDescriptor(navigator, 'locks');
      Object.defineProperty(navigator, 'locks', { configurable: true, value: { request } });
      try {
        expect(await refreshTokens()).toBe('ok');
      } finally {
        if (original) Object.defineProperty(navigator, 'locks', original);
        else delete navigator.locks;
      }

      expect(request).toHaveBeenCalledWith('skyspy-token-refresh', expect.any(Function));
      expect(global.fetch).not.toHaveBeenCalled();
      expect(store.get(REFRESH)).toBe('other-tab-refresh');
    });
  });

  describe('authFetch', () => {
    it('attaches the stored bearer', async () => {
      store.set(ACCESS, 'tok');
      global.fetch.mockResolvedValueOnce(res(200, {}));

      await authFetch('/api/v1/x', { headers: { 'X-Client-Id': 'c1' } });

      expect(authHeader(global.fetch.mock.calls[0])).toBe('Bearer tok');
      expect(global.fetch.mock.calls[0][1].headers['X-Client-Id']).toBe('c1');
      expect(global.fetch.mock.calls[0][0]).toBe('/api/v1/x');
    });

    it('sends no Authorization header when signed out, and does not retry a 401', async () => {
      global.fetch.mockResolvedValueOnce(res(401, {}));

      const out = await authFetch('/api/v1/x');

      expect(out.status).toBe(401);
      expect(authHeader(global.fetch.mock.calls[0])).toBeUndefined();
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('refreshes and replays exactly once on 401', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      global.fetch
        .mockResolvedValueOnce(res(401, {}))
        .mockResolvedValueOnce(res(200, { access: 'new-access', refresh: 'new-refresh' }))
        .mockResolvedValueOnce(res(200, { ok: true }));

      const out = await authFetch('/api/v1/x', { method: 'POST', body: '{"a":1}' });

      expect(out.status).toBe(200);
      expect(global.fetch).toHaveBeenCalledTimes(3);
      expect(authHeader(global.fetch.mock.calls[0])).toBe('Bearer old-access');
      expect(global.fetch.mock.calls[1][0]).toContain('/api/v1/auth/refresh');
      expect(authHeader(global.fetch.mock.calls[2])).toBe('Bearer new-access');
      expect(global.fetch.mock.calls[2][1].method).toBe('POST');
      expect(global.fetch.mock.calls[2][1].body).toBe('{"a":1}');
    });

    it('does not loop when the replay is also 401', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      global.fetch
        .mockResolvedValueOnce(res(401, {}))
        .mockResolvedValueOnce(res(200, { access: 'new-access', refresh: 'new-refresh' }))
        .mockResolvedValueOnce(res(401, {}));

      const out = await authFetch('/api/v1/x');

      expect(out.status).toBe(401);
      expect(global.fetch).toHaveBeenCalledTimes(3);
    });

    it('replays anonymously when the refresh token is rejected', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      global.fetch
        .mockResolvedValueOnce(res(401, {}))
        .mockResolvedValueOnce(res(401, {}))
        .mockResolvedValueOnce(res(200, { public: true }));

      const out = await authFetch('/api/v1/x');

      expect(out.status).toBe(200);
      expect(authHeader(global.fetch.mock.calls[2])).toBeUndefined();
      expect(store.has(ACCESS)).toBe(false);
    });

    it('returns the original 401 and keeps tokens when the refresh fails transiently', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      global.fetch.mockResolvedValueOnce(res(401, {})).mockResolvedValueOnce(res(503, {}));

      const out = await authFetch('/api/v1/x');

      expect(out.status).toBe(401);
      expect(global.fetch).toHaveBeenCalledTimes(2);
      expect(store.get(REFRESH)).toBe('old-refresh');
    });

    it('shares one refresh between concurrent 401s', async () => {
      store.set(ACCESS, 'old-access');
      store.set(REFRESH, 'old-refresh');
      let refreshCalls = 0;
      global.fetch.mockImplementation(async (url, init) => {
        if (String(url).includes('/auth/refresh')) {
          refreshCalls += 1;
          return res(200, { access: 'new-access', refresh: 'new-refresh' });
        }
        return init?.headers?.Authorization === 'Bearer new-access' ? res(200, {}) : res(401, {});
      });

      const out = await Promise.all([authFetch('/a'), authFetch('/b'), authFetch('/c')]);

      expect(out.map((r) => r.status)).toEqual([200, 200, 200]);
      expect(refreshCalls).toBe(1);
    });

    it('never sends the bearer to another origin', async () => {
      store.set(ACCESS, 'tok');
      global.fetch.mockResolvedValueOnce(res(200, {}));

      await authFetch('https://evil.example/api/v1/x');

      expect(authHeader(global.fetch.mock.calls[0])).toBeUndefined();
    });

    it('replaces a caller-supplied Authorization header regardless of case', async () => {
      store.set(ACCESS, 'tok');
      global.fetch.mockResolvedValueOnce(res(200, {}));

      await authFetch('/api/v1/x', { headers: { authorization: 'Bearer stale' } });

      const headers = global.fetch.mock.calls[0][1].headers;
      expect(headers.Authorization).toBe('Bearer tok');
      expect(headers.authorization).toBeUndefined();
    });
  });
});
