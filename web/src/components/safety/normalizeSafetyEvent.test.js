import { describe, it, expect } from 'vitest';
import { normalizeSafetyEvent, safetyEventCenter } from './normalizeSafetyEvent';

describe('normalizeSafetyEvent', () => {
  it('passes null through', () => {
    expect(normalizeSafetyEvent(null)).toBeNull();
    expect(normalizeSafetyEvent(undefined)).toBeNull();
  });

  it('reads the second aircraft from icao_hex_2 when icao_2 is absent', () => {
    const e = normalizeSafetyEvent({ icao_hex: 'a1', icao_hex_2: 'b2', callsign_2: 'UAL2' });
    expect(e.icao).toBe('a1');
    expect(e.icao_2).toBe('b2');
    expect(e.callsign_2).toBe('UAL2');
  });

  it('prefers icao / icao_2 when both spellings are present', () => {
    const e = normalizeSafetyEvent({ icao: 'a1', icao_hex: 'zz', icao_2: 'b2', icao_hex_2: 'yy' });
    expect(e.icao).toBe('a1');
    expect(e.icao_2).toBe('b2');
  });

  it('keeps wire snapshots untouched', () => {
    const s1 = { lat: 1, lon: 2 };
    const s2 = { lat: 3, lon: 4 };
    const e = normalizeSafetyEvent({ icao: 'a1', aircraft_snapshot: s1, aircraft_snapshot_2: s2 });
    expect(e.aircraft_snapshot).toBe(s1);
    expect(e.aircraft_snapshot_2).toBe(s2);
  });

  it('synthesizes a snapshot from the flat position on an older server', () => {
    const e = normalizeSafetyEvent({
      icao_hex: 'a1',
      callsign: 'N1',
      latitude: 34.5,
      longitude: -118.25,
      altitude: 3000,
      ground_speed: 120,
      vertical_rate: -500,
    });
    expect(e.aircraft_snapshot).toEqual({
      hex: 'a1',
      flight: 'N1',
      lat: 34.5,
      lon: -118.25,
      alt_baro: 3000,
      gs: 120,
      baro_rate: -500,
    });
    expect(e.aircraft_snapshot_2).toBeNull();
    expect(e.icao_2).toBeNull();
  });

  it('leaves the snapshot null when there is no position at all', () => {
    expect(normalizeSafetyEvent({ icao: 'a1' }).aircraft_snapshot).toBeNull();
  });
});

describe('safetyEventCenter', () => {
  it('prefers details, then the snapshot midpoint, then either snapshot, then flat coords', () => {
    expect(safetyEventCenter({ details: { lat: 1, lon: 2 }, latitude: 9, longitude: 9 })).toEqual([
      1, 2,
    ]);
    expect(
      safetyEventCenter({
        aircraft_snapshot: { lat: 10, lon: 20 },
        aircraft_snapshot_2: { lat: 12, lon: 22 },
      })
    ).toEqual([11, 21]);
    expect(safetyEventCenter({ aircraft_snapshot_2: { lat: 12, lon: 22 } })).toEqual([12, 22]);
    expect(safetyEventCenter({ latitude: 34, longitude: -118 })).toEqual([34, -118]);
  });

  it('accepts a zero coordinate', () => {
    expect(safetyEventCenter({ aircraft_snapshot: { lat: 0, lon: 0 } })).toEqual([0, 0]);
  });

  it('returns null when nothing is geolocated', () => {
    expect(safetyEventCenter({})).toBeNull();
    expect(safetyEventCenter(null)).toBeNull();
    expect(safetyEventCenter({ latitude: null, longitude: null })).toBeNull();
  });
});
