import { describe, it, expect, vi } from 'vitest';
import { handleCanvasClick } from './canvasClickHandlers';

const FEEDER_LAT = 40;
const FEEDER_LON = -100;
const RANGE = 50;
// 1000x800 canvas at the origin: center (500, 400), min(w,h) = 800
const canvasRef = {
  current: { getBoundingClientRect: () => ({ left: 0, top: 0, width: 1000, height: 800 }) },
};

function makeParams(overrides = {}) {
  return {
    canvasRef,
    config: { mapMode: 'pro' },
    radarRange: RANGE,
    feederLat: FEEDER_LAT,
    feederLon: FEEDER_LON,
    proPanOffset: { x: 0, y: 0 },
    measurementPoints: [],
    setMeasurementPoints: vi.fn(),
    overlays: {},
    sortedAircraft: [],
    aviationData: {
      metars: [],
      pireps: [],
      navaids: [],
      airports: [],
      airspaces: [],
      boundaries: [],
    },
    airspaceTypeFilters: {},
    weatherAdvisoryFilters: {},
    getDistanceNm: (lat, lon) =>
      Math.hypot(
        (lat - FEEDER_LAT) * 60,
        (lon - FEEDER_LON) * 60 * Math.cos((FEEDER_LAT * Math.PI) / 180)
      ),
    getBearing: (lat, lon) =>
      ((Math.atan2(
        (lon - FEEDER_LON) * 60 * Math.cos((FEEDER_LAT * Math.PI) / 180),
        (lat - FEEDER_LAT) * 60
      ) *
        180) /
        Math.PI +
        360) %
      360,
    getTafForAirport: vi.fn(),
    panelPinned: false,
    selectAircraft: vi.fn(),
    setSelectedMetar: vi.fn(),
    setSelectedPirep: vi.fn(),
    setSelectedNavaid: vi.fn(),
    setSelectedAirport: vi.fn(),
    setSelectedAirspace: vi.fn(),
    setSelectedTaf: vi.fn(),
    setSelectedSigmet: vi.fn(),
    setSelectedAirmet: vi.fn(),
    setPopupPosition: vi.fn(),
    ...overrides,
  };
}

describe('handleCanvasClick', () => {
  // Aircraft 40nm due north of the feeder (40/60 deg of latitude)
  const ac = { hex: 'abc123', lat: FEEDER_LAT + 40 / 60, lon: FEEDER_LON, distance_nm: 40 };

  it('CRT: hit-tests where the scope draws (polar radius = min(w,h) * 0.48)', () => {
    const params = makeParams({
      config: { mapMode: 'crt' },
      overlays: { aircraft: true },
      sortedAircraft: [ac],
    });
    // Drawn at y = 400 - (40/50) * 384 = 92.8 (the old 0.45 hit-test looked at y = 112)
    handleCanvasClick({ clientX: 500, clientY: 80 }, params);
    expect(params.selectAircraft).toHaveBeenLastCalledWith(ac);
  });

  it('Pro: hit-tests with min(w,h) * 0.45 px per radarRange', () => {
    const params = makeParams({ overlays: { aircraft: true }, sortedAircraft: [ac] });
    // Drawn at y = 400 - 40 * (360 / 50) = 112
    handleCanvasClick({ clientX: 500, clientY: 112 }, params);
    expect(params.selectAircraft).toHaveBeenLastCalledWith(ac);
  });

  it('selects an airspace when clicking inside its polygon with nothing else hit', () => {
    const airspace = {
      name: 'TEST',
      class: 'B',
      polygon: [
        [FEEDER_LON - 0.5, FEEDER_LAT - 0.5],
        [FEEDER_LON + 0.5, FEEDER_LAT - 0.5],
        [FEEDER_LON + 0.5, FEEDER_LAT + 0.5],
        [FEEDER_LON - 0.5, FEEDER_LAT + 0.5],
      ],
    };
    const params = makeParams({
      overlays: { airspace: true },
      aviationData: {
        metars: [],
        pireps: [],
        navaids: [],
        airports: [],
        airspaces: [airspace],
        boundaries: [],
      },
    });
    handleCanvasClick({ clientX: 520, clientY: 410 }, params);
    expect(params.setSelectedAirspace).toHaveBeenLastCalledWith(airspace);
  });

  it('selects a convective SIGMET under the click', () => {
    const sigmet = { id: 'S1' };
    const params = makeParams({
      overlays: { convectiveSigmets: true },
      getSigmetAtPoint: vi.fn(() => sigmet),
    });
    handleCanvasClick({ clientX: 520, clientY: 410 }, params);
    expect(params.setSelectedSigmet).toHaveBeenLastCalledWith(sigmet);
  });
});
