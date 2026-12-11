import { describe, it, expect } from 'vitest';
import { normalizePirep, pirepHasHazard, pirepTurbulenceRank } from './normalizePirep';

describe('normalizePirep', () => {
  it('maps the socket payload onto the canonical + REST keys', () => {
    const p = normalizePirep({
      id: 7,
      raw: 'UA /OV LAX /TB MOD',
      altitude: 12000,
      turbulence: 'MOD',
      icing: 'LGT',
      temp: -5,
    });
    expect(p).toMatchObject({
      id: 7,
      pirep_id: 7,
      raw: 'UA /OV LAX /TB MOD',
      raw_text: 'UA /OV LAX /TB MOD',
      altitude: 12000,
      altitude_ft: 12000,
      turbulence: 'MOD',
      turbulence_type: 'MOD',
      icing: 'LGT',
      icing_type: 'LGT',
      temperature_c: -5,
    });
  });

  it('maps the REST / legacy shapes onto the same keys', () => {
    const p = normalizePirep({
      pirep_id: 'x1',
      raw_text: 'RAW',
      altitude_ft: 8000,
      turbulence_type: 'SEV',
      icing_intensity: 'MOD',
    });
    expect(p.id).toBe('x1');
    expect(p.raw).toBe('RAW');
    expect(p.altitude).toBe(8000);
    expect(p.turbulence).toBe('SEV');
    expect(p.icing).toBe('MOD');
    expect(normalizePirep({ turbType: 'LGT', iceType: 'TRC' })).toMatchObject({
      turbulence: 'LGT',
      icing: 'TRC',
    });
  });

  it('keeps altitude 0 and passes non-objects through', () => {
    expect(normalizePirep({ altitude: 0 }).altitude).toBe(0);
    expect(normalizePirep(null)).toBeNull();
  });
});

describe('pirep hazard helpers', () => {
  it('flags turbulence / icing / urgent reports from the socket field names', () => {
    expect(pirepHasHazard(normalizePirep({ turbulence: 'MOD' }))).toBe(true);
    expect(pirepHasHazard(normalizePirep({ icing: 'LGT' }))).toBe(true);
    expect(pirepHasHazard(normalizePirep({ report_type: 'UUA' }))).toBe(true);
    expect(pirepHasHazard(normalizePirep({ turbulence: 'NEG', icing: '' }))).toBe(false);
    expect(pirepHasHazard(normalizePirep({}))).toBe(false);
  });

  it('ranks turbulence case-insensitively', () => {
    expect(pirepTurbulenceRank({ turbulence: 'sev' })).toBe(5);
    expect(pirepTurbulenceRank({ turbulence: 'MOD-SEV' })).toBe(4);
    expect(pirepTurbulenceRank({ turbulence: null })).toBe(0);
    expect(pirepTurbulenceRank({ turbulence: 'weird' })).toBe(0);
  });
});
