// StormDesk console: Leaflet map + tab state. No build step; Leaflet and htmx are vendored.
(function () {
  "use strict";

  const ACTION_COLORS = {
    no_action: "#64748b",
    monitor: "#38bdf8",
    prestage_generator: "#f59e0b",
    dispatch_crew: "#ef4444",
    cannot_tell: "#a78bfa",
  };
  const IDLE_COLOR = "#334155";
  const EVENT_COLORS = {
    "Tornado Warning": "#ef4444",
    "Severe Thunderstorm Warning": "#f59e0b",
    "Flash Flood Warning": "#22c55e",
    "High Wind Warning": "#d6b37a",
  };
  const RADIUS = { broadcast_tx: 7, data_center: 7, cell_macro: 5, cell_small: 3.5 };
  const REFRESH_MS = 5000;

  // Tabs: keep the active class in sync with the htmx-loaded panel.
  document.addEventListener("click", (event) => {
    const tab = event.target.closest(".tab");
    if (!tab) return;
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
  });

  const mapElement = document.getElementById("map");
  if (!mapElement || typeof L === "undefined") return;

  const map = L.map(mapElement, { zoomControl: true, preferCanvas: true }).setView([39.4, -83.4], 6);
  // OpenStreetMap standard tiles (no key); darkened via CSS (.leaflet-tile-pane) for the console.
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 12,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);

  const alertsLayer = L.geoJSON(null, {
    style: (feature) => {
      const color = EVENT_COLORS[feature.properties.event] || "#94a3b8";
      return { color, weight: 1.5, fillColor: color, fillOpacity: 0.12 };
    },
    onEachFeature: (feature, layer) => layer.bindPopup(alertPopup(feature.properties)),
  }).addTo(map);
  const sitesLayer = L.layerGroup().addTo(map);
  const meta = document.getElementById("map-meta");

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }

  function alertPopup(p) {
    return `<b>${escapeHtml(p.event)}</b><br><span class="muted">${escapeHtml(p.headline)}</span>`;
  }

  function sitePopup(s) {
    const action = s.action ? escapeHtml(s.action.replaceAll("_", " ")) : "no active alert";
    const detail = s.action
      ? `<br>${escapeHtml(s.status)} · impact ${s.impact === null ? "–" : s.impact.toFixed(2)}<br><span class="muted">${escapeHtml(s.event)}</span>`
      : "";
    return `<b class="mono">${escapeHtml(s.site_code)}</b> ${escapeHtml(s.name)}<br>${escapeHtml(s.site_type)} · <b>${action}</b>${detail}`;
  }

  async function refresh() {
    try {
      const [sites, alerts] = await Promise.all([
        fetch("/api/map/sites").then((r) => (r.ok ? r.json() : Promise.reject(r.status))),
        fetch("/api/map/alerts").then((r) => (r.ok ? r.json() : Promise.reject(r.status))),
      ]);
      alertsLayer.clearLayers();
      alertsLayer.addData(alerts);
      sitesLayer.clearLayers();
      let lit = 0;
      // Draw idle sites first so affected sites stay on top.
      sites.sort((a, b) => (a.action ? 1 : 0) - (b.action ? 1 : 0));
      for (const s of sites) {
        if (s.action) lit += 1;
        const color = ACTION_COLORS[s.action] || IDLE_COLOR;
        L.circleMarker([s.lat, s.lon], {
          radius: RADIUS[s.site_type] || 4,
          color: s.site_type === "broadcast_tx" ? "#e2e8f0" : color,
          weight: s.site_type === "broadcast_tx" ? 1.5 : 1,
          fillColor: color,
          fillOpacity: s.action ? 0.9 : 0.45,
        })
          .bindPopup(sitePopup(s))
          .addTo(sitesLayer);
      }
      if (meta) {
        meta.textContent = `${lit}/${sites.length} sites affected · ${alerts.features.length} polygon + ${alerts.zone_only_alerts} zone-only alerts`;
      }
    } catch (error) {
      if (meta) meta.textContent = "map data unavailable (is SQL_SERVER configured?)";
    }
  }

  refresh();
  setInterval(refresh, REFRESH_MS);
})();
