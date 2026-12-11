import { describe, it, expect } from 'vitest';
import { normalizeAircraft } from './aircraftNormalizer';

describe('aircraftNormalizer ghost fields', () => {
  it('passes through ghost + ghost_of', () => {
    const out = normalizeAircraft({ hex: '~abc123', ghost: true, ghost_of: 'a1b2c3' });
    expect(out.ghost).toBe(true);
    expect(out.ghost_of).toBe('a1b2c3');
  });

  it('defaults ghost to false in full mode when absent', () => {
    const out = normalizeAircraft({ hex: 'a1b2c3' });
    expect(out.ghost).toBe(false);
    expect(out.ghost_of).toBeNull();
  });

  it('emits null ghost in partial mode when absent (preserves prior on merge)', () => {
    const out = normalizeAircraft({ hex: 'a1b2c3' }, { partial: true });
    expect(out.ghost).toBeNull();
  });

  it('honors explicit ghost=false in partial mode', () => {
    const out = normalizeAircraft({ hex: 'a1b2c3', ghost: false }, { partial: true });
    expect(out.ghost).toBe(false);
  });
});

describe('aircraftNormalizer turbulence fields', () => {
  it('normalizes turbulence from snake_case', () => {
    const out = normalizeAircraft({
      hex: 'a1b2c3',
      turbulence_risk: 72,
      turbulence_level: 'severe',
    });
    expect(out.turbulenceRisk).toBe(72);
    expect(out.turbulenceLevel).toBe('severe');
  });

  it('normalizes turbulence from camelCase', () => {
    const out = normalizeAircraft({
      hex: 'a1b2c3',
      turbulenceRisk: 40,
      turbulenceLevel: 'moderate',
    });
    expect(out.turbulenceRisk).toBe(40);
    expect(out.turbulenceLevel).toBe('moderate');
  });

  it('emits null turbulence when absent (does not clobber on merge)', () => {
    const out = normalizeAircraft({ hex: 'a1b2c3' }, { partial: true });
    expect(out.turbulenceRisk).toBeNull();
    expect(out.turbulenceLevel).toBeNull();
  });
});

describe('aircraftNormalizer type fallback', () => {
  it('never treats a readsb source tag as the aircraft type', () => {
    for (const src of ['adsb_icao', 'mlat', 'adsc', 'other', 'unknown', 'mode_s']) {
      const out = normalizeAircraft({ hex: 'a1b2c3', type: src });
      expect(out.t).toBeNull();
      expect(out.type).toBeNull();
    }
  });

  it('still accepts an ICAO designator in `type` and prefers `t`', () => {
    expect(normalizeAircraft({ hex: 'a1b2c3', type: 'B738' }).t).toBe('B738');
    expect(normalizeAircraft({ hex: 'a1b2c3', t: 'A320', type: 'mlat' }).type).toBe('A320');
  });

  it('tolerates a non-string type', () => {
    expect(normalizeAircraft({ hex: 'a1b2c3', type: 7 }).t).toBeNull();
  });
});
