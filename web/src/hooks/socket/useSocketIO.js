/**
 * Core Socket.IO connection hook with authentication and reconnection.
 *
 * Features:
 * - Socket.IO client connection management
 * - JWT authentication via auth option
 * - Built-in reconnection with exponential backoff (handled by Socket.IO)
 * - Built-in heartbeat/ping-pong (handled by Socket.IO)
 * - Connection state tracking
 *
 * @module useSocketIO
 */

import { useState, useEffect, useRef, useCallback } from 'react';
import { io } from 'socket.io-client';
import { getAccessToken } from '../../utils/auth';

/**
 * Get the Socket.IO server URL from API base.
 *
 * @param {string} apiBase - API base URL (e.g., 'http://localhost:8000' or '')
 * @returns {string} Socket.IO server URL
 */
function getSocketIOUrl(apiBase) {
  if (apiBase) {
    try {
      const url = new URL(apiBase, window.location.origin);
      return `${url.protocol}//${url.host}`;
    } catch {
      // Fallback to current origin
      return window.location.origin;
    }
  }
  // Use current origin
  return window.location.origin;
}

/**
 * Core Socket.IO connection hook.
 *
 * @param {Object} options - Configuration options
 * @param {boolean} options.enabled - Whether to connect (default: true)
 * @param {string} options.apiBase - API base URL
 * @param {string} options.namespace - Socket.IO namespace (default: '/')
 * @param {string} options.path - Socket.IO path (default: '/socket.io')
 * @param {Object} options.auth - Additional auth data to include
 * @param {Function} options.onConnect - Connection handler
 * @param {Function} options.onDisconnect - Disconnection handler
 * @param {Function} options.onError - Error handler
 * @param {Function} options.onReconnect - Reconnection handler
 * @param {Object} options.reconnectConfig - Reconnection config override
 * @returns {Object} Socket state and methods
 */
