/**
 * Give a PIREP one consistent shape regardless of transport.
 *
 * The socket `pireps` payload names fields `id` / `raw` / `altitude` /
 * `turbulence` / `icing` / `temp`; the REST serializer and the AWC-style cache
 * use `pirep_id` / `raw_text` / `altitude_ft` / `turbulence_type` /
 * `icing_intensity` / `temperature_c`, and older payloads `turbType` /
 * `iceType` / `rawOb`. Everything downstream (hazard filter, map severity,
 * PirepCard, decodePirep) reads the canonical keys set here; original keys are
 * preserved.
 *
 * @param {object} p
 * @returns {object}
 */
export function normalizePirep(p) {
  if (!p || typeof p !== 'object') return p;
  const turbulence = p.turbulence ?? p.turbulence_type ?? p.turbType ?? null;
  const icing = p.icing ?? p.icing_intensity ?? p.icing_type ?? p.iceType ?? null;
  const raw = p.raw ?? p.raw_text ?? p.rawOb ?? '';
  const altitude = p.altitude ?? p.altitude_ft ?? null;
  const id = p.id ?? p.pirep_id ?? null;
  return {
    ...p,
    id,
    pirep_id: p.pirep_id ?? id,
    raw,
    raw_text: p.raw_text ?? raw,
    altitude,
    altitude_ft: p.altitude_ft ?? altitude,
    turbulence,
    turbulence_type: p.turbulence_type ?? turbulence,
    icing,
    icing_type: p.icing_type ?? icing,
    temperature_c: p.temperature_c ?? p.temp ?? null,
  };
}

const TURB_RANK = { LGT: 1, 'LGT-MOD': 2, MOD: 3, 'MOD-SEV': 4, SEV: 5, EXTRM: 6 };

/** 0-6 turbulence rank for a (normalized) PIREP; 0 = none/unknown. */
export function pirepTurbulenceRank(p) {
  const key = String(p?.turbulence ?? p?.turbulence_type ?? p?.turbType ?? '')
    .trim()
    .toUpperCase();
  return TURB_RANK[key] ?? 0;
}

const isReported = (v) => {
  const s = String(v ?? '')
    .trim()
    .toUpperCase();
  return s !== '' && s !== 'NEG' && s !== 'NONE' && s !== 'SMOOTH';
};

/** True when the report carries a turbulence/icing hazard or is urgent (UUA). */
export function pirepHasHazard(p) {
  return isReported(p?.turbulence) || isReported(p?.icing) || p?.report_type === 'UUA';
}
