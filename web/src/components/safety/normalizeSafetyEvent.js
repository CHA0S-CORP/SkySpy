const num = (v) => {
  if (v == null || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

/**
 * Give the safety-event detail one consistent shape regardless of transport.
 *
 * The REST serializer sends `icao` / `icao_2`; the socket `safety-event-detail`
 * payload sends `icao_hex` / `icao_hex_2` (plus `icao` / `icao_2` aliases on
 * newer servers) and a flat `latitude` / `longitude` next to the raw
 * `aircraft_snapshot(_2)` JSON. Older servers omit the second aircraft and the
 * snapshots entirely, so every read falls back safely.
 *
 * @param {object|null|undefined} event
 * @returns {object|null}
 */
export function normalizeSafetyEvent(event) {
  if (!event || typeof event !== 'object') return event ?? null;

  const icao = event.icao ?? event.icao_hex ?? null;
  const icao2 = event.icao_2 ?? event.icao_hex_2 ?? null;
  const lat = num(event.latitude ?? event.lat);
  const lon = num(event.longitude ?? event.lon);

  // No snapshot on the wire but a flat position: synthesize a minimal one so
  // the map and telemetry cards still have something to draw.
  let snapshot = event.aircraft_snapshot ?? null;
  if (!snapshot && lat != null && lon != null) {
    snapshot = {
      hex: icao,
      flight: event.callsign ?? null,
      lat,
      lon,
      alt_baro: event.altitude ?? null,
      gs: event.ground_speed ?? null,
      baro_rate: event.vertical_rate ?? null,
    };
  }

  return {
    ...event,
    icao,
    icao_2: icao2,
    callsign_2: event.callsign_2 ?? null,
    aircraft_snapshot: snapshot,
    aircraft_snapshot_2: event.aircraft_snapshot_2 ?? null,
    latitude: lat,
    longitude: lon,
  };
}

/**
 * Best available [lat, lon] for an event, or null. Uses explicit null checks:
 * a truthiness test would discard a legitimate 0 coordinate.
 * @param {object|null|undefined} event
 * @returns {number[]|null} [lat, lon]
 */
export function safetyEventCenter(event) {
  if (!event) return null;
  const pair = (la, lo) => {
    const a = num(la);
    const b = num(lo);
    return a != null && b != null ? [a, b] : null;
  };
  const d = pair(event.details?.lat, event.details?.lon);
  if (d) return d;
  const p1 = pair(event.aircraft_snapshot?.lat, event.aircraft_snapshot?.lon);
  const p2 = pair(event.aircraft_snapshot_2?.lat, event.aircraft_snapshot_2?.lon);
  if (p1 && p2) return [(p1[0] + p2[0]) / 2, (p1[1] + p2[1]) / 2];
  return p1 || p2 || pair(event.latitude, event.longitude);
}
