#!/usr/bin/env python3
"""Broomfield & Front Range cross-corridor routing regression suite.

Exercises real routes against the running backend (`http://localhost:8081/api` by default)
to catch regressions in:
- Sheridan Blvd Underpass preference over 6-lane arterial signals
- 120th Ave, Midway Blvd, and US-287 crossing protection & arterial avoidance
- US-36 Bikeway (Boulder <-> Broomfield) continuous low-stress corridor
- Boulder <-> Superior / Louisville / Lafayette (seam + Boulder County BLTS/DRCOG)
- Lafayette <-> Erie and Broomfield <-> Westminster corridor coverage
"""

import argparse
import concurrent.futures
import datetime
import html as html_lib
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
import webbrowser

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from golden_routes import (
    GOLDEN_LAYER_INSPECTIONS,
    GOLDEN_ROUTE_SCENARIOS as SCENARIOS,
    INFRA_COLORS,
    OFFICIAL_LAYER_COLORS,
    compress_segments_for_map,
    evaluate_layer_inspection,
    evaluate_scenario,
    scenario_group as _scenario_group,
    summarize_route,
)


DEFAULT_API_BASE = os.environ.get("ROUTER_API_BASE", "http://localhost:8081/api")


def post_route(api_base, start, end, waypoints=None, region="front_range", weights=None):
    payload = {
        "start_lat": start[0],
        "start_lon": start[1],
        "end_lat": end[0],
        "end_lon": end[1],
        "waypoints": waypoints or [],
        "region": region,
    }
    if weights is not None:
        payload["weights"] = weights
    req = urllib.request.Request(
        f"{api_base.rstrip('/')}/route",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "CorridorRegressionSuite/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_bike_routes(api_base, region="front_range", detail="full"):
    url = f"{api_base.rstrip('/')}/bike-routes?region={region}&detail={detail}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "CorridorRegressionSuite/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


MAPLIBRE_CSS_CDN = "https://cdn.jsdelivr.net/npm/maplibre-gl@5.24.2/dist/maplibre-gl.css"
MAPLIBRE_JS_CDN = "https://cdn.jsdelivr.net/npm/maplibre-gl@5.24.2/dist/maplibre-gl.js"


def generate_golden_routes_html(results, api_base, generated_at=None, layer_inspections=None):
    """Build a self-contained single-page MapLibre gallery for visual golden-route inspection."""
    timestamp = generated_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    layer_list = list(layer_inspections or [])
    passed_count = sum(1 for r in results if r["status"] == "PASS") + sum(1 for l in layer_list if l["status"] == "PASS")
    total_count = len(results) + len(layer_list)
    failed_count = total_count - passed_count
    origin = api_base.rstrip("/")
    if origin.endswith("/api"):
        origin = origin[:-4]
    payload_json = json.dumps(
        {
            "apiBase": api_base,
            "generatedAt": timestamp,
            "infraColors": INFRA_COLORS,
            "officialLayerColors": OFFICIAL_LAYER_COLORS,
            "darkStyleUrl": f"{origin}/map-styles/dark.json",
            "daylightStyleUrl": f"{origin}/map-styles/daylight.json",
            "routes": results,
            "layerInspections": layer_list,
        },
        separators=(",", ":"),
    ).replace("</", "<\\/")

    legend_items = [
        ("separated_path", "Separated Path"),
        ("residential", "Residential"),
        ("sharrow_minor", "Sharrow / Minor"),
        ("sidewalk", "Sidewalk"),
        ("busy_with_lane", "Busy w/ Lane"),
        ("busy_with_sharrow", "Busy Sharrow"),
        ("busy_undesignated", "Busy Arterial"),
        ("crossing_safe", "Safe Crossing"),
        ("crossing_unsafe", "Unsafe Crossing"),
    ]
    legend_html = "".join(
        f'<span class="legend-chip"><span class="swatch" style="background:{INFRA_COLORS[k]}"></span>{html_lib.escape(label)}</span>'
        for k, label in legend_items
    )

    status_badge_class = "badge-pass" if failed_count == 0 else "badge-fail"
    status_badge_text = f"{passed_count}/{total_count} PASS" if failed_count == 0 else f"{failed_count} FAILED / {total_count}"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Colorado Bike Map — Golden Routes Visual Review</title>
<link rel="stylesheet" href="{MAPLIBRE_CSS_CDN}" />
<style>
  :root {{
    color-scheme: dark light;
    --gr-card: var(--card, #141923);
    --gr-fg: var(--foreground, #eef2f7);
    --gr-muted: var(--muted-foreground, #94a3b8);
    --gr-border: var(--border, rgba(148, 163, 184, 0.22));
    --gr-secondary: var(--secondary, rgba(148, 163, 184, 0.14));
    --gr-success: var(--success, #22c55e);
    --gr-destructive: var(--destructive, #ef4444);
    --gr-warning: var(--warning, #f59e0b);
    --gr-info: var(--info, #38bdf8);
    --gr-radius: var(--radius, 12px);
    --gr-font: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
    --gr-mono: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace);
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --gr-card: var(--card, #ffffff);
      --gr-fg: var(--foreground, #0f172a);
      --gr-muted: var(--muted-foreground, #475569);
      --gr-border: var(--border, rgba(15, 23, 42, 0.12));
      --gr-secondary: var(--secondary, rgba(15, 23, 42, 0.06));
    }}
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    font-family: var(--gr-font);
    color: var(--gr-fg);
  }}
  .wrap {{
    display: flex;
    flex-direction: column;
    gap: 14px;
    padding: 4px 0 12px;
  }}
  .toolbar {{
    background: var(--gr-card);
    border: 1px solid var(--gr-border);
    border-radius: var(--gr-radius);
    padding: 14px 16px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .toolbar-top {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }}
  .title-block {{
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }}
  .title {{
    font-size: 16px;
    font-weight: 700;
    margin: 0;
  }}
  .meta {{
    font-size: 12px;
    color: var(--gr-muted);
    font-family: var(--gr-mono);
  }}
  .controls {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }}
  .btn {{
    appearance: none;
    border: 1px solid var(--gr-border);
    background: var(--gr-secondary);
    color: var(--gr-fg);
    border-radius: 999px;
    padding: 5px 11px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: opacity 0.15s, border-color 0.15s;
  }}
  .btn:hover {{ opacity: 0.85; }}
  .btn.active {{
    border-color: var(--gr-info);
    box-shadow: 0 0 0 1px var(--gr-info) inset;
  }}
  .badge {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.03em;
    font-family: var(--gr-mono);
  }}
  .badge-pass {{
    background: rgba(34, 197, 94, 0.16);
    color: var(--gr-success);
    border: 1px solid rgba(34, 197, 94, 0.35);
  }}
  .badge-fail {{
    background: rgba(239, 68, 68, 0.16);
    color: var(--gr-destructive);
    border: 1px solid rgba(239, 68, 68, 0.4);
  }}
  .badge-weights {{
    background: rgba(56, 189, 248, 0.14);
    color: var(--gr-info);
    border: 1px solid rgba(56, 189, 248, 0.35);
  }}
  .legend {{
    display: flex;
    flex-wrap: wrap;
    gap: 10px 14px;
    font-size: 11px;
    color: var(--gr-muted);
    padding-top: 2px;
  }}
  .legend-chip {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }}
  .swatch {{
    width: 12px;
    height: 4px;
    border-radius: 2px;
    display: inline-block;
  }}
  .overview-panel {{
    background: var(--gr-card);
    border: 1px solid var(--gr-border);
    border-radius: var(--gr-radius);
    padding: 12px;
    display: none;
  }}
  .overview-panel.open {{ display: block; }}
  .overview-map {{
    width: 100%;
    height: 360px;
    border-radius: 8px;
    overflow: hidden;
  }}
  .grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(310px, 1fr));
    gap: 14px;
  }}
  .card {{
    background: var(--gr-card);
    border: 1px solid var(--gr-border);
    border-radius: var(--gr-radius);
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }}
  .card.failed {{
    border-color: rgba(239, 68, 68, 0.65);
  }}
  .card-head {{
    padding: 12px 14px 10px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  .card-title-row {{
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 8px;
  }}
  .card-name {{
    font-size: 13.5px;
    font-weight: 700;
    line-height: 1.3;
    margin: 0;
  }}
  .card-idx {{
    color: var(--gr-muted);
    font-family: var(--gr-mono);
    margin-right: 4px;
  }}
  .metrics {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px 12px;
    font-size: 12px;
    font-family: var(--gr-mono);
    color: var(--gr-muted);
  }}
  .metrics strong {{
    color: var(--gr-fg);
    font-weight: 600;
  }}
  .map-wrap {{
    position: relative;
    width: 100%;
    height: 235px;
    border-top: 1px solid var(--gr-border);
    border-bottom: 1px solid var(--gr-border);
  }}
  .route-map {{
    width: 100%;
    height: 100%;
  }}
  .map-actions {{
    position: absolute;
    top: 8px;
    right: 8px;
    z-index: 600;
    display: flex;
    gap: 5px;
  }}
  .map-btn {{
    appearance: none;
    border: 1px solid rgba(255, 255, 255, 0.22);
    background: rgba(15, 23, 42, 0.82);
    color: #f8fafc;
    border-radius: 6px;
    padding: 3px 8px;
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
    backdrop-filter: blur(4px);
  }}
  .map-btn:hover {{ background: rgba(30, 41, 59, 0.95); }}
  .card-foot {{
    padding: 9px 14px 11px;
    font-size: 11.5px;
    color: var(--gr-muted);
    display: flex;
    flex-direction: column;
    gap: 4px;
  }}
  .errs {{
    color: var(--gr-destructive);
    font-family: var(--gr-mono);
    font-size: 11.5px;
    font-weight: 600;
  }}
  .pin {{
    width: 18px;
    height: 18px;
    border-radius: 50%;
    border: 2px solid #fff;
    color: #fff;
    font-size: 10px;
    font-weight: 800;
    display: flex;
    align-items: center;
    justify-content: center;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.55);
    font-family: var(--gr-mono);
  }}
  .pin-s {{ background: #16a34a; }}
  .pin-e {{ background: #dc2626; }}
  .pin-w {{ background: #7c3aed; width: 16px; height: 16px; font-size: 9px; }}
  .modal-backdrop {{
    position: fixed;
    inset: 0;
    background: rgba(2, 6, 23, 0.78);
    z-index: 2000;
    display: none;
    align-items: center;
    justify-content: center;
    padding: 16px;
  }}
  .modal-backdrop.open {{ display: flex; }}
  .modal-box {{
    width: min(1040px, 100%);
    background: var(--gr-card);
    border: 1px solid var(--gr-border);
    border-radius: var(--gr-radius);
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }}
  .modal-head {{
    padding: 12px 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    border-bottom: 1px solid var(--gr-border);
  }}
  .modal-map {{
    width: 100%;
    height: 540px;
  }}
  .maplibregl-ctrl-attrib {{
    font-size: 9px !important;
    opacity: 0.7;
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="toolbar">
    <div class="toolbar-top">
      <div class="title-block">
        <h1 class="title">Golden Routes Visual Review</h1>
        <span class="badge {status_badge_class}">{html_lib.escape(status_badge_text)}</span>
        <span class="meta">{html_lib.escape(timestamp)} · {html_lib.escape(api_base)}</span>
      </div>
      <div class="controls">
        <button class="btn active" data-filter="all">All ({total_count})</button>
        <button class="btn" data-filter="failed">Failed ({failed_count})</button>
        <button class="btn" data-filter="broomfield">Broomfield</button>
        <button class="btn" data-filter="boulder">Boulder / Corridor</button>
        <button class="btn" data-filter="layer">Bike Layer ({len(layer_list)})</button>
        <button class="btn" id="btn-overview">Overview Map</button>
        <button class="btn" id="btn-basemap">Daylight Map</button>
      </div>
    </div>
    <div class="legend">
      {legend_html}
      <span class="legend-chip"><span class="pin pin-s" style="width:13px;height:13px;font-size:8px">S</span>Start</span>
      <span class="legend-chip"><span class="pin pin-e" style="width:13px;height:13px;font-size:8px">E</span>End</span>
    </div>
  </div>

  <div class="overview-panel" id="overview-panel">
    <div class="overview-map" id="overview-map"></div>
  </div>

  <div class="grid" id="cards-grid"></div>
</div>

<div class="modal-backdrop" id="modal">
  <div class="modal-box">
    <div class="modal-head">
      <strong id="modal-title"></strong>
      <button class="btn" id="modal-close">Close</button>
    </div>
    <div class="modal-map" id="modal-map"></div>
  </div>
</div>

<script src="{MAPLIBRE_JS_CDN}"></script>
<script>
const DATA = {payload_json};
let mapTheme = "dark";
const cardEntries = [];
let activeCardMaps = [];
const MAX_ACTIVE_CARD_MAPS = 8;
let overviewMap = null;
let modalMap = null;
let modalMarkers = [];
let modalSpec = null;

function styleUrl() {{
  return mapTheme === "dark" ? DATA.darkStyleUrl : DATA.daylightStyleUrl;
}}

function toLngLat(pt) {{
  return [Number(pt[1]), Number(pt[0])];
}}

function toGeoLine(coords) {{
  return (coords || []).filter(p => Array.isArray(p) && p.length >= 2).map(toLngLat);
}}

function boundsFromLatLngs(pts) {{
  const b = new maplibregl.LngLatBounds();
  let n = 0;
  for (const p of pts || []) {{
    if (Array.isArray(p) && p.length >= 2) {{ b.extend(toLngLat(p)); n += 1; }}
  }}
  return n > 0 ? b : null;
}}

function makePinEl(cls, text) {{
  const el = document.createElement("div");
  el.className = `pin ${{cls}}`;
  el.textContent = text;
  return el;
}}

function escapeHtml(str) {{
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}}

function applyRoute(targetMap, route, markerSink) {{
  const lineFeatures = [];
  const boundsPts = [];
  if (route.start) boundsPts.push(route.start);
  if (route.end) boundsPts.push(route.end);
  (route.segments || []).forEach(seg => {{
    const line = toGeoLine(seg.c);
    if (line.length < 2) return;
    const isCrossing = seg.t === "crossing_safe" || seg.t === "crossing_unsafe";
    lineFeatures.push({{
      type: "Feature",
      geometry: {{ type: "LineString", coordinates: line }},
      properties: {{ color: DATA.infraColors[seg.t] || "#60a5fa", width: isCrossing ? 6 : 4 }},
    }});
    seg.c.forEach(p => boundsPts.push(p));
  }});
  const fc = {{ type: "FeatureCollection", features: lineFeatures }};
  const src = targetMap.getSource("gr-route");
  if (src) src.setData(fc);
  else targetMap.addSource("gr-route", {{ type: "geojson", data: fc }});
  if (!targetMap.getLayer("gr-route-layer")) {{
    targetMap.addLayer({{
      id: "gr-route-layer",
      type: "line",
      source: "gr-route",
      layout: {{ "line-cap": "round", "line-join": "round" }},
      paint: {{ "line-color": ["coalesce", ["get", "color"], "#60a5fa"], "line-width": ["coalesce", ["get", "width"], 4], "line-opacity": 0.95 }},
    }});
  }}
  markerSink.forEach(m => m.remove());
  markerSink.length = 0;
  if (route.start) markerSink.push(new maplibregl.Marker({{ element: makePinEl("pin-s", "S"), anchor: "center" }}).setLngLat(toLngLat(route.start)).addTo(targetMap));
  (route.waypoints || []).forEach((wp, i) => markerSink.push(new maplibregl.Marker({{ element: makePinEl("pin-w", String(i + 1)), anchor: "center" }}).setLngLat([wp.lon, wp.lat]).addTo(targetMap)));
  if (route.end) markerSink.push(new maplibregl.Marker({{ element: makePinEl("pin-e", "E"), anchor: "center" }}).setLngLat(toLngLat(route.end)).addTo(targetMap));
  return boundsPts;
}}

function applyInspection(targetMap, insp, markerSink) {{
  markerSink.forEach(m => m.remove());
  markerSink.length = 0;
  const palette = DATA.officialLayerColors || {{}};
  const features = (insp.polylines || []).flatMap(pl => {{
    const line = toGeoLine(pl.c);
    if (line.length < 2) return [];
    const cat = pl.cat || "other";
    return [{{ type: "Feature", geometry: {{ type: "LineString", coordinates: line }}, properties: {{ color: palette[cat] || "#94a3b8", width: cat === "paths" ? 3.5 : 2.6 }} }}];
  }});
  const fc = {{ type: "FeatureCollection", features }};
  const src = targetMap.getSource("gr-insp");
  if (src) src.setData(fc);
  else targetMap.addSource("gr-insp", {{ type: "geojson", data: fc }});
  if (!targetMap.getLayer("gr-insp-layer")) {{
    targetMap.addLayer({{
      id: "gr-insp-layer",
      type: "line",
      source: "gr-insp",
      layout: {{ "line-cap": "round", "line-join": "round" }},
      paint: {{ "line-color": ["coalesce", ["get", "color"], "#94a3b8"], "line-width": ["coalesce", ["get", "width"], 2.6], "line-opacity": 0.78 }},
    }});
  }}
}}

function unmountEntry(entry) {{
  if (!entry || !entry.map) return;
  entry.markers.forEach(m => m.remove());
  entry.markers = [];
  try {{ entry.map.remove(); }} catch (_) {{}}
  entry.map = null;
  activeCardMaps = activeCardMaps.filter(x => x !== entry);
}}

function mountEntry(entry) {{
  if (!entry || entry.map) return;
  while (activeCardMaps.length >= MAX_ACTIVE_CARD_MAPS) {{
    const old = activeCardMaps.shift();
    if (old && old !== entry) unmountEntry(old);
  }}
  const map = new maplibregl.Map({{
    container: entry.containerId,
    style: styleUrl(),
    center: entry.center ? toLngLat(entry.center) : (entry.route?.start ? toLngLat(entry.route.start) : [-105.16, 39.98]),
    zoom: entry.zoom || 13,
    scrollZoom: false,
    attributionControl: {{ compact: true }},
  }});
  entry.map = map;
  entry.markers = [];
  activeCardMaps.push(entry);
  map.on("style.load", () => {{
    if (entry.kind === "route") {{
      const pts = applyRoute(map, entry.route, entry.markers);
      entry.bounds = boundsFromLatLngs(pts);
      if (entry.bounds) map.fitBounds(entry.bounds, {{ padding: 22, duration: 0 }});
    }} else {{
      applyInspection(map, entry.inspection, entry.markers);
      map.jumpTo({{ center: toLngLat(entry.center), zoom: entry.zoom || 16 }});
    }}
  }});
}}

function buildCards() {{
  const grid = document.getElementById("cards-grid");
  DATA.routes.forEach((route, idx) => {{
    const card = document.createElement("div");
    card.className = "card" + (route.status === "FAIL" ? " failed" : "");
    card.dataset.kind = "route";
    card.dataset.status = route.status.toLowerCase();
    card.dataset.group = route.group;
    card.dataset.cardIdx = String(idx);
    const weightsBadge = route.weights ? `<span class="badge badge-weights">custom weights</span>` : "";
    const statusBadge = route.status === "PASS" ? `<span class="badge badge-pass">PASS</span>` : `<span class="badge badge-fail">FAIL</span>`;
    const errHtml = (route.errors || []).length ? `<div class="errs">${{route.errors.map(e => "• " + escapeHtml(e)).join("<br/>")}}</div>` : "";
    const crossingNames = [...new Set((route.crossings || []).filter(c => c.name && c.name !== "Unnamed Path").map(c => c.name))].slice(0, 4);
    const footMeta = crossingNames.length ? `Crossings: ${{escapeHtml(crossingNames.join(", "))}}` : `Segments: ${{(route.segments || []).length}} merged · ${{route.region || "front_range"}}`;
    card.innerHTML = `
      <div class="card-head">
        <div class="card-title-row">
          <h2 class="card-name"><span class="card-idx">#${{idx + 1}}</span>${{escapeHtml(route.name)}}</h2>
          <div style="display:flex;gap:5px;flex-shrink:0">${{weightsBadge}}${{statusBadge}}</div>
        </div>
        <div class="metrics">
          <span><strong>${{route.miles.toFixed(2)}}</strong> mi</span>
          <span>quiet <strong>${{route.quiet_pct.toFixed(1)}}%</strong></span>
          <span>sep <strong>${{route.sep_pct.toFixed(1)}}%</strong></span>
          <span>busy <strong>${{Math.round(route.busy_road_m)}}m</strong></span>
          <span>unsafe_x <strong>${{route.unsafe_crossings}}</strong></span>
        </div>
      </div>
      <div class="map-wrap">
        <div class="route-map" id="map-${{idx}}"></div>
        <div class="map-actions">
          <button class="map-btn" data-reset="${{idx}}">Reset</button>
          <button class="map-btn" data-expand="${{idx}}">Expand</button>
        </div>
      </div>
      <div class="card-foot">${{errHtml}}<div>${{footMeta}}</div></div>
    `;
    grid.appendChild(card);
    cardEntries.push({{ containerId: `map-${{idx}}`, cardEl: card, map: null, markers: [], bounds: null, route, kind: "route" }});
  }});

  const routeCount = DATA.routes.length;
  (DATA.layerInspections || []).forEach((insp, lIdx) => {{
    const mapIdx = routeCount + lIdx;
    const card = document.createElement("div");
    card.className = "card" + (insp.status === "FAIL" ? " failed" : "");
    card.dataset.kind = "layer";
    card.dataset.status = insp.status.toLowerCase();
    card.dataset.group = insp.group || "broomfield";
    card.dataset.cardIdx = String(mapIdx);
    const statusBadge = insp.status === "PASS" ? `<span class="badge badge-pass">PASS</span>` : `<span class="badge badge-fail">FAIL</span>`;
    const errHtml = (insp.errors || []).length ? `<div class="errs">${{insp.errors.map(e => "• " + escapeHtml(e)).join("<br/>")}}</div>` : "";
    const counts = insp.counts || {{}};
    card.innerHTML = `
      <div class="card-head">
        <div class="card-title-row">
          <h2 class="card-name"><span class="card-idx">L${{lIdx + 1}}</span>${{escapeHtml(insp.name)}}</h2>
          <div style="display:flex;gap:5px;flex-shrink:0"><span class="badge badge-info">BIKE LAYER</span>${{statusBadge}}</div>
        </div>
        <div class="metrics">
          <span>paths <strong>${{counts.paths || 0}}</strong></span>
          <span>lanes <strong>${{counts.lanes || 0}}</strong></span>
          <span>total <strong>${{insp.total_polylines || 0}}</strong> lines</span>
          <span>verts <strong>${{insp.vertices_in_bbox || 0}}</strong></span>
        </div>
      </div>
      <div class="map-wrap">
        <div class="route-map" id="map-${{mapIdx}}"></div>
        <div class="map-actions">
          <button class="map-btn" data-reset="${{mapIdx}}">Reset</button>
          <button class="map-btn" data-expand-layer="${{lIdx}}">Expand</button>
        </div>
      </div>
      <div class="card-foot">${{errHtml}}<div>${{escapeHtml(insp.description || "")}}</div></div>
    `;
    grid.appendChild(card);
    cardEntries.push({{ containerId: `map-${{mapIdx}}`, cardEl: card, map: null, markers: [], center: insp.center, zoom: insp.zoom || 16, inspection: insp, kind: "layer" }});
  }});

  if (typeof IntersectionObserver !== "undefined") {{
    const obs = new IntersectionObserver(entries => {{
      entries.forEach(io => {{
        const entry = cardEntries[Number(io.target.dataset.cardIdx)];
        if (entry && io.isIntersecting && entry.cardEl.style.display !== "none") mountEntry(entry);
      }});
    }}, {{ rootMargin: "150px 0px" }});
    cardEntries.forEach(e => obs.observe(e.cardEl));
  }} else {{
    cardEntries.slice(0, MAX_ACTIVE_CARD_MAPS).forEach(mountEntry);
  }}

  grid.addEventListener("click", e => {{
    const resetIdx = e.target.getAttribute("data-reset");
    if (resetIdx !== null) {{
      const entry = cardEntries[Number(resetIdx)];
      if (entry?.map) {{
        if (entry.bounds) entry.map.fitBounds(entry.bounds, {{ padding: 22, duration: 300 }});
        else if (entry.center) entry.map.easeTo({{ center: toLngLat(entry.center), zoom: entry.zoom || 16, duration: 300 }});
      }}
      return;
    }}
    const expandIdx = e.target.getAttribute("data-expand");
    if (expandIdx !== null) {{ openModal(DATA.routes[Number(expandIdx)]); return; }}
    const expandLayerIdx = e.target.getAttribute("data-expand-layer");
    if (expandLayerIdx !== null) {{
      const insp = (DATA.layerInspections || [])[Number(expandLayerIdx)];
      if (insp) openLayerModal(insp);
    }}
  }});
}}

function renderModalSpec() {{
  if (!modalMap || !modalMap.isStyleLoaded() || !modalSpec) return;
  if (modalSpec.kind === "route") {{
    const pts = applyRoute(modalMap, modalSpec.route, modalMarkers);
    const bounds = boundsFromLatLngs(pts);
    if (bounds) modalMap.fitBounds(bounds, {{ padding: 36, duration: 0 }});
  }} else {{
    applyInspection(modalMap, modalSpec.inspection, modalMarkers);
    modalMap.jumpTo({{ center: toLngLat(modalSpec.inspection.center), zoom: Math.min(18, (modalSpec.inspection.zoom || 16) + 1) }});
  }}
}}

function ensureModalMap() {{
  if (modalMap) return;
  modalMap = new maplibregl.Map({{ container: "modal-map", style: styleUrl(), center: [-105.16, 39.98], zoom: 12, attributionControl: {{ compact: true }} }});
  modalMap.on("style.load", renderModalSpec);
}}

function openLayerModal(insp) {{
  document.getElementById("modal-title").textContent = `${{insp.name}} (${{insp.total_polylines}} lines · ${{insp.status}})`;
  document.getElementById("modal").classList.add("open");
  modalSpec = {{ kind: "layer", inspection: insp }};
  ensureModalMap();
  setTimeout(() => {{ modalMap.resize(); if (modalMap.isStyleLoaded()) renderModalSpec(); }}, 30);
}}

function openModal(route) {{
  document.getElementById("modal-title").textContent = `${{route.name}} (${{route.miles.toFixed(2)}} mi · ${{route.status}})`;
  document.getElementById("modal").classList.add("open");
  modalSpec = {{ kind: "route", route }};
  ensureModalMap();
  setTimeout(() => {{ modalMap.resize(); if (modalMap.isStyleLoaded()) renderModalSpec(); }}, 30);
}}

document.getElementById("modal-close").addEventListener("click", () => document.getElementById("modal").classList.remove("open"));
document.getElementById("modal").addEventListener("click", e => {{ if (e.target.id === "modal") document.getElementById("modal").classList.remove("open"); }});

document.querySelectorAll("[data-filter]").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("[data-filter]").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    const f = btn.getAttribute("data-filter");
    document.querySelectorAll("#cards-grid .card").forEach((card, idx) => {{
      let show = true;
      if (f === "failed") show = card.dataset.status === "fail";
      else if (f === "broomfield") show = card.dataset.group === "broomfield";
      else if (f === "boulder") show = card.dataset.group === "boulder";
      else if (f === "layer") show = card.dataset.kind === "layer";
      card.style.display = show ? "" : "none";
      const entry = cardEntries[idx];
      if (!show && entry?.map) unmountEntry(entry);
      else if (show && entry?.map) setTimeout(() => entry.map?.resize(), 20);
    }});
  }});
}});

document.getElementById("btn-overview").addEventListener("click", function() {{
  const panel = document.getElementById("overview-panel");
  const open = !panel.classList.contains("open");
  panel.classList.toggle("open", open);
  this.classList.toggle("active", open);
  if (open && !overviewMap) {{
    overviewMap = new maplibregl.Map({{ container: "overview-map", style: styleUrl(), center: [-105.16, 39.98], zoom: 11, attributionControl: {{ compact: true }} }});
    overviewMap.on("style.load", () => {{
      const features = [];
      const allPts = [];
      DATA.routes.forEach((route, i) => {{
        const color = route.status === "FAIL" ? "#ef4444" : `hsl(${{(i * 29) % 360}}, 80%, 60%)`;
        const pts = [];
        (route.segments || []).forEach(seg => (seg.c || []).forEach(p => pts.push(p)));
        const geo = toGeoLine(pts);
        if (geo.length >= 2) {{
          features.push({{ type: "Feature", geometry: {{ type: "LineString", coordinates: geo }}, properties: {{ color }} }});
          pts.forEach(p => allPts.push(p));
        }}
      }});
      overviewMap.addSource("gr-overview", {{ type: "geojson", data: {{ type: "FeatureCollection", features }} }});
      overviewMap.addLayer({{ id: "gr-overview-layer", type: "line", source: "gr-overview", paint: {{ "line-color": ["get", "color"], "line-width": 3.5, "line-opacity": 0.85 }} }});
      const bounds = boundsFromLatLngs(allPts);
      if (bounds) overviewMap.fitBounds(bounds, {{ padding: 24, duration: 0 }});
    }});
  }} else if (open && overviewMap) {{
    setTimeout(() => overviewMap.resize(), 20);
  }}
}});

document.getElementById("btn-basemap").addEventListener("click", function() {{
  mapTheme = mapTheme === "dark" ? "daylight" : "dark";
  this.textContent = mapTheme === "dark" ? "Daylight Map" : "Dark Map";
  const url = styleUrl();
  cardEntries.forEach(e => {{ if (e.map) e.map.setStyle(url); }});
  if (overviewMap) overviewMap.setStyle(url);
  if (modalMap) modalMap.setStyle(url);
}});

buildCards();
</script>
</body>
</html>
"""


def _run_scenario_request(api_base, sc):
    try:
        data = post_route(
            api_base,
            sc["start"],
            sc["end"],
            sc.get("waypoints"),
            weights=sc.get("weights"),
        )
        return data, None
    except Exception as exc:
        return None, exc


def _run_layer_request(api_base):
    try:
        return fetch_bike_routes(api_base, detail="full"), None
    except Exception as exc:
        return None, exc


def fetch_all_checks(api_base, scenarios, *, include_layers=False, workers=None):
    """Fetch scenario routes (and optional bike-routes GeoJSON) concurrently in deterministic order."""
    total_tasks = len(scenarios) + (1 if include_layers else 0)
    if total_tasks == 0:
        return [], (None, None)
    max_workers = max(1, workers if workers is not None else min(8, total_tasks))
    if max_workers == 1:
        scenario_outcomes = [_run_scenario_request(api_base, sc) for sc in scenarios]
        layer_outcome = _run_layer_request(api_base) if include_layers else (None, None)
        return scenario_outcomes, layer_outcome

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        scenario_futures = [pool.submit(_run_scenario_request, api_base, sc) for sc in scenarios]
        layer_future = pool.submit(_run_layer_request, api_base) if include_layers else None
        scenario_outcomes = [fut.result() for fut in scenario_futures]
        layer_outcome = layer_future.result() if layer_future is not None else (None, None)
    return scenario_outcomes, layer_outcome


def main():
    parser = argparse.ArgumentParser(description="Run Broomfield & Front Range corridor routing regressions")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE)
    parser.add_argument("--html", metavar="PATH", help="Write a single-page visual review HTML gallery to PATH")
    parser.add_argument("--open", action="store_true", help="Open the generated HTML gallery in the default browser")
    parser.add_argument(
        "--workers",
        type=int,
        default=min(8, max(1, len(SCENARIOS))),
        help="Concurrent route requests (default: up to 8)",
    )
    args = parser.parse_args()

    html_path = args.html
    if args.open and not html_path:
        html_path = os.path.join(tempfile.gettempdir(), "colorado-bike-map-golden-routes.html")

    scenario_outcomes, layer_outcome = fetch_all_checks(
        args.api_base,
        SCENARIOS,
        include_layers=bool(GOLDEN_LAYER_INSPECTIONS),
        workers=max(1, args.workers),
    )

    failures = []
    review_results = []
    for sc, (data, exc) in zip(SCENARIOS, scenario_outcomes):
        if exc is not None:
            print(f"[FAIL] {sc['name']}: request error: {exc}")
            failures.append(sc["name"])
            review_results.append({
                "name": sc["name"],
                "group": _scenario_group(sc["name"]),
                "status": "FAIL",
                "errors": [f"request error: {exc}"],
                "start": list(sc["start"]),
                "end": list(sc["end"]),
                "waypoints": sc.get("waypoints") or [],
                "weights": sc.get("weights"),
                "miles": 0.0,
                "sep_pct": 0.0,
                "quiet_pct": 0.0,
                "busy_road_m": 0.0,
                "unsafe_crossings": 0,
                "segments": [],
                "crossings": [],
                "region": "front_range",
            })
            continue

        s, errs = evaluate_scenario(sc, data)

        status = "PASS" if not errs else "FAIL"
        print(
            f"[{status}] {sc['name']} | {s['miles']:.2f} mi | "
            f"sep={s['sep_pct']:.1f}% quiet={s['quiet_pct']:.1f}% "
            f"busy={s['busy_road_m']:.0f}m unsafe_x={s['unsafe_crossings']}"
        )
        if errs:
            for e in errs:
                print(f"       -> {e}")
            failures.append(sc["name"])

        if html_path:
            merged_segs, crossings = compress_segments_for_map(data.get("segments", []))
            review_results.append({
                "name": sc["name"],
                "group": _scenario_group(sc["name"]),
                "status": status,
                "errors": errs,
                "start": list(sc["start"]),
                "end": list(sc["end"]),
                "waypoints": sc.get("waypoints") or [],
                "weights": sc.get("weights"),
                "miles": round(s["miles"], 2),
                "sep_pct": round(s["sep_pct"], 1),
                "quiet_pct": round(s["quiet_pct"], 1),
                "busy_road_m": round(s["busy_road_m"], 1),
                "unsafe_crossings": s["unsafe_crossings"],
                "segments": merged_segs,
                "crossings": crossings,
                "region": data.get("region", "front_range"),
            })

    layer_results = []
    if GOLDEN_LAYER_INSPECTIONS:
        bike_routes_geojson, layer_exc = layer_outcome
        if layer_exc is not None:
            print(f"[FAIL] official bike routes layer fetch error: {layer_exc}")
            bike_routes_geojson = None
        for spec in GOLDEN_LAYER_INSPECTIONS:
            res = evaluate_layer_inspection(spec, bike_routes_geojson)
            layer_results.append(res)
            counts = res["counts"]
            sub_counts = res.get("subtype_counts") or {}
            print(
                f"[{res['status']}] {res['name']} | "
                f"paths={counts['paths']} (sidepath={sub_counts.get('sidepath', 0)} soft={sub_counts.get('soft', 0)}) "
                f"lanes={counts['lanes']} xwalks={counts.get('connectors', 0)} "
                f"featured={len(res.get('featured_routes') or [])} verts={res['vertices_in_bbox']}"
            )
            if res["errors"]:
                for e in res["errors"]:
                    print(f"       -> {e}")
                failures.append(res["name"])

    if html_path:
        out_path = os.path.abspath(html_path)
        parent = os.path.dirname(out_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        html_doc = generate_golden_routes_html(
            review_results,
            args.api_base,
            layer_inspections=layer_results,
        )
        with open(out_path, "w", encoding="utf-8") as handle:
            handle.write(html_doc)
        print(f"\nWrote golden routes visual review page ({len(html_doc) // 1024} KB): {out_path}")
        if args.open:
            webbrowser.open(f"file://{out_path}")

    total_checks = len(SCENARIOS) + len(GOLDEN_LAYER_INSPECTIONS)
    if failures:
        print(f"\n{len(failures)}/{total_checks} corridor & layer regression checks failed.")
        return 1
    print(f"\nAll {total_checks}/{total_checks} corridor & layer regression checks passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
