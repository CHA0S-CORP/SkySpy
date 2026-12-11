import { useEffect, useRef } from 'react';
import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import { aircraftArrowIcon, cssColor } from '../../../../utils/mapMarkerIcon';

/**
 * Inline Leaflet map for assistant answers, rendered from a ```map fenced block.
 * Vanilla Leaflet (the project ships `leaflet`, not `react-leaflet`), matching
 * DetailTrackMap's CARTO dark basemap + shared aircraftArrowIcon.
 *
 * Spec shape:
 *   { title?: string, center?: [lat, lon], zoom?: number,
 *     points: [ { lat, lon, label?, hex?, callsign?, track?,
 *                 kind?: 'aircraft'|'airport'|'pirep'|'event' } ] }
 *
 * Aircraft points get the heading dart + a popup linking to #airframe?icao=…;
 * other kinds get a colored dot. The view fits all points.
 */

const CARTO_DARK = 'https://{s}.basemaps.cartocdn.com/dark_nolabels/{z}/{x}/{y}{r}.png';
const CARTO_ATTR = '© OpenStreetMap contributors © CARTO';

const KIND_COLOR = {
  airport: '--accent',
  pirep: '--warn',
  event: '--danger',
  default: '--accent',
};

/**
 * Popup content as DOM nodes (textContent only). Callsigns, labels and PIREP
 * locations come from feeds / tool output and must never be parsed as HTML —
 * Leaflet's string form of bindPopup assigns innerHTML.
 * @returns {HTMLElement}
 */
export function popupContent(p) {
  const root = document.createElement('div');
  const title = document.createElement('b');
  title.textContent = String(p.callsign || p.hex || p.label || 'Point');
  root.appendChild(title);

  const bits = [];
  if (p.hex) bits.push(`hex ${p.hex}`);
  if (p.altitude != null) bits.push(`alt ${p.altitude}`);
  if (p.distance_nm != null && Number.isFinite(Number(p.distance_nm))) {
    bits.push(`${Number(p.distance_nm).toFixed(0)} nm`);
  }
  root.appendChild(document.createElement('br'));
  root.appendChild(document.createTextNode(bits.join(' · ')));

  const href = p.hex
    ? `#airframe?icao=${encodeURIComponent(String(p.hex))}`
    : p.callsign
      ? `#airframe?call=${encodeURIComponent(String(p.callsign).trim())}`
      : null;
  if (href) {
    const link = document.createElement('a');
    link.setAttribute('href', href);
    link.textContent = 'open detail';
    root.appendChild(document.createElement('br'));
    root.appendChild(link);
  }
  return root;
}

export function AssistantMap({ spec }) {
  const containerRef = useRef(null);
  const mapRef = useRef(null);

  useEffect(() => {
    if (!containerRef.current || mapRef.current) return;
    const map = L.map(containerRef.current, { zoomControl: false, attributionControl: true });
    mapRef.current = map;
    L.tileLayer(CARTO_DARK, { attribution: CARTO_ATTR, subdomains: 'abcd', maxZoom: 18 }).addTo(
      map
    );
    map.setView(spec?.center || [39, -98], spec?.zoom || 4);
    setTimeout(() => map.invalidateSize(), 60);
    return () => {
      map.remove();
      mapRef.current = null;
    };
    // Init once — subsequent point changes handled by the effect below.
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const points = (spec?.points || []).filter(
      (p) => p && Number.isFinite(Number(p.lat)) && Number.isFinite(Number(p.lon))
    );
    if (!points.length) return;
    const group = L.featureGroup();
    for (const p of points) {
      const lat = Number(p.lat);
      const lon = Number(p.lon);
      const isAircraft = !p.kind || p.kind === 'aircraft';
      const marker = isAircraft
        ? L.marker([lat, lon], {
            icon: aircraftArrowIcon({
              track: Number(p.track) || 0,
              color: p.military ? cssColor('--danger', '#e0774a') : cssColor('--accent', '#3ddc84'),
              size: 20,
            }),
          })
        : L.circleMarker([lat, lon], {
            radius: 6,
            color: cssColor(KIND_COLOR[p.kind] || KIND_COLOR.default, '#3ddc84'),
            fillOpacity: 0.7,
            weight: 1.5,
          });
      marker.bindPopup(popupContent(p));
      marker.addTo(group);
    }
    group.addTo(map);
    if (group.getLayers().length) {
      if (group.getLayers().length === 1) map.setView(group.getBounds().getCenter(), 9);
      else map.fitBounds(group.getBounds(), { padding: [24, 24], maxZoom: 11 });
    }
    return () => group.remove();
  }, [spec]);

  // Deep-link to the radar page filtered to these aircraft. Prefer the rich
  // match spec (filters the radar to ALL matches, e.g. every GA aircraft), else
  // fall back to the explicit id list.
  const radarHref = spec?.radar?.match
    ? `#map?rf=${encodeURIComponent(JSON.stringify(spec.radar))}`
    : spec?.filter?.length
      ? `#map?filter=${encodeURIComponent(spec.filter.join(','))}`
      : null;

  return (
    <figure className="v2-asst-map">
      {spec?.title || radarHref ? (
        <figcaption className="v2-asst-chart__title v2-asst-map__caption">
          <span>{spec?.title}</span>
          {radarHref ? (
            <a className="v2-asst-map__radar-link" href={radarHref}>
              Open in radar →
            </a>
          ) : null}
        </figcaption>
      ) : null}
      <div ref={containerRef} className="v2-asst-map__canvas" />
    </figure>
  );
}

export default AssistantMap;
