import { useState, useEffect, useCallback, useRef } from 'react';
import { useToastContextSafe } from './useToast';
import { inboxKey } from './useAlertInbox';

// Client-side alert sink settings, written by the Alerts screen
// ({ sound, browser }); browser push defaults to off.
const LOCAL_SINK_KEY = 'skyspy-alert-channels';

/** Whether the user enabled browser push in the Alerts settings. */
function browserPushEnabled() {
  try {
    const v = JSON.parse(localStorage.getItem(LOCAL_SINK_KEY));
    return !!(v && typeof v === 'object' && v.browser);
  } catch {
    return false;
  }
}

// Helper to safely parse JSON from fetch response
const safeJson = async (res) => {
  if (!res.ok) return null;
  const ct = res.headers.get('content-type');
  if (!ct || !ct.includes('application/json')) return null;
  try {
    return await res.json();
  } catch {
    return null;
  }
};

// Alert severity levels and their configuration
const SEVERITY_CONFIG = {
  critical: {
    sound: '/static/sounds/alert-critical.mp3',
    duration: 0, // Manual dismiss required
    priority: 3,
  },
  high: {
    sound: '/static/sounds/alert-high.mp3',
    duration: 8000,
    priority: 2,
  },
  medium: {
    sound: '/static/sounds/alert-medium.mp3',
    duration: 5000,
    priority: 1,
  },
  low: {
    sound: '/static/sounds/alert-low.mp3',
    duration: 5000,
    priority: 0,
  },
  info: {
    sound: '/static/sounds/alert-info.mp3',
    duration: 5000,
    priority: 0,
  },
};

// Default sound for alerts without specific severity
const DEFAULT_ALERT_SOUND = '/static/sounds/alert-default.mp3';

// Storage key for unacknowledged alerts
const UNACKED_ALERTS_KEY = 'unacknowledged-alerts';

/**
 * Custom hook for managing real-time alert notifications
 * Handles WebSocket subscription, toast notifications, sound alerts,
 * and unacknowledged alert count tracking.
 *
 * @param {Object} options - Configuration options (all optional)
 * @param {Object} options.toast - Toast context (will use useToastContext if not provided)
 * @param {Function} options.onNavigateToAlerts - Callback to navigate to alerts history
 * @param {string} options.apiBase - API base URL for fetching unacknowledged count
 * @param {Function} options.wsRequest - WebSocket request function
 * @param {boolean} options.wsConnected - WebSocket connection status
 * @param {boolean} options.soundEnabled - Whether to play alert sounds (default: true)
 * @returns {Object} Alert notification state and functions
 */
