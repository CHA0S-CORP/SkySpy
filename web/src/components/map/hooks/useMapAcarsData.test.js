import { renderHook, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { useMapAcarsData } from './useMapAcarsData';

describe('useMapAcarsData', () => {
  let mockFetch;
  let mockWsRequest;

  beforeEach(() => {
    mockFetch = vi.fn();
    global.fetch = mockFetch;
    mockWsRequest = vi.fn();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.clearAllTimers();
  });

  const baseProps = {
    wsAcarsMessages: [],
    showAcarsPanel: false,
    config: { apiBaseUrl: 'http://localhost:8000' },
    aircraft: [],
  };

  it('loads ACARS status over HTTP even when the socket is connected', async () => {
    // Regression: there is no WS 'acars-status' request type; the WS attempt
    // rejected/returned early and the HTTP fallback was gated on !wsConnected,
    // so status never loaded while the socket was up.
    mockFetch.mockResolvedValue({
      ok: true,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: () => Promise.resolve({ enabled: true, message_count: 7 }),
    });

    const { result } = renderHook(() =>
      useMapAcarsData({
        ...baseProps,
        wsConnected: true,
        wsRequest: mockWsRequest,
      })
    );

    await waitFor(() => {
      expect(result.current.acarsStatus).toEqual({ enabled: true, message_count: 7 });
    });

    expect(mockWsRequest).not.toHaveBeenCalledWith('acars-status', expect.anything());
    expect(mockFetch).toHaveBeenCalledWith('http://localhost:8000/api/v1/acars/status');
  });

  it('looks up an unknown callsign at most once across aircraft ticks, even on failure', async () => {
    mockFetch.mockResolvedValue({ ok: false, headers: new Headers() });
    mockWsRequest.mockRejectedValue(new Error('timeout'));

    const props = {
      ...baseProps,
      wsAcarsMessages: [{ callsign: 'UAL123' }],
      wsConnected: true,
      wsRequest: mockWsRequest,
      showAcarsPanel: true,
    };

    const { rerender } = renderHook((p) => useMapAcarsData(p), { initialProps: props });

    await waitFor(() => {
      expect(mockWsRequest).toHaveBeenCalledWith('sightings', expect.anything());
    });

    // Each aircraft tick delivers a fresh array, re-running the lookup effect
    for (let i = 0; i < 5; i++) {
      rerender({ ...props, aircraft: [{ hex: `abc${i}`, flight: 'DAL9' }] });
      await Promise.resolve();
    }

    const sightingsCalls = mockWsRequest.mock.calls.filter(([type]) => type === 'sightings');
    expect(sightingsCalls).toHaveLength(1);
  });
});
