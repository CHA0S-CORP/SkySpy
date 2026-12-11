/**
 * Authentication Context for SkySpy
 *
 * Provides:
 * - Authentication state management
 * - Login/logout functionality
 * - Token refresh
 * - Permission checking
 * - OIDC integration
 */
import {
  createContext,
  useContext,
  useState,
  useEffect,
  useCallback,
  useRef,
  useMemo,
} from 'react';
import { getConfig } from '../utils/config';
import {
  ACCESS_TOKEN_KEY,
  REFRESH_TOKEN_KEY,
  getStoredTokens,
  storeTokens,
  clearTokens,
  getStoredUser,
  storeUser,
} from './auth/tokenStorage';
import { parseJwt, isTokenExpired } from './auth/jwtUtils';
import { safeJson, createUserData, createDefaultConfig } from './auth/apiHelpers';
import { refreshTokens, onAuthLost } from '../lib/tokenRefresh';
import { queryClient } from '../providers/QueryProvider';

// Largest delay setTimeout honours (larger values overflow and fire at once).
const MAX_TIMER_MS = 2 ** 31 - 1;
// Backoff for retrying a refresh that failed transiently (network / 5xx / 429).
const RETRY_DELAYS_MS = [5000, 15000, 30000, 60000];

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [status, setStatus] = useState('loading'); // 'loading' | 'anonymous' | 'authenticated'
  const [user, setUser] = useState(null);
  const [config, setConfig] = useState(createDefaultConfig(true));
  const [error, setError] = useState(null);

  const refreshTimeoutRef = useRef(null);
  const retryTimeoutRef = useRef(null);
  const retryAttemptRef = useRef(0);
  const oidcPopupRef = useRef(null);
  const oidcCleanupRef = useRef(null);
  const refreshAccessTokenRef = useRef(null);
  const restoreSessionRef = useRef(null);
  const apiBaseUrl = getConfig().apiBaseUrl;

  /**
   * Make authenticated API request
   */
  const authFetch = useCallback(async (url, options = {}) => {
    const { accessToken } = getStoredTokens();

    const headers = {
      'Content-Type': 'application/json',
      ...options.headers,
    };

    if (accessToken) {
      headers['Authorization'] = `Bearer ${accessToken}`;
    }

    const response = await fetch(url, {
      ...options,
      headers,
    });

    if (response.status === 401) {
      const refreshed = await refreshAccessTokenRef.current?.();
      if (refreshed) {
        const newTokens = getStoredTokens();
        headers['Authorization'] = `Bearer ${newTokens.accessToken}`;
        return fetch(url, { ...options, headers });
      }
    }

    return response;
  }, []);

  /**
   * Schedule token refresh before expiration
   */
  const scheduleTokenRefresh = useCallback((token) => {
    if (refreshTimeoutRef.current) {
      clearTimeout(refreshTimeoutRef.current);
      refreshTimeoutRef.current = null;
    }

    const payload = parseJwt(token);
    if (!payload || !payload.exp) return;

    const expiresAt = payload.exp * 1000;
    // Delays above 2^31-1 ms overflow and fire immediately — clamp.
    const refreshIn = Math.min(expiresAt - Date.now() - 30000, MAX_TIMER_MS);

    if (refreshIn > 0) {
      refreshTimeoutRef.current = setTimeout(() => {
        refreshAccessTokenRef.current?.();
      }, refreshIn);
    }
  }, []);

  /**
   * Refresh the access token. Single-flight per tab and serialized across tabs
   * (see lib/tokenRefresh). Only a rejection from the refresh endpoint itself
   * ends the session; network errors, 5xx and 429 keep the tokens and retry
   * with backoff, so a waking laptop or a restarting API doesn't strand the app
   * on an expired bearer.
   */
  const refreshAccessToken = useCallback(async () => {
    const result = await refreshTokens();

    if (result === 'ok') {
      retryAttemptRef.current = 0;
      if (retryTimeoutRef.current) {
        clearTimeout(retryTimeoutRef.current);
        retryTimeoutRef.current = null;
      }
      const { accessToken } = getStoredTokens();
      if (accessToken) scheduleTokenRefresh(accessToken);
      return true;
    }

    if (result === 'invalid') {
      setUser(null);
      setStatus('anonymous');
      return false;
    }

    if (result === 'error' && !retryTimeoutRef.current) {
      const delay = RETRY_DELAYS_MS[Math.min(retryAttemptRef.current, RETRY_DELAYS_MS.length - 1)];
      retryAttemptRef.current += 1;
      retryTimeoutRef.current = setTimeout(async () => {
        retryTimeoutRef.current = null;
        const ok = await refreshAccessTokenRef.current?.();
        if (ok) restoreSessionRef.current?.();
      }, delay);
    }

    return false;
  }, [scheduleTokenRefresh]);

  // Keep ref in sync with refreshAccessToken
  useEffect(() => {
    refreshAccessTokenRef.current = refreshAccessToken;
  }, [refreshAccessToken]);

  /**
   * Fetch auth configuration from server
   */
  const fetchAuthConfig = useCallback(async () => {
    try {
      const response = await fetch(`${apiBaseUrl}/api/v1/auth/config`);
      if (!response.ok) throw new Error('Failed to fetch auth config');

      const contentType = response.headers.get('content-type');
      if (!contentType || !contentType.includes('application/json')) {
        throw new Error('Auth config endpoint returned non-JSON response');
      }

      const data = await response.json();
      setConfig({
        authEnabled: data.auth_enabled,
        authMode: data.auth_mode,
        publicMode: data.auth_mode === 'public',
        oidcEnabled: data.oidc_enabled,
        oidcProviderName: data.oidc_provider_name,
        localAuthEnabled: data.local_auth_enabled,
        apiKeyEnabled: data.api_key_enabled,
        devMode: data.dev_mode || false,
        mapClusterZoomThreshold: data.map_cluster_zoom_threshold ?? 8,
        features: data.features || {},
      });
      return data;
    } catch {
      setConfig(createDefaultConfig(false));
      return { auth_enabled: false };
    }
  }, [apiBaseUrl]);

  /**
   * Fetch current user profile
   */
  const fetchProfile = useCallback(async () => {
    try {
      const response = await authFetch(`${apiBaseUrl}/api/v1/auth/profile`);
      if (!response.ok) throw new Error('Failed to fetch profile');

      const data = await safeJson(response);
      if (!data) throw new Error('Invalid response');

      const userData = createUserData(data);
      setUser(userData);
      storeUser(userData);
      return userData;
    } catch (err) {
      console.error('Failed to fetch profile:', err);
      return null;
    }
  }, [apiBaseUrl, authFetch]);

  /**
   * After an interactive login (password or OIDC), reload so every Socket.IO
   * connection + query re-establishes under the new JWT. Deferred a tick so the
   * token/user writes to localStorage flush before re-initialization.
   */
  const finishInteractiveLogin = useCallback(() => {
    setTimeout(() => window.location.reload(), 50);
  }, []);

  /**
   * Login with username and password
   */
  const login = useCallback(
    async (username, password) => {
      setError(null);
      try {
        const response = await fetch(`${apiBaseUrl}/api/v1/auth/login`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ username, password }),
        });

        const data = await safeJson(response);
        if (!response.ok) throw new Error(data?.error || 'Login failed');
        if (!data) throw new Error('Invalid response');

        storeTokens(data.access, data.refresh);
        const userData = createUserData(data.user);
        setUser(userData);
        storeUser(userData);
        setStatus('authenticated');
        scheduleTokenRefresh(data.access);

        // The live map/list is Socket.IO-fed and the socket was opened
        // anonymously (unauthorized for gated data in hybrid mode). Reload so
        // every socket + query re-establishes with the JWT and data shows
        // immediately instead of only after a manual refresh.
        finishInteractiveLogin();
        return { success: true };
      } catch (err) {
        setError(err.message);
        return { success: false, error: err.message };
      }
    },
    [apiBaseUrl, scheduleTokenRefresh]
  );

  /**
   * Logout
   */
  const logout = useCallback(async () => {
    try {
      // Plain fetch, no refresh-and-retry: a 401 retry would rotate the refresh
      // token and then blacklist the OLD one, leaving the new one alive.
      const { accessToken, refreshToken } = getStoredTokens();
      await fetch(`${apiBaseUrl}/api/v1/auth/logout`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
        },
        body: JSON.stringify({ refresh: refreshToken }),
      });
    } catch (err) {
      console.error('Logout request failed:', err);
    }

    clearTokens();
    setUser(null);
    setStatus('anonymous');

    if (refreshTimeoutRef.current) {
      clearTimeout(refreshTimeoutRef.current);
      refreshTimeoutRef.current = null;
    }
    if (retryTimeoutRef.current) {
      clearTimeout(retryTimeoutRef.current);
      retryTimeoutRef.current = null;
    }

    // Tear down everything that was established under the old identity: drop
    // cached owner-scoped query data now, then reload so every Socket.IO
    // connection (authenticated once, at connect) re-opens anonymously. Mirrors
    // the reload after login.
    try {
      queryClient.clear();
    } catch {
      /* cache teardown is best-effort */
    }
    finishInteractiveLogin();
  }, [apiBaseUrl, finishInteractiveLogin]);

  /**
   * Start OIDC login flow
   */
  const loginWithOIDC = useCallback(async () => {
    try {
      const response = await fetch(`${apiBaseUrl}/api/v1/auth/oidc/authorize`);
      const data = await safeJson(response);
      if (!response.ok || !data) {
        throw new Error('Failed to get OIDC authorization URL');
      }

      const popup = window.open(
        data.authorization_url,
        'oidc_login',
        'width=500,height=600,menubar=no,toolbar=no'
      );

      if (!popup) {
        throw new Error('Popup blocked by browser. Please allow popups and try again.');
      }

      oidcPopupRef.current = popup;

      return new Promise((resolve, reject) => {
        let timeoutId = null;
        let popupCheckInterval = null;
        let isCleanedUp = false;
        let broadcastChannel = null;

        const cleanup = () => {
          if (isCleanedUp) return;
          isCleanedUp = true;
          window.removeEventListener('message', handleMessage);
          if (broadcastChannel) {
            try {
              broadcastChannel.close();
            } catch {
              /* noop */
            }
            broadcastChannel = null;
          }
          if (timeoutId) clearTimeout(timeoutId);
          if (popupCheckInterval) clearInterval(popupCheckInterval);
          oidcCleanupRef.current = null;
          oidcPopupRef.current = null;
        };

        oidcCleanupRef.current = cleanup;

        // Shared completion path for both transports. The main window keeps its
        // `popup` handle from window.open even when the popup's own opener is
        // severed by the IdP's COOP, so we close it from here on success.
        const complete = (payload) => {
          if (isCleanedUp) return;
          cleanup();
          if (payload && payload.access) {
            storeTokens(payload.access, payload.refresh);
            const userData = createUserData(payload.user);
            setUser(userData);
            storeUser(userData);
            setStatus('authenticated');
            scheduleTokenRefresh(payload.access);
            try {
              if (popup && !popup.closed) popup.close();
            } catch {
              /* noop */
            }
            resolve({ success: true });
            // Reload so sockets/queries re-establish with the JWT (see
            // finishInteractiveLogin) — otherwise data only shows after a
            // manual refresh.
            finishInteractiveLogin();
          } else {
            reject(new Error('OIDC authentication failed'));
          }
        };

        const handleMessage = (event) => {
          if (isCleanedUp) return;
          // Validate origin to prevent malicious postMessage attacks
          // apiBaseUrl is '' (same-origin) in the browser build, and
          // `new URL('')` throws — resolve it against the page origin.
          let expectedOrigin = window.location.origin;
          try {
            expectedOrigin = new URL(apiBaseUrl || '/', window.location.origin).origin;
          } catch {
            /* keep same-origin */
          }
          if (event.origin !== expectedOrigin && event.origin !== window.location.origin) {
            return;
          }
          if (event.data && event.data.type === 'oidc_callback') {
            complete(event.data);
          }
        };

        window.addEventListener('message', handleMessage);

        // Primary transport: BroadcastChannel is same-origin only (so it needs
        // no origin check) and survives opener severance from cross-origin IdP
        // navigation, unlike window.opener.postMessage.
        try {
          broadcastChannel = new BroadcastChannel('skyspy_oidc');
          broadcastChannel.onmessage = (event) => {
            if (event.data && event.data.type === 'oidc_callback') {
              complete(event.data);
            }
          };
        } catch {
          broadcastChannel = null;
        }

        popupCheckInterval = setInterval(() => {
          if (isCleanedUp) return;
          if (popup && popup.closed) {
            cleanup();
            reject(new Error('OIDC login cancelled'));
          }
        }, 500);

        timeoutId = setTimeout(() => {
          if (isCleanedUp) return;
          cleanup();
          if (popup && !popup.closed) popup.close();
          reject(new Error('OIDC login timed out'));
        }, 300000);
      });
    } catch (err) {
      setError(err.message);
      return { success: false, error: err.message };
    }
  }, [apiBaseUrl, scheduleTokenRefresh]);

  /**
   * Check if user has a specific permission
   */
  const hasPermission = useCallback(
    (permission) => {
      if (!config.authEnabled || config.publicMode) return true;
      if (!user) return false;
      return user.permissions.includes(permission);
    },
    [config.authEnabled, config.publicMode, user]
  );

  /**
   * Check if user has any of the specified permissions
   */
  const hasAnyPermission = useCallback(
    (permissions) => {
      if (!config.authEnabled || config.publicMode) return true;
      if (!user) return false;
      return permissions.some((p) => user.permissions.includes(p));
    },
    [config.authEnabled, config.publicMode, user]
  );

  /**
   * Check if user has all specified permissions
   */
  const hasAllPermissions = useCallback(
    (permissions) => {
      if (!config.authEnabled || config.publicMode) return true;
      if (!user) return false;
      return permissions.every((p) => user.permissions.includes(p));
    },
    [config.authEnabled, config.publicMode, user]
  );

  /**
   * Check if a feature is accessible
   */
  const canAccessFeature = useCallback(
    (feature, action = 'read') => {
      if (!config.authEnabled || config.publicMode) return true;

      const featureConfig = config.features[feature];
      if (!featureConfig) return status === 'authenticated';
      if (!featureConfig.is_enabled) return false;

      const accessLevel =
        action === 'write' ? featureConfig.write_access : featureConfig.read_access;
      if (accessLevel === 'public') return true;
      if (accessLevel === 'authenticated') return status === 'authenticated';

      const permissionSuffix = action === 'write' ? 'edit' : 'view';
      return hasPermission(`${feature}.${permissionSuffix}`);
    },
    [config, status, hasPermission]
  );

  /**
   * Get access token for WebSocket connections
   */
  const getAccessToken = useCallback(() => {
    const { accessToken } = getStoredTokens();
    if (accessToken && !isTokenExpired(accessToken)) return accessToken;
    return null;
  }, []);

  // Initialize auth state on mount
  useEffect(() => {
    const initAuth = async () => {
      const authConfig = await fetchAuthConfig();

      if (authConfig && !authConfig.auth_enabled) {
        setStatus('anonymous');
        return;
      }

      const { accessToken, refreshToken } = getStoredTokens();

      if (!accessToken && !refreshToken) {
        setStatus('anonymous');
        return;
      }

      if (accessToken && !isTokenExpired(accessToken)) {
        const storedUser = getStoredUser();
        if (storedUser) {
          setUser(storedUser);
          setStatus('authenticated');
          scheduleTokenRefresh(accessToken);
          // One-time reconcile for sessions cached before newer identity fields
          // existed. `createUserData` always sets `isSuperuser` (to false for a
          // normal user), so a stored user MISSING the key predates that change —
          // e.g. a pre-change admin whose cached perms are empty, which would
          // otherwise hide every permission-gated nav item until re-login. Refresh
          // from the server; fetchProfile leaves the painted user intact on failure.
          if (storedUser.isSuperuser === undefined) {
            fetchProfile();
          }
        } else {
          const profile = await fetchProfile();
          if (profile) {
            setStatus('authenticated');
            scheduleTokenRefresh(accessToken);
          } else {
            setStatus('anonymous');
          }
        }
        return;
      }

      if (refreshToken) {
        const refreshed = await refreshAccessToken();
        if (refreshed) {
          const profile = await fetchProfile();
          setStatus(profile ? 'authenticated' : 'anonymous');
        } else {
          setStatus('anonymous');
        }
        return;
      }

      setStatus('anonymous');
    };

    initAuth();

    return () => {
      if (refreshTimeoutRef.current) clearTimeout(refreshTimeoutRef.current);
      if (retryTimeoutRef.current) clearTimeout(retryTimeoutRef.current);
      if (oidcCleanupRef.current) oidcCleanupRef.current();
      if (oidcPopupRef.current && !oidcPopupRef.current.closed) oidcPopupRef.current.close();
    };
  }, [fetchAuthConfig, fetchProfile, refreshAccessToken, scheduleTokenRefresh]);

  // After a refresh that first failed transiently finally succeeds, bring the
  // React state back in line with the (still valid) stored session.
  const restoreSession = useCallback(async () => {
    const storedUser = getStoredUser();
    if (storedUser) {
      setUser(storedUser);
      setStatus('authenticated');
      return;
    }
    const profile = await fetchProfile();
    if (profile) setStatus('authenticated');
  }, [fetchProfile]);

  useEffect(() => {
    restoreSessionRef.current = restoreSession;
  }, [restoreSession]);

  // Stay in sync with refreshes that happen outside this provider: the API
  // client's own 401 handling (lib/tokenRefresh), and other tabs.
  useEffect(() => {
    const offLost = onAuthLost(() => {
      if (refreshTimeoutRef.current) clearTimeout(refreshTimeoutRef.current);
      refreshTimeoutRef.current = null;
      setUser(null);
      setStatus('anonymous');
    });

    const onStorage = (e) => {
      if (e.key === ACCESS_TOKEN_KEY && e.newValue) {
        // Another tab rotated the pair — follow its expiry instead of racing it.
        scheduleTokenRefresh(e.newValue);
      } else if (e.key === REFRESH_TOKEN_KEY && !e.newValue) {
        // Signed out (or session rejected) in another tab.
        if (refreshTimeoutRef.current) clearTimeout(refreshTimeoutRef.current);
        refreshTimeoutRef.current = null;
        setUser(null);
        setStatus((s) => (s === 'loading' ? s : 'anonymous'));
      }
    };

    // Network came back: don't wait out the backoff if the token already lapsed.
    const onOnline = () => {
      const { accessToken, refreshToken } = getStoredTokens();
      if (refreshToken && isTokenExpired(accessToken)) {
        refreshAccessTokenRef.current?.().then((ok) => {
          if (ok) restoreSessionRef.current?.();
        });
      }
    };

    window.addEventListener('storage', onStorage);
    window.addEventListener('online', onOnline);
    return () => {
      offLost();
      window.removeEventListener('storage', onStorage);
      window.removeEventListener('online', onOnline);
    };
  }, [scheduleTokenRefresh]);

  const clearError = useCallback(() => setError(null), []);

  const value = useMemo(
    () => ({
      status,
      user,
      config,
      error,
      isLoading: status === 'loading',
      isAuthenticated: status === 'authenticated',
      isAnonymous: status === 'anonymous',
      login,
      logout,
      loginWithOIDC,
      refreshAccessToken,
      authFetch,
      hasPermission,
      hasAnyPermission,
      hasAllPermissions,
      canAccessFeature,
      getAccessToken,
      clearError,
    }),
    [
      status,
      user,
      config,
      error,
      login,
      logout,
      loginWithOIDC,
      refreshAccessToken,
      authFetch,
      hasPermission,
      hasAnyPermission,
      hasAllPermissions,
      canAccessFeature,
      getAccessToken,
      clearError,
    ]
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

/**
 * Hook to use auth context
 */
export function useAuth() {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return context;
}

export default AuthContext;
