import { useMemo } from 'react';

import { useApi } from './useApi';

const POINT_STEP_DEG = 0.1;
const ALT_STEP_FT = 1000;

/** Round `v` to the nearest multiple of `step` (normalising -0 to 0). */
function quantize(v, step) {
  return Math.round(v / step) * step + 0;
}

/**
 * Poll the backend turbulence assessment for a single point (lat/lon/alt).
 *
 * Backs both the airframe detail turbulence card (aircraft position) and the
 * weather screen's "sector" readout (receiver position). Returns the raw
 * assessment plus a couple of derived conveniences.
 *
 * @param {object} opts
 * @param {number|null} opts.lat
 * @param {number|null} opts.lon
 * @param {number|null} [opts.altitudeFt]
 * @param {boolean} [opts.enabled=true]
 * @param {number} [opts.interval=90000]
 * @param {string} [opts.apiBase='']
 * @returns {{ assessment: object|null, loading: boolean, error: (Error|null),
 *   level: string, score: number, gairmet: object[], pireps: object[], winds: object|null }}
 */
export function usePointTurbulence({
  lat,
  lon,
  altitudeFt = null,
  enabled = true,
  interval = 90000,
  apiBase = '',
  feederDefault = false,
} = {}) {
  const hasPoint = typeof lat === 'number' && typeof lon === 'number';
  // With no point and feederDefault, hit the param-less endpoint — the backend
  // assesses the receiver location (handy when the frontend feeder coords are
  // stripped, e.g. anonymous sessions).
  //
  // The point is QUANTISED (0.1° ≈ 6 nm, 1000 ft): useApi refetches whenever the
  // endpoint string changes, so feeding it a live aircraft position verbatim
  // fired a request per position update (blowing the shared weather throttle
  // and aborting every in-flight response). The assessment sources (G-AIRMET
  // polygons, PIREPs within ~150 nm, winds aloft) don't resolve finer than this.
  const shouldPoll = enabled && (hasPoint || feederDefault);
  let endpoint = null;
  if (shouldPoll) {
    endpoint = hasPoint
      ? `/api/v1/aviation/turbulence?lat=${quantize(lat, POINT_STEP_DEG).toFixed(1)}` +
        `&lon=${quantize(lon, POINT_STEP_DEG).toFixed(1)}` +
        (typeof altitudeFt === 'number' && Number.isFinite(altitudeFt)
          ? `&alt=${quantize(altitudeFt, ALT_STEP_FT)}`
          : '')
      : '/api/v1/aviation/turbulence';
  }

  // No point and no feeder default (or disabled) → null endpoint → no request.
  const { data, loading, error } = useApi(endpoint, shouldPoll ? interval : null, apiBase);

  return useMemo(() => {
    const assessment = data && typeof data.score === 'number' ? data : null;
    const sources = assessment?.sources || {};
    return {
      assessment,
      loading,
      error,
      level: assessment?.level || 'none',
      score: assessment?.score ?? 0,
      gairmet: Array.isArray(sources.gairmet) ? sources.gairmet : [],
      pireps: Array.isArray(sources.pireps) ? sources.pireps : [],
      winds: sources.winds || null,
    };
  }, [data, loading, error]);
}

/** Shared colour + label vocabulary for a turbulence level. */
export const TURB_LEVEL_META = {
  none: { label: 'Smooth', color: 'var(--dim)', rank: 0 },
  light: { label: 'Light', color: 'var(--accent2)', rank: 1 },
  moderate: { label: 'Moderate', color: 'var(--warn)', rank: 2 },
  severe: { label: 'Severe', color: 'var(--danger)', rank: 3 },
};

export function turbLevelMeta(level) {
  return TURB_LEVEL_META[level] || TURB_LEVEL_META.none;
}