export function useAlertNotifications(options = {}) {
  const {
    toast: toastProp,
    onNavigateToAlerts,
    apiBase,
    wsRequest,
    wsConnected,
    soundEnabled = true,
  } = options;

  // Use toast context if not provided as prop (safe version returns null if not in provider)
  const toastContext = useToastContextSafe();
  const toast = toastProp || toastContext;
  const [unacknowledgedCount, setUnacknowledgedCount] = useState(0);
  const [recentAlerts, setRecentAlerts] = useState([]);
  const mountedRef = useRef(true);
  const audioRef = useRef(null);
  const lastFetchRef = useRef(0);

  // Load unacknowledged alerts from localStorage on mount
  useEffect(() => {
    mountedRef.current = true;
    try {
      const stored = localStorage.getItem(UNACKED_ALERTS_KEY);
      if (stored) {
        const alerts = JSON.parse(stored);
        if (Array.isArray(alerts)) {
          setUnacknowledgedCount(alerts.length);
          setRecentAlerts(alerts.slice(0, 20));
        }
      }
    } catch (e) {
      console.warn('Failed to load unacknowledged alerts from localStorage:', e);
    }

    return () => {
      mountedRef.current = false;
    };
  }, []);

  /**
   * Fetch unacknowledged alert count from API
   */
  const fetchUnacknowledgedCount = useCallback(async () => {
    const now = Date.now();
    if (now - lastFetchRef.current < 5000) return;

    // Set a temporary lock
    const fetchId = now;
    lastFetchRef.current = fetchId;

    try {
      // The alert-history list endpoint reports the total matching count
      // (unpaginated {count} / paginated count). There is no WS 'alert-count'
      // request type and no /alerts/count route, so always use REST here.
      let data;
      if (apiBase) {
        const res = await fetch(`${apiBase}/api/v1/alerts/history/?acknowledged=false&hours=720`);
        data = await safeJson(res);
      }

      // Only update if we're still the latest fetch
      if (lastFetchRef.current === fetchId && data && typeof data.count === 'number') {
        setUnacknowledgedCount(data.count);
      }
    } catch (err) {
      console.error('Failed to fetch count:', err);
    }
  }, [apiBase, wsRequest, wsConnected]);

  // Fetch count on mount and when connection changes
  useEffect(() => {
    if (wsConnected || apiBase) {
      fetchUnacknowledgedCount();
    }
  }, [wsConnected, apiBase, fetchUnacknowledgedCount]);

  // Periodically refresh the count
  useEffect(() => {
    const interval = setInterval(() => {
      fetchUnacknowledgedCount();
    }, 30000); // Every 30 seconds

    return () => clearInterval(interval);
  }, [fetchUnacknowledgedCount]);

  /**
   * Play alert sound based on severity
   */
  const playAlertSound = useCallback(
    (severity) => {
      if (!soundEnabled) return;

      try {
        const config = SEVERITY_CONFIG[severity] || {};
        const soundUrl = config.sound || DEFAULT_ALERT_SOUND;

        // Create audio element if needed
        if (!audioRef.current) {
          audioRef.current = new Audio();
          audioRef.current.volume = 0.5;
        }

        // Play sound
        audioRef.current.src = soundUrl;
        audioRef.current.play().catch((err) => {
          // Silently fail if autoplay is blocked
          console.debug('Alert sound blocked:', err.message);
        });
      } catch (err) {
        console.warn('Failed to play alert sound:', err.message);
      }
    },
    [soundEnabled]
  );

  /**
   * Show toast notification for a triggered alert
   */
  const showAlertToast = useCallback(
    (alertData) => {
      if (!toast) return;

      const severity = alertData.severity || alertData.priority || 'info';
      const config = SEVERITY_CONFIG[severity] || SEVERITY_CONFIG.info;
      const ruleName = alertData.rule_name || 'Alert';
      const aircraft = alertData.callsign || alertData.hex || alertData.icao || 'Unknown';
      const message = `${ruleName}: ${aircraft}`;

      // Map severity to toast type
      let toastType = 'info';
      if (severity === 'critical' || severity === 'emergency') {
        toastType = 'error';
      } else if (severity === 'high' || severity === 'warning') {
        toastType = 'warning';
      }

      // Show toast with appropriate duration and click handler to navigate to alerts
      const toastId = toast.addToast(message, toastType, config.duration, {
        onClick: onNavigateToAlerts,
        actionLabel: 'View Alerts',
        onAction: onNavigateToAlerts,
      });

      return toastId;
    },
    [toast, onNavigateToAlerts]
  );

  /**
   * Handle incoming alert:triggered event (internal implementation)
   */
  const handleAlertTriggeredInternal = useCallback(
    (alertData) => {
      if (!mountedRef.current) return;

      // Update unacknowledged count
      setUnacknowledgedCount((prev) => prev + 1);

      // Add to recent alerts
      const newAlert = {
        ...alertData,
        id: alertData.id || Date.now(),
        triggered_at: alertData.triggered_at || new Date().toISOString(),
      };

      setRecentAlerts((prev) => {
        const updated = [newAlert, ...prev].slice(0, 20);
        // Persist to localStorage
        try {
          localStorage.setItem(UNACKED_ALERTS_KEY, JSON.stringify(updated));
        } catch (e) {
          // Ignore storage errors
        }
        return updated;
      });

      // Show toast notification
      showAlertToast(alertData);

      // Play alert sound
      playAlertSound(alertData.severity || alertData.priority);

      // Show browser notification only when the user's Alerts "browser push"
      // setting is on (permission alone is not consent — it may have been
      // granted before the toggle was switched off).
      if (
        browserPushEnabled() &&
        typeof Notification !== 'undefined' &&
        Notification.permission === 'granted'
      ) {
        const severity = alertData.severity || alertData.priority || 'info';
        new Notification(alertData.rule_name || 'SkySpy Alert', {
          body:
            alertData.message || `Aircraft ${alertData.callsign || alertData.hex} triggered alert`,
          icon: '/static/favicon.svg',
          // Same tag the Alerts screen uses for its own push, so the browser
          // collapses the two into one notification when that screen is open.
          tag: `alert-${inboxKey(alertData)}`,
          requireInteraction: severity === 'critical' || severity === 'emergency',
        });
      }
    },
    [showAlertToast, playAlertSound]
  );

  // Listen for WebSocket alert events via custom event
  useEffect(() => {
    // Use effect-local cleanup flag to prevent race condition where
    // handler fires after cleanup but before event listener is removed
    let isCleanedUp = false;

    const handleAlertEvent = (event) => {
      // Check both cleanup flag and mount state to handle all race conditions
      if (isCleanedUp || !mountedRef.current) return;
      if (event.detail) {
        handleAlertTriggeredInternal(event.detail);
      }
    };

    window.addEventListener('skyspy:alert:triggered', handleAlertEvent);

    return () => {
      isCleanedUp = true;
      window.removeEventListener('skyspy:alert:triggered', handleAlertEvent);
    };
  }, [handleAlertTriggeredInternal]);

  // Public handler that can be called externally
  const handleAlertTriggered = handleAlertTriggeredInternal;

  /**
   * Mark an alert as acknowledged
   */
  const acknowledgeAlert = useCallback(
    async (alertId) => {
      try {
        // Update local state
        setRecentAlerts((prev) => {
          const updated = prev.filter((a) => a.id !== alertId);
          try {
            localStorage.setItem(UNACKED_ALERTS_KEY, JSON.stringify(updated));
          } catch (e) {
            // Ignore
          }
          return updated;
        });
        setUnacknowledgedCount((prev) => Math.max(0, prev - 1));

        // Persist to server. There is no WS 'acknowledge-alert' request type,
        // so always POST the acknowledge action (otherwise the ack was only
        // ever local and the alert reappeared unacknowledged after reload).
        if (apiBase) {
          await fetch(`${apiBase}/api/v1/alerts/history/${alertId}/acknowledge/`, {
            method: 'POST',
          });
        }
      } catch (err) {
        console.error('Failed to acknowledge alert:', err);
      }
    },
    [apiBase]
  );

  /**
   * Mark all alerts as acknowledged
   */
  const acknowledgeAll = useCallback(async () => {
    try {
      // Clear local state
      setRecentAlerts([]);
      setUnacknowledgedCount(0);
      localStorage.removeItem(UNACKED_ALERTS_KEY);

      // Persist to server. There is no WS 'acknowledge-all-alerts' request
      // type, so always POST the acknowledge-all action.
      if (apiBase) {
        await fetch(`${apiBase}/api/v1/alerts/history/acknowledge-all/`, {
          method: 'POST',
        });
      }
    } catch (err) {
      console.error('Failed to acknowledge all alerts:', err);
    }
  }, [apiBase]);

  /**
   * Request browser notification permission
   */
  const requestNotificationPermission = useCallback(async () => {
    if (typeof Notification === 'undefined') {
      return 'unsupported';
    }
    if (Notification.permission === 'granted') {
      return 'granted';
    }
    if (Notification.permission === 'denied') {
      return 'denied';
    }
    return await Notification.requestPermission();
  }, []);

  /**
   * Get notification permission status
   */
  const getNotificationPermission = useCallback(() => {
    if (typeof Notification === 'undefined') {
      return 'unsupported';
    }
    return Notification.permission;
  }, []);

  return {
    // State
    unacknowledgedCount,
    recentAlerts,

    // Actions
    handleAlertTriggered,
    acknowledgeAlert,
    acknowledgeAll,
    markAllAsRead: acknowledgeAll, // Alias for convenience
    fetchUnacknowledgedCount,

    // Browser notifications
    requestNotificationPermission,
    getNotificationPermission,

    // Sound control
    playAlertSound,
  };
}

export default useAlertNotifications;