export function useSocketIO({
  enabled = true,
  apiBase = '',
  namespace = '/',
  path = '/socket.io',
  auth = {},
  onConnect,
  onDisconnect,
  onError,
  onReconnect,
  reconnectConfig = {},
} = {}) {
  // Connection state
  const [connected, setConnected] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [error, setError] = useState(null);
  const [reconnectAttempt, setReconnectAttempt] = useState(0);
  const [isReady, setIsReady] = useState(false);

  // Refs for socket and mount state
  const socketRef = useRef(null);
  const mountedRef = useRef(true);
  const subscribersRef = useRef(new Map());
  // Store internal event handlers for cleanup
  const internalHandlersRef = useRef(null);
  const wasEnabledRef = useRef(false);

  // Store callbacks in refs to avoid stale closures
  const onConnectRef = useRef(onConnect);
  const onDisconnectRef = useRef(onDisconnect);
  const onErrorRef = useRef(onError);
  const onReconnectRef = useRef(onReconnect);
  const enabledRef = useRef(enabled);
  const apiBaseRef = useRef(apiBase);
  const namespaceRef = useRef(namespace);
  const pathRef = useRef(path);
  const authRef = useRef(auth);
  const reconnectConfigRef = useRef(reconnectConfig);

  // Keep refs in sync with props
  useEffect(() => {
    onConnectRef.current = onConnect;
    onDisconnectRef.current = onDisconnect;
    onErrorRef.current = onError;
    onReconnectRef.current = onReconnect;
  }, [onConnect, onDisconnect, onError, onReconnect]);

  useEffect(() => {
    enabledRef.current = enabled;
    apiBaseRef.current = apiBase;
    namespaceRef.current = namespace;
    pathRef.current = path;
    authRef.current = auth;
    reconnectConfigRef.current = reconnectConfig;
  }, [enabled, apiBase, namespace, path, auth, reconnectConfig]);

  /**
   * Clean up internal event handlers from socket
   */
  const cleanupInternalHandlers = useCallback(() => {
    const socket = socketRef.current;
    const handlers = internalHandlersRef.current;
    if (socket && handlers) {
      socket.off('connect', handlers.handleConnect);
      socket.off('disconnect', handlers.handleDisconnect);
      socket.off('connect_error', handlers.handleConnectError);
      socket.io?.off('reconnect_attempt', handlers.handleReconnectAttempt);
      socket.io?.off('reconnect', handlers.handleReconnect);
      socket.io?.off('reconnect_error', handlers.handleReconnectError);
      socket.io?.off('reconnect_failed', handlers.handleReconnectFailed);
    }
    internalHandlersRef.current = null;
  }, []);

  /**
   * Connect to Socket.IO server
   */
  const connect = useCallback(() => {
    if (!enabledRef.current || !mountedRef.current) {
      return;
    }
    if (socketRef.current?.connected) {
      return;
    }

    // Fully close any existing (possibly still auto-reconnecting) socket
    // before creating a new one, so it isn't orphaned with its reconnect loop
    if (socketRef.current) {
      cleanupInternalHandlers();
      socketRef.current.disconnect();
      socketRef.current = null;
    }

    const serverUrl = getSocketIOUrl(apiBaseRef.current);
    const nsPath = namespaceRef.current === '/' ? '' : namespaceRef.current;
    const fullUrl = `${serverUrl}${nsPath}`;

    // Connecting to Socket.IO server

    // Validate mount state before state updates
    if (!mountedRef.current) return;

    setConnecting(true);
    setError(null);

    try {
      // Default reconnection config
      const defaultReconnectConfig = {
        reconnection: true,
        reconnectionDelay: 1000,
        reconnectionDelayMax: 30000,
        reconnectionAttempts: Infinity,
        randomizationFactor: 0.3,
      };

      // Create socket with merged config.
      // Start on HTTP long-polling and let Engine.IO upgrade to WebSocket once
      // the session exists. A polling handshake is a single round-trip that
      // succeeds through any proxy, so the session is established BEFORE any raw
      // WebSocket is opened — this avoids the "WebSocket is closed before the
      // connection is established" warning (an immediate ws attempt racing the
      // proxy / a StrictMode double-mount) and makes every (re)connect attempt
      // use the same reliable path instead of gambling on a bare ws handshake.
      const socket = io(fullUrl, {
        path: pathRef.current,
        // Auth as a function so each (re)connection attempt reads the
        // current JWT instead of reusing a token captured at creation time
        auth: (cb) => {
          cb({
            token: getAccessToken(),
            ...authRef.current,
          });
        },
        transports: ['polling', 'websocket'],
        upgrade: true,
        ...defaultReconnectConfig,
        ...reconnectConfigRef.current,
      });

      // Validate mount state after socket creation to handle race condition
      if (!mountedRef.current) {
        socket.disconnect();
        return;
      }

      socketRef.current = socket;

      // Define event handlers so we can clean them up later
      const handleConnect = () => {
        if (!mountedRef.current) {
          socket.disconnect();
          return;
        }

        // Socket.IO connected
        setConnected(true);
        setIsReady(true);
        setConnecting(false);
        setReconnectAttempt(0);
        setError(null);

        onConnectRef.current?.();
      };

      const handleDisconnect = (reason) => {
        // Socket.IO disconnected

        if (!mountedRef.current) return;

        setConnected(false);
        setIsReady(false);

        // Notify disconnect callback
        onDisconnectRef.current?.(reason);
      };

      const handleConnectError = (err) => {
        // Transient - socket.io auto-reconnects; consumers get the error via state
        console.warn('[useSocketIO] Connection error:', err.message);

        if (!mountedRef.current) return;

        setConnecting(false);
        setError(err);

        onErrorRef.current?.(err);
      };

      const handleReconnectAttempt = (attempt) => {
        // Socket.IO reconnection attempt
        if (mountedRef.current) {
          setReconnectAttempt(attempt);
          setConnecting(true);
        }
      };

      const handleReconnect = (attempt) => {
        // Socket.IO reconnected
        if (mountedRef.current) {
          setReconnectAttempt(0);
          onReconnectRef.current?.(attempt);
        }
      };

      const handleReconnectError = (err) => {
        console.error('[useSocketIO] Reconnection error:', err.message);
        if (mountedRef.current) {
          setError(err);
        }
      };

      const handleReconnectFailed = () => {
        console.error('[useSocketIO] Reconnection failed - max attempts reached');
        if (mountedRef.current) {
          setConnecting(false);
          setError(new Error('Max reconnection attempts reached'));
        }
      };

      // Store handlers for cleanup
      internalHandlersRef.current = {
        handleConnect,
        handleDisconnect,
        handleConnectError,
        handleReconnectAttempt,
        handleReconnect,
        handleReconnectError,
        handleReconnectFailed,
      };

      // Connection events
      socket.on('connect', handleConnect);
      socket.on('disconnect', handleDisconnect);
      socket.on('connect_error', handleConnectError);

      // Reconnection events (Socket.IO handles these automatically)
      socket.io.on('reconnect_attempt', handleReconnectAttempt);
      socket.io.on('reconnect', handleReconnect);
      socket.io.on('reconnect_error', handleReconnectError);
      socket.io.on('reconnect_failed', handleReconnectFailed);

      // Re-attach any previously subscribed event handlers so consumers
      // (e.g. useSocketIOAudio) keep receiving events after a manual reconnect
      subscribersRef.current.forEach((handlers, event) => {
        handlers.forEach((handler) => {
          socket.on(event, handler);
        });
      });
    } catch (err) {
      console.error('[useSocketIO] Socket creation error:', err);
      setError(err);
      setConnecting(false);
      onErrorRef.current?.(err);
    }
  }, [cleanupInternalHandlers]); // All other values accessed via refs to avoid stale closures

  /**
   * Disconnect from Socket.IO server
   */
  const disconnect = useCallback(() => {
    if (socketRef.current) {
      cleanupInternalHandlers();
      socketRef.current.disconnect();
      socketRef.current = null;
    }
    setConnected(false);
    setIsReady(false);
    setConnecting(false);
    setReconnectAttempt(0);
  }, [cleanupInternalHandlers]);

  /**
   * Manually trigger reconnection
   */
  const reconnect = useCallback(() => {
    disconnect();
    // Small delay to allow disconnect to complete
    setTimeout(() => {
      if (mountedRef.current && enabledRef.current) {
        connect();
      }
    }, 100);
  }, [disconnect, connect]);

  /**
   * Emit an event through the socket
   *
   * @param {string} event - Event name
   * @param {any} data - Data to send
   * @param {Function} callback - Optional acknowledgment callback
   * @returns {boolean} Whether the emit was successful
   */
  const emit = useCallback((event, data, callback) => {
    if (socketRef.current?.connected) {
      if (callback) {
        socketRef.current.emit(event, data, callback);
      } else {
        socketRef.current.emit(event, data);
      }
      return true;
    }
    // Log when emit fails to help diagnose connection issues
    console.warn('[useSocketIO] Emit failed - socket not connected', {
      event,
      hasSocket: !!socketRef.current,
      socketConnected: socketRef.current?.connected,
    });
    return false;
  }, []);

  /**
   * Subscribe to a socket event
   *
   * @param {string} event - Event name
   * @param {Function} handler - Event handler
   * @returns {Function} Unsubscribe function
   */
  const on = useCallback((event, handler) => {
    if (!socketRef.current) {
      // Return no-op unsubscribe if socket not ready
      return () => {};
    }

    // off-then-on keeps attachment idempotent: after a manual reconnect,
    // connect() re-attaches subscribersRef handlers AND the consuming effect
    // re-subscribes with the same ref — without off() the handler fires twice.
    socketRef.current.off(event, handler);
    socketRef.current.on(event, handler);

    // Track subscriber for cleanup
    if (!subscribersRef.current.has(event)) {
      subscribersRef.current.set(event, new Set());
    }
    subscribersRef.current.get(event).add(handler);

    // Return unsubscribe function
    return () => {
      socketRef.current?.off(event, handler);
      subscribersRef.current.get(event)?.delete(handler);
    };
  }, []);

  /**
   * Unsubscribe from a socket event
   *
   * @param {string} event - Event name
   * @param {Function} handler - Event handler (optional, removes all if not provided)
   */
  const off = useCallback((event, handler) => {
    if (!socketRef.current) return;

    if (handler) {
      socketRef.current.off(event, handler);
      subscribersRef.current.get(event)?.delete(handler);
    } else {
      socketRef.current.off(event);
      subscribersRef.current.delete(event);
    }
  }, []);

  /**
   * Subscribe to an event once
   *
   * @param {string} event - Event name
   * @param {Function} handler - Event handler
   */
  const once = useCallback((event, handler) => {
    if (!socketRef.current) {
      console.warn('[useSocketIO] Cannot subscribe - socket not initialized');
      return;
    }
    socketRef.current.once(event, handler);
  }, []);

  // Connect on mount and when enabled changes
  useEffect(() => {
    mountedRef.current = true;
    enabledRef.current = enabled;

    if (enabled) {
      wasEnabledRef.current = true;
      connect();
    } else if (wasEnabledRef.current) {
      // Disabled after having been connected: the cleanup below tore the socket
      // down with its handlers already detached, so no 'disconnect' event fired.
      // Reset state and notify the consumer ourselves — otherwise connected /
      // isReady stay true and consumers keep stale data while switched off.
      wasEnabledRef.current = false;
      setConnected(false);
      setIsReady(false);
      setConnecting(false);
      setReconnectAttempt(0);
      onDisconnectRef.current?.('io client disconnect');
    }

    return () => {
      mountedRef.current = false;

      // Clean up all user-subscribed event listeners
      subscribersRef.current.forEach((handlers, event) => {
        handlers.forEach((handler) => {
          socketRef.current?.off(event, handler);
        });
      });
      subscribersRef.current.clear();

      // Clean up internal event handlers
      const socket = socketRef.current;
      const handlers = internalHandlersRef.current;
      if (socket && handlers) {
        socket.off('connect', handlers.handleConnect);
        socket.off('disconnect', handlers.handleDisconnect);
        socket.off('connect_error', handlers.handleConnectError);
        socket.io?.off('reconnect_attempt', handlers.handleReconnectAttempt);
        socket.io?.off('reconnect', handlers.handleReconnect);
        socket.io?.off('reconnect_error', handlers.handleReconnectError);
        socket.io?.off('reconnect_failed', handlers.handleReconnectFailed);
      }
      internalHandlersRef.current = null;

      // Disconnect socket
      if (socketRef.current) {
        socketRef.current.disconnect();
        socketRef.current = null;
      }
    };
  }, [enabled]); // Only depend on enabled - connect is stable via useCallback

  // Check if socket is actually ready (connected AND socket object exists)
  return {
    // Connection state
    socket: socketRef.current,
    connected,
    connecting,
    error,
    reconnectAttempt,
    // True only when socket is fully ready to use
    isReady,

    // Methods
    connect,
    disconnect,
    reconnect,
    emit,
    on,
    off,
    once,

    // Direct ref access for advanced use cases
    socketRef,
  };
}

export default useSocketIO;
