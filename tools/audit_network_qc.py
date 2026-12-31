#!/usr/bin/env python3
"""Whole-network Quality Control (QC) audit engine for Colorado Bike Map.

Systematically detects, classifies, clusters, ranks, and visually reports
map-display / vector-tile defects (Phase A) and routing-graph / display-vs-router
alignment defects (Phase B) across the entire Front Range bike network.

Every display finding is tagged with its provenance root cause:
  - ``generalization_bug``: broken at overview zooms (z10-z14), connected/clean at z15
  - ``raw_gis_gap``: broken even at full street-level z15 geometry
  - ``tile_compile_drop``: present in GeoJSON but dropped/degraded during tippecanoe PMTiles compile

Phase B routing findings (enabled with ``--include-routing``) are tagged ``routing_graph_bug``.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
import datetime
import gzip
import html as html_lib
import json
import math
import os
import re
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from tile_generalization import DEFAULT_TIER_MIN_ZOOM, polyline_length_m

DEFAULT_PMTILES_PATH = os.path.join(BACKEND_DIR, "bike-routes.pmtiles")
DEFAULT_API_BASE = "http://localhost:8081"
PROD_APP_BASE = "https://bike.lockdev.com"
MAPLIBRE_CSS_CDN = "https://cdn.jsdelivr.net/npm/maplibre-gl@5.24.2/dist/maplibre-gl.css"
MAPLIBRE_JS_CDN = "https://cdn.jsdelivr.net/npm/maplibre-gl@5.24.2/dist/maplibre-gl.js"

ROOT_CAUSE_GEN = "generalization_bug"
ROOT_CAUSE_RAW = "raw_gis_gap"
ROOT_CAUSE_TILE = "tile_compile_drop"
ROOT_CAUSE_ROUTING = "routing_graph_bug"

ALL_PHASE_A_DETECTORS = (
    "zoom_component_splits",
    "floating_islands_and_slivers",
    "collinear_corridor_gaps",
    "cross_street_side_flips",
    "parallel_overview_lines",
    "category_color_flicker",
    "dangling_spurs_and_undershoots",
    "jurisdiction_seam_anomalies",
    "featured_continuity_and_labels",
    "pmtiles_sanity",
)

ALL_PHASE_B_DETECTORS = (
    "near_miss_unlinked_junctions",
    "disconnected_islands_and_oneway_traps",
    "illegal_dangerous_edge_leakage",
    "false_grade_separation_and_elevation_spikes",
    "display_vs_router_conflation_misses",
)

DETECTOR_LABELS = {
    "zoom_component_splits": "Zoom Component Splits (Pop-in Cliffs)",
    "floating_islands_and_slivers": "Floating Short Islands & Slivers",
    "collinear_corridor_gaps": "Collinear Corridor Gaps (Dashed Lines)",
    "cross_street_side_flips": "Cross-Street Side Flips",
    "parallel_overview_lines": "Parallel Overview Lines (z12-z13)",
    "category_color_flicker": "Category / Color Flicker (Barber-Pole)",
    "dangling_spurs_and_undershoots": "Dangling Spurs & T-Undershoots",
    "jurisdiction_seam_anomalies": "Jurisdiction Seam Anomalies",
    "featured_continuity_and_labels": "Featured Continuity & Label Hygiene",
    "pmtiles_sanity": "Compiled PMTiles Sanity",
    "near_miss_unlinked_junctions": "Near-Miss Unlinked Junctions",
    "disconnected_islands_and_oneway_traps": "Disconnected Islands & One-Way Traps",
    "illegal_dangerous_edge_leakage": "Illegal / Dangerous Edge Leakage",
    "false_grade_separation_and_elevation_spikes": "False Grade Separation & Elevation Spikes",
    "display_vs_router_conflation_misses": "Display-vs-Router Conflation Misses",
}

# Fallback Front Range region bounding boxes matching backend/graph_cache.py
REGION_BBOXES = {
    "boulder": (39.96, -105.30, 40.09, -105.18),
    "broomfield": (39.88, -105.17, 40.03, -104.98),
    "louisville_lafayette": (39.96, -105.17, 40.02, -105.07),
    "superior": (39.915, -105.195, 39.962, -105.125),
    "erie": (40.02, -105.095, 40.085, -104.995),
    "westminster": (39.85, -105.12, 39.91, -104.99),
    "arvada": (39.77, -105.19, 39.86, -105.03),
    "golden": (39.71, -105.26, 39.79, -105.15),
    "lakewood": (39.66, -105.17, 39.79, -105.04),
    "denver": (39.65, -105.06, 39.80, -104.88),
    "englewood": (39.62, -105.05, 39.675, -104.96),
    "littleton": (39.565, -105.08, 39.635, -104.96),
    "greenwood_village": (39.595, -104.97, 39.665, -104.80),
    "centennial": (39.555, -105.00, 39.605, -104.80),
    "highlands_ranch": (39.52, -105.06, 39.575, -104.88),
    "aurora": (39.595, -104.88, 39.775, -104.70),
    "thornton_northglenn": (39.85, -105.01, 39.99, -104.87),
    "brighton_commerce_city": (39.775, -104.96, 40.04, -104.70),
    "longmont": (40.10, -105.30, 40.25, -104.96),
    "loveland_berthoud": (40.27, -105.26, 40.42, -104.93),
}

# Junk/placeholder patterns for map display labels
JUNK_LABEL_EXACT = {
    "not applicable",
    "n/a",
    "na",
    "null",
    "none",
    "nil",
    "unknown",
    "unnamed",
    "unnamed path",
    "unnamed trail",
    "unnamed street",
    "unnamed route",
    "unnamed road",
    "tbd",
    "todo",
    "test",
    "temp",
    "do not add",
    "do not add to sea",
    "no name",
    "noname",
    "other",
    "misc",
    "error",
    "undefined",
    "nan",
    "-",
    "--",
    "?",
    "???",
}

_JUNK_LABEL_RE = re.compile(
    r"(^\s*[\d_\-#./]+\s*$"
    r"|\ufffd"
    r"|\?\?+"
    r"|^\s*(not\s+applicable|n/?a|null|none|unnamed\b|do\s+not\s+add)\b"
    r"|[<>{}\[\]|\\])",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Geometry & Spatial Index Primitives (stdlib-only)
# ---------------------------------------------------------------------------


def _scale_x(lat: float) -> float:
    return 111320.0 * math.cos(math.radians(lat))


def point_distance_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    cos_lat = math.cos(math.radians(0.5 * (lat1 + lat2)))
    dx = (lon2 - lon1) * 111320.0 * cos_lat
    dy = (lat2 - lat1) * 110540.0
    return math.hypot(dx, dy)


def point_to_segment_m(
    lon: float, lat: float, x1: float, y1: float, x2: float, y2: float
) -> tuple[float, float, float, float]:
    """Return (dist_m, t_clamped, closest_lon, closest_lat) from (lon, lat) to segment."""
    sx = _scale_x(lat)
    ax, ay = (x1 - lon) * sx, (y1 - lat) * 110540.0
    bx, by = (x2 - lon) * sx, (y2 - lat) * 110540.0
    vx, vy = bx - ax, by - ay
    seg_len2 = vx * vx + vy * vy
    if seg_len2 <= 1e-12:
        return math.hypot(ax, ay), 0.0, x1, y1
    t = -(ax * vx + ay * vy) / seg_len2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    cx = ax + t * vx
    cy = ay + t * vy
    return math.hypot(cx, cy), t, x1 + t * (x2 - x1), y1 + t * (y2 - y1)


def endpoint_outward_tangent(coords: list, at_end: bool = False) -> tuple[float, float]:
    """Return unit vector (tx, ty) in local meter plane pointing OUTWARD from endpoint."""
    if not coords or len(coords) < 2:
        return (0.0, 0.0)
    if not at_end:
        ax, ay = float(coords[0][0]), float(coords[0][1])
        sx = _scale_x(ay)
        for pt in coords[1:]:
            dx = (ax - float(pt[0])) * sx
            dy = (ay - float(pt[1])) * 110540.0
            d = math.hypot(dx, dy)
            if d > 1e-4:
                return (dx / d, dy / d)
    else:
        ax, ay = float(coords[-1][0]), float(coords[-1][1])
        sx = _scale_x(ay)
        for pt in reversed(coords[:-1]):
            dx = (ax - float(pt[0])) * sx
            dy = (ay - float(pt[1])) * 110540.0
            d = math.hypot(dx, dy)
            if d > 1e-4:
                return (dx / d, dy / d)
    return (0.0, 0.0)


def sample_polyline(coords: list, step_m: float = 15.0) -> list[tuple[float, float, float, float, float]]:
    """Sample polyline into [(mid_lon, mid_lat, tx, ty, seg_len_m), ...]."""
    out = []
    if not coords or len(coords) < 2:
        return out
    sx = _scale_x(float(coords[0][1]))
    for a, b in zip(coords, coords[1:]):
        ax, ay = float(a[0]), float(a[1])
        bx, by = float(b[0]), float(b[1])
        dx = (bx - ax) * sx
        dy = (by - ay) * 110540.0
        dist = math.hypot(dx, dy)
        if dist <= 1e-6:
            continue
        tx, ty = dx / dist, dy / dist
        n = max(1, int(math.ceil(dist / step_m)))
        sub_len = dist / n
        for k in range(n):
            t = (k + 0.5) / n
            out.append((ax + (bx - ax) * t, ay + (by - ay) * t, tx, ty, sub_len))
    return out


def polyline_midpoint(coords: list) -> tuple[float, float]:
    """Return (lon, lat) approximately at half the polyline length."""
    if not coords:
        return (0.0, 0.0)
    if len(coords) == 1:
        return (float(coords[0][0]), float(coords[0][1]))
    total = polyline_length_m(coords)
    if total <= 1e-6:
        return (float(coords[0][0]), float(coords[0][1]))
    half = 0.5 * total
    acc = 0.0
    for a, b in zip(coords, coords[1:]):
        d = point_distance_m(float(a[0]), float(a[1]), float(b[0]), float(b[1]))
        if acc + d >= half and d > 1e-6:
            t = (half - acc) / d
            return (
                float(a[0]) + (float(b[0]) - float(a[0])) * t,
                float(a[1]) + (float(b[1]) - float(a[1])) * t,
            )
        acc += d
    return (float(coords[-1][0]), float(coords[-1][1]))


def simplify_coords_for_report(coords: list, max_pts: int = 40) -> list[list[float]]:
    if not coords:
        return []
    if len(coords) <= max_pts:
        return [[round(float(p[0]), 6), round(float(p[1]), 6)] for p in coords]
    step = (len(coords) - 1) / float(max_pts - 1)
    out = []
    for i in range(max_pts):
        idx = min(len(coords) - 1, int(round(i * step)))
        p = coords[idx]
        out.append([round(float(p[0]), 6), round(float(p[1]), 6)])
    return out


class SpatialPointGrid:
    """Fast uniform lat/lon grid for radius queries over points."""

    def __init__(self, cell_deg: float = 0.0005):
        self.cell_deg = float(cell_deg)
        self.inv = 1.0 / self.cell_deg
        self.cells: dict[tuple[int, int], list] = defaultdict(list)

    def add(self, lon: float, lat: float, payload) -> None:
        key = (int(math.floor(lon * self.inv)), int(math.floor(lat * self.inv)))
        self.cells[key].append((lon, lat, payload))

    def query_radius(self, lon: float, lat: float, radius_m: float) -> list[tuple[float, float, float, object]]:
        if not self.cells:
            return []
        sx = _scale_x(lat)
        r_lat = radius_m / 110540.0
        r_lon = radius_m / sx if sx > 0 else r_lat
        cx0 = int(math.floor((lon - r_lon) * self.inv))
        cx1 = int(math.floor((lon + r_lon) * self.inv))
        cy0 = int(math.floor((lat - r_lat) * self.inv))
        cy1 = int(math.floor((lat + r_lat) * self.inv))
        r2 = radius_m * radius_m
        hits = []
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                for px, py, payload in self.cells.get((cx, cy), ()):
                    dx = (px - lon) * sx
                    dy = (py - lat) * 110540.0
                    d2 = dx * dx + dy * dy
                    if d2 <= r2:
                        hits.append((math.sqrt(d2), px, py, payload))
        return hits


class SpatialSegmentGrid:
    """Fast uniform lat/lon grid indexing line micro-segments for proximity & parallel queries."""

    def __init__(self, cell_deg: float = 0.0006):
        self.cell_deg = float(cell_deg)
        self.inv = 1.0 / self.cell_deg
        self.cells: dict[tuple[int, int], list] = defaultdict(list)
        self.max_seg_len_m = 0.0

    def add_polyline(self, coords: list, payload, step_m: float = 20.0) -> None:
        if not coords or len(coords) < 2:
            return
        sx = _scale_x(float(coords[0][1]))
        inv = self.inv
        for a, b in zip(coords, coords[1:]):
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            dx = (bx - ax) * sx
            dy = (by - ay) * 110540.0
            dist = math.hypot(dx, dy)
            if dist <= 1e-6:
                continue
            tx, ty = dx / dist, dy / dist
            steps = max(1, int(math.ceil(dist / step_m)))
            sub_len = dist / steps
            if sub_len > self.max_seg_len_m:
                self.max_seg_len_m = sub_len
            for k in range(steps):
                t0 = k / steps
                t1 = (k + 1) / steps
                x0 = ax + (bx - ax) * t0
                y0 = ay + (by - ay) * t0
                x1 = ax + (bx - ax) * t1
                y1 = ay + (by - ay) * t1
                mx = 0.5 * (x0 + x1)
                my = 0.5 * (y0 + y1)
                key = (int(math.floor(mx * inv)), int(math.floor(my * inv)))
                self.cells[key].append((x0, y0, x1, y1, tx, ty, sub_len, payload))

    def query_near_point(self, lon: float, lat: float, radius_m: float) -> list[tuple[float, float, float, float, float, object]]:
        """Return [(dist_m, closest_lon, closest_lat, tx, ty, payload), ...] within radius_m."""
        if not self.cells:
            return []
        sx = _scale_x(lat)
        search_r = radius_m + 0.5 * max(self.max_seg_len_m, 20.0) + 4.0
        r_lat = search_r / 110540.0
        r_lon = search_r / sx if sx > 0 else r_lat
        cx0 = int(math.floor((lon - r_lon) * self.inv))
        cx1 = int(math.floor((lon + r_lon) * self.inv))
        cy0 = int(math.floor((lat - r_lat) * self.inv))
        cy1 = int(math.floor((lat + r_lat) * self.inv))
        hits = []
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                for x0, y0, x1, y1, tx, ty, _slen, payload in self.cells.get((cx, cy), ()):
                    d, _t, clon, clat = point_to_segment_m(lon, lat, x0, y0, x1, y1)
                    if d <= radius_m:
                        hits.append((d, clon, clat, tx, ty, payload))
        return hits

    def query_parallel_abreast(
        self,
        lon: float,
        lat: float,
        tx: float,
        ty: float,
        min_perp_m: float,
        max_perp_m: float,
        min_alignment: float = 0.85,
        max_along_m: float = 4.0,
    ) -> list[tuple[float, object]]:
        """Return [(perp_m, payload), ...] for segments running parallel abreast."""
        if not self.cells or (tx == 0.0 and ty == 0.0):
            return []
        sx = _scale_x(lat)
        search_r = max_perp_m + 0.5 * max(self.max_seg_len_m, 20.0) + max_along_m + 4.0
        r_lat = search_r / 110540.0
        r_lon = search_r / sx if sx > 0 else r_lat
        cx0 = int(math.floor((lon - r_lon) * self.inv))
        cx1 = int(math.floor((lon + r_lon) * self.inv))
        cy0 = int(math.floor((lat - r_lat) * self.inv))
        cy1 = int(math.floor((lat + r_lat) * self.inv))
        hits = []
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                for x0, y0, _x1, _y1, ptx, pty, seg_len, payload in self.cells.get((cx, cy), ()):
                    if abs(tx * ptx + ty * pty) < min_alignment:
                        continue
                    vx = (lon - x0) * sx
                    vy = (lat - y0) * 110540.0
                    perp = abs(vx * (-pty) + vy * ptx)
                    if perp < min_perp_m or perp > max_perp_m:
                        continue
                    along = vx * ptx + vy * pty
                    slack = min(max_along_m, 0.25 * perp)
                    if -slack <= along <= seg_len + slack:
                        hits.append((perp, payload))
        return hits


class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x: int) -> int:
        p = self.parent
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1


# ---------------------------------------------------------------------------
# Feature Normalization & Region Helpers
# ---------------------------------------------------------------------------


def classify_region(lat: float, lon: float) -> tuple[str, str]:
    """Return (coarse_region, subregion) where coarse_region is boulder|broomfield|corridor."""
    # Match overlapping corridor/metro bboxes by smallest area (consistent with backend/web/iOS clients)
    corridor_matches: list[tuple[float, str]] = []
    for sub in (
        "superior",
        "louisville_lafayette",
        "erie",
        "westminster",
        "golden",
        "arvada",
        "lakewood",
        "englewood",
        "littleton",
        "greenwood_village",
        "centennial",
        "highlands_ranch",
        "aurora",
        "thornton_northglenn",
        "brighton_commerce_city",
        "longmont",
        "loveland_berthoud",
        "denver",
    ):
        s, w, n, e = REGION_BBOXES[sub]
        if s <= lat <= n and w <= lon <= e:
            area = abs(n - s) * abs(e - w)
            corridor_matches.append((area, sub))
    if corridor_matches:
        corridor_matches.sort()
        return ("corridor", corridor_matches[0][1])
    bs, bw, bn, be = REGION_BBOXES["boulder"]
    if bs <= lat <= bn and bw <= lon <= be:
        return ("boulder", "boulder")
    brs, brw, brn, bre = REGION_BBOXES["broomfield"]
    if brs <= lat <= brn and brw <= lon <= bre:
        return ("broomfield", "broomfield")
    return ("corridor", "front_range")


def feature_minzoom(feat: dict) -> int:
    tip = feat.get("tippecanoe") or {}
    if tip.get("minzoom") is not None:
        try:
            return int(tip["minzoom"])
        except (TypeError, ValueError):
            pass
    props = feat.get("properties") or {}
    try:
        tier = int(props.get("bike_tier") or 4)
    except (TypeError, ValueError):
        tier = 4
    return int(DEFAULT_TIER_MIN_ZOOM.get(tier, 13))


def feature_maxzoom(feat: dict) -> int:
    tip = feat.get("tippecanoe") or {}
    if tip.get("maxzoom") is not None:
        try:
            return int(tip["maxzoom"])
        except (TypeError, ValueError):
            pass
    return 99


def prepare_display_features(geojson: dict) -> list[dict]:
    """Extract normalized records for all LineString features in a FeatureCollection."""
    records = []
    for idx, feat in enumerate(geojson.get("features") or []):
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        if gtype == "LineString":
            lines = [geom.get("coordinates") or []]
        elif gtype == "MultiLineString":
            lines = geom.get("coordinates") or []
        else:
            continue
        props = feat.get("properties") or {}
        mz = feature_minzoom(feat)
        mz_max = feature_maxzoom(feat)
        try:
            tier = int(props.get("bike_tier") or 4)
        except (TypeError, ValueError):
            tier = 4
        cat = str(props.get("route_category") or "").strip()
        sub = str(props.get("path_subtype") or "").strip()
        featured = str(props.get("featured_route") or "").strip()
        label_name = str(props.get("label_name") or "").strip()
        name = str(props.get("name") or "").strip()
        fac_type = str(props.get("FACILITYTYPE") or "").strip()
        src_region = str(props.get("source_region") or props.get("SOURCE_REGION") or "").strip().lower()
        for part_i, raw_coords in enumerate(lines):
            coords = [
                [float(p[0]), float(p[1])]
                for p in (raw_coords or [])
                if isinstance(p, (list, tuple)) and len(p) >= 2
            ]
            if len(coords) < 2:
                continue
            length_m = polyline_length_m(coords)
            mid_lon, mid_lat = polyline_midpoint(coords)
            t_start = endpoint_outward_tangent(coords, at_end=False)
            t_end = endpoint_outward_tangent(coords, at_end=True)
            records.append(
                {
                    "idx": len(records),
                    "orig_idx": idx,
                    "part_idx": part_i,
                    "coords": coords,
                    "length_m": length_m,
                    "mid_lon": mid_lon,
                    "mid_lat": mid_lat,
                    "start": (coords[0][0], coords[0][1]),
                    "end": (coords[-1][0], coords[-1][1]),
                    "t_start": t_start,
                    "t_end": t_end,
                    "minzoom": mz,
                    "maxzoom": mz_max,
                    "bike_tier": tier,
                    "route_category": cat,
                    "path_subtype": sub,
                    "style_key": f"{cat}:{sub}" if sub else cat,
                    "featured_route": featured,
                    "label_name": label_name,
                    "name": name,
                    "facility_type": fac_type,
                    "source_region": src_region,
                    "is_connector": cat == "connectors",
                    "props": props,
                }
            )
    return records


def best_corridor_name(rec: dict) -> str:
    for val in (rec.get("label_name"), rec.get("featured_route"), rec.get("name"), rec.get("facility_type")):
        s = str(val or "").strip()
        if s and s.lower() not in JUNK_LABEL_EXACT:
            return s
    return rec.get("style_key") or "Unnamed Corridor"


def compute_severity_score(
    detector: str,
    severity: str,
    root_cause: str,
    zoom: int | None = None,
    featured_route: str = "",
    bike_tier: int = 4,
    extra_weight: float = 1.0,
) -> float:
    base_by_sev = {"critical": 45.0, "high": 30.0, "medium": 16.0, "low": 8.0}
    rc_mult = {
        ROOT_CAUSE_TILE: 2.2,
        ROOT_CAUSE_GEN: 2.0,
        ROOT_CAUSE_ROUTING: 1.6,
        ROOT_CAUSE_RAW: 1.0,
    }
    score = base_by_sev.get(severity, 12.0) * rc_mult.get(root_cause, 1.0)
    if featured_route:
        score *= 1.8
    elif bike_tier <= 2:
        score *= 1.4
    elif bike_tier == 3:
        score *= 1.15
    if zoom is not None:
        if zoom <= 12:
            score *= 1.3
        elif zoom == 13:
            score *= 1.15
        elif zoom == 14:
            score *= 1.05
    if detector in ("zoom_component_splits", "collinear_corridor_gaps", "cross_street_side_flips", "featured_continuity_and_labels"):
        score *= 1.15
    return round(score * extra_weight, 2)


def make_finding(
    *,
    detector: str,
    subtype: str,
    phase: str,
    root_cause: str,
    severity: str,
    zoom: int | None,
    lat: float,
    lon: float,
    corridor_name: str,
    message: str,
    featured_route: str = "",
    route_category: str = "",
    path_subtype: str = "",
    bike_tier: int = 4,
    metrics: dict | None = None,
    geometries: list | None = None,
    extra_weight: float = 1.0,
) -> dict:
    region, subregion = classify_region(lat, lon)
    score = compute_severity_score(
        detector=detector,
        severity=severity,
        root_cause=root_cause,
        zoom=zoom,
        featured_route=featured_route,
        bike_tier=bike_tier,
        extra_weight=extra_weight,
    )
    return {
        "detector": detector,
        "subtype": subtype,
        "phase": phase,
        "root_cause": root_cause,
        "severity": severity,
        "severity_score": score,
        "zoom": zoom,
        "lat": round(float(lat), 6),
        "lon": round(float(lon), 6),
        "region": region,
        "subregion": subregion,
        "corridor_name": corridor_name,
        "featured_route": featured_route,
        "route_category": route_category,
        "path_subtype": path_subtype,
        "bike_tier": int(bike_tier),
        "message": message,
        "metrics": metrics or {},
        "geometries": geometries or [],
    }


def _line_geom(coords: list, role: str = "offending", label: str = "") -> dict:
    return {
        "type": "LineString",
        "coordinates": simplify_coords_for_report(coords),
        "role": role,
        "label": label,
    }


# ---------------------------------------------------------------------------
# Topology Builders for Display Network at Zoom Z
# ---------------------------------------------------------------------------


def build_connected_components(
    records: list[dict],
    indices: list[int],
    endpoint_snap_m: float = 10.0,
    tjunction_snap_m: float = 6.0,
) -> tuple[dict[int, int], dict[int, list[int]]]:
    """Compute connected components over `indices` using endpoint + T-junction snapping.

    Returns (rec_idx -> comp_id, comp_id -> [rec_idx, ...]).
    """
    n = len(indices)
    if n == 0:
        return {}, {}
    uf = UnionFind(n)
    ep_grid = SpatialPointGrid(cell_deg=0.0003)
    seg_grid = SpatialSegmentGrid(cell_deg=0.0006)

    for local_i, r_idx in enumerate(indices):
        rec = records[r_idx]
        s_lon, s_lat = rec["start"]
        e_lon, e_lat = rec["end"]
        for _d, _px, _py, other_li in ep_grid.query_radius(s_lon, s_lat, endpoint_snap_m):
            uf.union(local_i, other_li)
        for _d, _px, _py, other_li in ep_grid.query_radius(e_lon, e_lat, endpoint_snap_m):
            uf.union(local_i, other_li)
        ep_grid.add(s_lon, s_lat, local_i)
        ep_grid.add(e_lon, e_lat, local_i)
        if tjunction_snap_m > 0:
            seg_grid.add_polyline(rec["coords"], local_i, step_m=25.0)

    if tjunction_snap_m > 0:
        for local_i, r_idx in enumerate(indices):
            rec = records[r_idx]
            for lon, lat in (rec["start"], rec["end"]):
                for _d, _clon, _clat, _tx, _ty, other_li in seg_grid.query_near_point(lon, lat, tjunction_snap_m):
                    if other_li != local_i:
                        uf.union(local_i, other_li)

    root_to_cid: dict[int, int] = {}
    rec_to_comp: dict[int, int] = {}
    comp_members: dict[int, list[int]] = defaultdict(list)
    for local_i, r_idx in enumerate(indices):
        root = uf.find(local_i)
        cid = root_to_cid.get(root)
        if cid is None:
            cid = len(root_to_cid)
            root_to_cid[root] = cid
        rec_to_comp[r_idx] = cid
        comp_members[cid].append(r_idx)
    return rec_to_comp, dict(comp_members)


def build_zoom_context(records: list[dict], z: int, include_connectors: bool = False) -> dict:
    """Build reusable visibility, segment grid, endpoint grid, and degree-1 endpoint list at zoom z."""
    vis_all = [r["idx"] for r in records if r["minzoom"] <= z <= r.get("maxzoom", 99)]
    vis_non_conn = [i for i in vis_all if not records[i]["is_connector"]]
    active = vis_all if include_connectors else vis_non_conn

    seg_grid = SpatialSegmentGrid(cell_deg=0.0006)
    ep_grid = SpatialPointGrid(cell_deg=0.0003)
    for r_idx in active:
        rec = records[r_idx]
        seg_grid.add_polyline(rec["coords"], r_idx, step_m=20.0)
        ep_grid.add(rec["start"][0], rec["start"][1], (r_idx, 0))
        ep_grid.add(rec["end"][0], rec["end"][1], (r_idx, 1))

    # Identify true degree-1 endpoints (not touching any other visible line within 5.0 m)
    dangling_eps = []  # list of (r_idx, end_flag, lon, lat, tx, ty)
    for r_idx in active:
        rec = records[r_idx]
        if rec["length_m"] < 2.0:
            continue
        for end_flag, (lon, lat), (tx, ty) in (
            (0, rec["start"], rec["t_start"]),
            (1, rec["end"], rec["t_end"]),
        ):
            if tx == 0.0 and ty == 0.0:
                continue
            touched = False
            for _d, _clon, _clat, _otx, _oty, o_idx in seg_grid.query_near_point(lon, lat, 5.0):
                if o_idx != r_idx:
                    touched = True
                    break
            if not touched:
                dangling_eps.append((r_idx, end_flag, lon, lat, tx, ty))

    dangling_grid = SpatialPointGrid(cell_deg=0.0010)
    for ep_i, (_r_idx, _ef, lon, lat, _tx, _ty) in enumerate(dangling_eps):
        dangling_grid.add(lon, lat, ep_i)

    return {
        "z": z,
        "vis_all": vis_all,
        "vis_non_conn": vis_non_conn,
        "active": active,
        "seg_grid": seg_grid,
        "ep_grid": ep_grid,
        "dangling_eps": dangling_eps,
        "dangling_grid": dangling_grid,
    }


# ---------------------------------------------------------------------------
# Phase A — Display / Vector-Tile Detectors (1..10)
# ---------------------------------------------------------------------------


def detect_zoom_component_splits(
    records: list[dict],
    zooms: list[int],
    z15_rec_to_comp: dict[int, int],
    zoom_comps: dict[int, tuple[dict[int, int], dict[int, list[int]]]],
) -> list[dict]:
    """Detector 1: Features in the same z15 connected component split into >=2 components at z12-z14."""
    findings = []
    # Pre-index deferred (higher-minzoom) segments so we can pinpoint hidden bridging features
    z15_seg_grid = SpatialSegmentGrid(cell_deg=0.0006)
    for rec in records:
        z15_seg_grid.add_polyline(rec["coords"], rec["idx"], step_m=20.0)

    for z in zooms:
        if z >= 15:
            continue
        rec_to_comp_z, comp_members_z = zoom_comps[z]
        # Group z-components by their parent z15 component
        z15_to_z_comps: dict[int, set[int]] = defaultdict(set)
        for r_idx, cid_z in rec_to_comp_z.items():
            if records[r_idx]["is_connector"]:
                continue
            cid_15 = z15_rec_to_comp.get(r_idx)
            if cid_15 is not None:
                z15_to_z_comps[cid_15].add(cid_z)

        for cid_15, child_cids in z15_to_z_comps.items():
            if len(child_cids) < 2:
                continue
            # Filter to significant fragments (>= 40 m) so tiny 5 m shards don't dominate
            sig_frags = []
            for cid_z in child_cids:
                members = [m for m in comp_members_z[cid_z] if not records[m]["is_connector"]]
                tot_len = sum(records[m]["length_m"] for m in members)
                if tot_len >= 40.0 and members:
                    sig_frags.append((cid_z, tot_len, members))
            if len(sig_frags) < 2:
                continue
            sig_frags.sort(key=lambda x: -x[1])

            # Build endpoint spatial index across fragments to locate exact split gaps between fragments
            frag_ep_grid = SpatialPointGrid(cell_deg=0.0015)
            frag_eps = []
            for f_rank, (cid_z, tot_len, members) in enumerate(sig_frags):
                for r_idx in members:
                    rec = records[r_idx]
                    for lon, lat in (rec["start"], rec["end"]):
                        frag_ep_grid.add(lon, lat, (f_rank, r_idx))
                        frag_eps.append((f_rank, r_idx, lon, lat))

            # For each secondary fragment (rank >= 1), find its closest break to a different fragment
            # and deduplicate symmetric fragment pairs
            best_break_by_pair: dict[tuple[int, int], tuple[float, int, int, float, float, float, float]] = {}
            for f_rank, r_idx, lon, lat in frag_eps:
                if f_rank == 0:
                    continue
                # Search up to 350 m for the nearest opposing fragment endpoint
                best = None
                for d, px, py, (o_rank, o_idx) in frag_ep_grid.query_radius(lon, lat, 350.0):
                    if o_rank == f_rank:
                        continue
                    if best is None or d < best[0]:
                        best = (d, r_idx, o_idx, lon, lat, px, py, o_rank)
                if best is not None:
                    d, r_a, r_b, lon_a, lat_a, lon_b, lat_b, o_rank = best
                    pair_key = (min(f_rank, o_rank), max(f_rank, o_rank))
                    prev = best_break_by_pair.get(pair_key)
                    if prev is None or d < prev[0]:
                        best_break_by_pair[pair_key] = (d, r_a, r_b, lon_a, lat_a, lon_b, lat_b)

            # Cap per-z15-component reports via MST over fragment breaks (so N fragments produce N-1 breaks)
            sorted_breaks = sorted(best_break_by_pair.items(), key=lambda kv: kv[1][0])
            uf_frag = UnionFind(len(sig_frags))
            for (fa, fb), (gap_m, r_a, r_b, lon_a, lat_a, lon_b, lat_b) in sorted_breaks:
                if uf_frag.find(fa) == uf_frag.find(fb):
                    continue
                uf_frag.union(fa, fb)
                rec_a, rec_b = records[r_a], records[r_b]
                mid_lon = 0.5 * (lon_a + lon_b)
                mid_lat = 0.5 * (lat_a + lat_b)
                # Find deferred z15 bridge features near midpoint
                bridge_idxs = set()
                for _d, _cl, _ct, _tx, _ty, cand_idx in z15_seg_grid.query_near_point(mid_lon, mid_lat, max(25.0, 0.6 * gap_m)):
                    if records[cand_idx]["minzoom"] > z:
                        bridge_idxs.add(cand_idx)
                featured = rec_a["featured_route"] or rec_b["featured_route"]
                tier = min(rec_a["bike_tier"], rec_b["bike_tier"])
                name = best_corridor_name(rec_a) if rec_a["label_name"] or rec_a["featured_route"] else best_corridor_name(rec_b)
                frag_min_len = min(sig_frags[fa][1], sig_frags[fb][1])
                sev = "critical" if (featured or (z <= 12 and frag_min_len >= 250.0)) else ("high" if frag_min_len >= 120.0 else "medium")
                geoms = [
                    _line_geom(rec_a["coords"], role="offending", label=f"Fragment A (z{rec_a['minzoom']})"),
                    _line_geom(rec_b["coords"], role="offending", label=f"Fragment B (z{rec_b['minzoom']})"),
                    _line_geom([[lon_a, lat_a], [lon_b, lat_b]], role="gap", label=f"Split gap ({gap_m:.0f} m)"),
                ]
                for b_idx in list(bridge_idxs)[:2]:
                    b_rec = records[b_idx]
                    geoms.append(_line_geom(b_rec["coords"], role="hidden_z15", label=f"Deferred to z{b_rec['minzoom']}"))
                findings.append(
                    make_finding(
                        detector="zoom_component_splits",
                        subtype="pop_in_cliff",
                        phase="display",
                        root_cause=ROOT_CAUSE_GEN,
                        severity=sev,
                        zoom=z,
                        lat=mid_lat,
                        lon=mid_lon,
                        corridor_name=name,
                        featured_route=featured,
                        route_category=rec_a["route_category"],
                        path_subtype=rec_a["path_subtype"],
                        bike_tier=tier,
                        message=(
                            f"z15 connected corridor splits at z{z} across a {gap_m:.0f} m gap "
                            f"({len(sig_frags)} fragments; {len(bridge_idxs)} deferred z>{z} bridge segment(s))."
                        ),
                        metrics={
                            "gap_m": round(gap_m, 1),
                            "fragments_count": len(sig_frags),
                            "smaller_fragment_m": round(frag_min_len, 1),
                            "hidden_bridge_count": len(bridge_idxs),
                        },
                        geometries=geoms,
                    )
                )
    return findings


def detect_floating_islands_and_slivers(
    records: list[dict],
    zooms: list[int],
    z15_rec_to_comp: dict[int, int],
    z15_comp_lengths: dict[int, float],
    zoom_comps: dict[int, tuple[dict[int, int], dict[int, list[int]]]],
) -> tuple[list[dict], dict[str, dict[str, int]]]:
    """Detector 2: Floating short islands (<400m at z12-z13), micro-slivers (<2m), exact duplicates, 180° hairpins."""
    findings = []
    island_breakdown: dict[str, dict[str, int]] = {}

    # 2a. Floating short islands (< 400 m) at z12-z13
    for z in zooms:
        if z not in (12, 13):
            continue
        _r2c, comp_members = zoom_comps[z]
        cat_counts: Counter = Counter()
        for cid, members in comp_members.items():
            non_conn = [m for m in members if not records[m]["is_connector"]]
            if not non_conn:
                continue
            tot_len = sum(records[m]["length_m"] for m in non_conn)
            if tot_len >= 400.0:
                continue
            rep = max(non_conn, key=lambda idx: records[idx]["length_m"])
            rec = records[rep]
            style_key = rec["style_key"] or rec["route_category"] or "unknown"
            cat_counts[style_key] += 1

            # Check if connected to >= 400 m component at z15 -> generalization_bug vs raw_gis_gap
            z15_cid = z15_rec_to_comp.get(rep)
            z15_len = z15_comp_lengths.get(z15_cid, tot_len) if z15_cid is not None else tot_len
            is_gen = z15_len >= 400.0 and z15_len > tot_len * 1.25
            rc = ROOT_CAUSE_GEN if is_gen else ROOT_CAUSE_RAW
            sev = "high" if (is_gen and (rec["featured_route"] or tot_len < 150.0)) else ("medium" if is_gen else "low")
            geoms = [_line_geom(records[m]["coords"], role="offending", label=records[m]["style_key"]) for m in non_conn[:5]]
            findings.append(
                make_finding(
                    detector="floating_islands_and_slivers",
                    subtype="floating_short_island",
                    phase="display",
                    root_cause=rc,
                    severity=sev,
                    zoom=z,
                    lat=rec["mid_lat"],
                    lon=rec["mid_lon"],
                    corridor_name=best_corridor_name(rec),
                    featured_route=rec["featured_route"],
                    route_category=rec["route_category"],
                    path_subtype=rec["path_subtype"],
                    bike_tier=rec["bike_tier"],
                    message=(
                        f"Isolated {tot_len:.0f} m {style_key} island at z{z} "
                        + (f"(part of {z15_len:.0f} m component at z15)." if is_gen else "(disconnected even at z15).")
                    ),
                    metrics={
                        "island_length_m": round(tot_len, 1),
                        "z15_component_length_m": round(z15_len, 1),
                        "segment_count": len(non_conn),
                    },
                    geometries=geoms,
                )
            )
        island_breakdown[str(z)] = dict(cat_counts.most_common())

    # 2b, 2c, 2d operate on full z15 feature set
    seen_geom_keys: dict[tuple, int] = {}
    for rec in records:
        coords = rec["coords"]
        # 2b. Micro-sliver (< 2.0 m)
        if rec["length_m"] < 2.0:
            findings.append(
                make_finding(
                    detector="floating_islands_and_slivers",
                    subtype="micro_sliver",
                    phase="display",
                    root_cause=ROOT_CAUSE_RAW,
                    severity="low",
                    zoom=max(15, rec["minzoom"]),
                    lat=rec["mid_lat"],
                    lon=rec["mid_lon"],
                    corridor_name=best_corridor_name(rec),
                    featured_route=rec["featured_route"],
                    route_category=rec["route_category"],
                    path_subtype=rec["path_subtype"],
                    bike_tier=rec["bike_tier"],
                    message=f"Degenerate micro-sliver geometry ({rec['length_m']:.2f} m).",
                    metrics={"length_m": round(rec["length_m"], 3)},
                    geometries=[_line_geom(coords, role="offending", label="Micro-sliver")],
                )
            )

        # 2c. Exact duplicate lines (forward or reversed, 6-decimal precision)
        norm_fwd = tuple((round(p[0], 6), round(p[1], 6)) for p in coords)
        norm_rev = norm_fwd[::-1]
        canon = norm_fwd if norm_fwd <= norm_rev else norm_rev
        prev_idx = seen_geom_keys.get(canon)
        if prev_idx is not None:
            prev_rec = records[prev_idx]
            # Distinct official loop overlay sharing a trail centerline is intentional if one is featured loop
            if not (
                (rec["source_region"] == "official_loop") != (prev_rec["source_region"] == "official_loop")
            ):
                vis_z = max(rec["minzoom"], prev_rec["minzoom"])
                findings.append(
                    make_finding(
                        detector="floating_islands_and_slivers",
                        subtype="exact_duplicate",
                        phase="display",
                        root_cause=ROOT_CAUSE_RAW,
                        severity="medium" if vis_z <= 13 else "low",
                        zoom=vis_z,
                        lat=rec["mid_lat"],
                        lon=rec["mid_lon"],
                        corridor_name=best_corridor_name(rec),
                        featured_route=rec["featured_route"] or prev_rec["featured_route"],
                        route_category=rec["route_category"],
                        path_subtype=rec["path_subtype"],
                        bike_tier=min(rec["bike_tier"], prev_rec["bike_tier"]),
                        message=(
                            f"Exact duplicate LineString ({rec['length_m']:.0f} m; "
                            f"{rec['style_key']} vs {prev_rec['style_key']})."
                        ),
                        metrics={"length_m": round(rec["length_m"], 1)},
                        geometries=[_line_geom(coords, role="offending", label="Duplicate line")],
                    )
                )
        else:
            seen_geom_keys[canon] = rec["idx"]

        # 2d. 180° folded-back hairpin spikes
        if len(coords) >= 3:
            sx = _scale_x(rec["mid_lat"])
            spike_pt = None
            spike_angle = 0.0
            for i in range(1, len(coords) - 1):
                ax, ay = coords[i - 1][0], coords[i - 1][1]
                bx, by = coords[i][0], coords[i][1]
                cx, cy = coords[i + 1][0], coords[i + 1][1]
                v1x, v1y = (bx - ax) * sx, (by - ay) * 110540.0
                v2x, v2y = (cx - bx) * sx, (cy - by) * 110540.0
                l1 = math.hypot(v1x, v1y)
                l2 = math.hypot(v2x, v2y)
                if l1 < 1.0 or l2 < 1.0:
                    continue
                dot = (v1x * v2x + v1y * v2y) / (l1 * l2)
                if dot <= -0.985:  # >= 170° fold-back spike
                    deg = math.degrees(math.acos(max(-1.0, min(1.0, dot))))
                    spike_pt = (bx, by)
                    spike_angle = deg
                    break
            if spike_pt is not None:
                findings.append(
                    make_finding(
                        detector="floating_islands_and_slivers",
                        subtype="hairpin_spike",
                        phase="display",
                        root_cause=ROOT_CAUSE_RAW,
                        severity="medium" if rec["minzoom"] <= 13 else "low",
                        zoom=max(15, rec["minzoom"]),
                        lat=spike_pt[1],
                        lon=spike_pt[0],
                        corridor_name=best_corridor_name(rec),
                        featured_route=rec["featured_route"],
                        route_category=rec["route_category"],
                        path_subtype=rec["path_subtype"],
                        bike_tier=rec["bike_tier"],
                        message=f"Folded-back {spike_angle:.1f}° hairpin spike inside LineString ({rec['length_m']:.0f} m).",
                        metrics={"turn_angle_deg": round(spike_angle, 1), "length_m": round(rec["length_m"], 1)},
                        geometries=[_line_geom(coords, role="offending", label="Hairpin spike")],
                    )
                )

    return findings, island_breakdown


def detect_collinear_corridor_gaps(
    records: list[dict],
    zooms: list[int],
    zoom_ctxs: dict[int, dict],
    z15_seg_grid: SpatialSegmentGrid,
    z15_rec_to_comp: dict[int, int],
) -> list[dict]:
    """Detector 3: Opposing degree-1 endpoints facing each other across 8-100 m along the same bearing."""
    findings = []
    for z in zooms:
        ctx = zoom_ctxs[z]
        eps = ctx["dangling_eps"]
        ep_grid = ctx["dangling_grid"]
        seg_grid = ctx["seg_grid"]
        seen_pairs = set()

        for i, (r_a, _ef_a, lon_a, lat_a, ta_x, ta_y) in enumerate(eps):
            sx = _scale_x(lat_a)
            best = None
            for d, lon_b, lat_b, j in ep_grid.query_radius(lon_a, lat_a, 100.0):
                if j <= i or d < 8.0:
                    continue
                r_b, _ef_b, _lb, _tb, tb_x, tb_y = eps[j]
                if r_b == r_a:
                    continue
                dx = (lon_b - lon_a) * sx
                dy = (lat_b - lat_a) * 110540.0
                dist = math.hypot(dx, dy)
                if dist < 8.0 or dist > 100.0:
                    continue
                ux, uy = dx / dist, dy / dist
                dot_a = ta_x * ux + ta_y * uy
                dot_b = tb_x * (-ux) + tb_y * (-uy)
                if dot_a < 0.85 or dot_b < 0.85:
                    continue
                # Lateral offset from ray must stay small (< 8 m) to distinguish from side flips
                perp_a = abs(dx * (-ta_y) + dy * ta_x)
                perp_b = abs((-dx) * (-tb_y) + (-dy) * tb_x)
                if max(perp_a, perp_b) >= 8.0:
                    continue
                if best is None or dist < best[0]:
                    best = (dist, j, r_b, lon_b, lat_b, max(perp_a, perp_b), ux, uy)

            if best is None:
                continue
            dist, j, r_b, lon_b, lat_b, lateral_m, ux, uy = best
            pair_key = (min(r_a, r_b), max(r_a, r_b))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)

            mid_lon, mid_lat = 0.5 * (lon_a + lon_b), 0.5 * (lat_a + lat_b)
            # Skip if already physically bridged by a visible segment at zoom z
            already_bridged = False
            for _d, _cl, _ct, otx, oty, o_idx in seg_grid.query_near_point(mid_lon, mid_lat, 6.0):
                if o_idx not in (r_a, r_b) and abs(otx * ux + oty * uy) >= 0.70:
                    already_bridged = True
                    break
            if already_bridged:
                continue

            # Check whether a hidden z15 segment (minzoom > z) bridges the gap
            hidden_bridges = []
            if z < 15:
                for _d, _cl, _ct, otx, oty, o_idx in z15_seg_grid.query_near_point(mid_lon, mid_lat, 10.0):
                    if records[o_idx]["minzoom"] > z and abs(otx * ux + oty * uy) >= 0.75:
                        hidden_bridges.append(o_idx)
            same_z15_comp = (
                z < 15
                and z15_rec_to_comp.get(r_a) is not None
                and z15_rec_to_comp.get(r_a) == z15_rec_to_comp.get(r_b)
            )
            is_gen = bool(hidden_bridges) or same_z15_comp

            rec_a, rec_b = records[r_a], records[r_b]
            featured = rec_a["featured_route"] or rec_b["featured_route"]
            tier = min(rec_a["bike_tier"], rec_b["bike_tier"])
            name = best_corridor_name(rec_a) if rec_a["label_name"] or rec_a["featured_route"] else best_corridor_name(rec_b)
            rc = ROOT_CAUSE_GEN if is_gen else ROOT_CAUSE_RAW
            sev = "critical" if (is_gen and (featured or hidden_bridges)) else ("high" if is_gen or featured else "medium")
            geoms = [
                _line_geom(rec_a["coords"], role="offending", label=f"End A ({rec_a['style_key']})"),
                _line_geom(rec_b["coords"], role="offending", label=f"End B ({rec_b['style_key']})"),
                _line_geom([[lon_a, lat_a], [lon_b, lat_b]], role="gap", label=f"Gap ({dist:.0f} m)"),
            ]
            for h_idx in hidden_bridges[:2]:
                geoms.append(_line_geom(records[h_idx]["coords"], role="hidden_z15", label=f"Hidden z{records[h_idx]['minzoom']} bridge"))

            findings.append(
                make_finding(
                    detector="collinear_corridor_gaps",
                    subtype="dashed_line_gen_bridged" if hidden_bridges else ("dashed_line_gen" if is_gen else "dashed_line_raw"),
                    phase="display",
                    root_cause=rc,
                    severity=sev,
                    zoom=z,
                    lat=mid_lat,
                    lon=mid_lon,
                    corridor_name=name,
                    featured_route=featured,
                    route_category=rec_a["route_category"],
                    path_subtype=rec_a["path_subtype"],
                    bike_tier=tier,
                    message=(
                        f"Collinear {dist:.0f} m corridor gap at z{z} "
                        + (
                            f"(bridged by {len(hidden_bridges)} hidden z>{z} segment(s) — generalization break!)."
                            if hidden_bridges
                            else ("(connected at z15)." if is_gen else "(broken even at z15).")
                        )
                    ),
                    metrics={
                        "gap_m": round(dist, 1),
                        "lateral_offset_m": round(lateral_m, 1),
                        "hidden_bridge_count": len(hidden_bridges),
                    },
                    geometries=geoms,
                )
            )
    return findings


def detect_cross_street_side_flips(
    records: list[dict],
    zooms: list[int],
    zoom_ctxs: dict[int, dict],
    z15_seg_grid: SpatialSegmentGrid,
    z15_rec_to_comp: dict[int, int],
) -> list[dict]:
    """Detector 4: Opposing degree-1 endpoints shifted 8-40 m laterally across a street with no connector."""
    findings = []
    # Index z15 endpoints for fast check of whether a same-side continuation was deferred at z < 15
    z15_ep_grid = SpatialPointGrid(cell_deg=0.0003)
    for rec in records:
        if rec["is_connector"]:
            continue
        z15_ep_grid.add(rec["start"][0], rec["start"][1], (rec["idx"], rec["t_start"]))
        z15_ep_grid.add(rec["end"][0], rec["end"][1], (rec["idx"], rec["t_end"]))

    for z in zooms:
        ctx = zoom_ctxs[z]
        eps = ctx["dangling_eps"]
        ep_grid = ctx["dangling_grid"]
        seg_grid = ctx["seg_grid"]
        seen_pairs = set()

        for i, (r_a, _ef_a, lon_a, lat_a, ta_x, ta_y) in enumerate(eps):
            sx = _scale_x(lat_a)
            best = None
            for d, lon_b, lat_b, j in ep_grid.query_radius(lon_a, lat_a, 75.0):
                if j <= i or d < 8.0:
                    continue
                r_b, _ef_b, _lb, _tb, tb_x, tb_y = eps[j]
                if r_b == r_a:
                    continue
                # Opposing corridor continuation means outward tangents point opposite ways
                if (ta_x * tb_x + ta_y * tb_y) > -0.85:
                    continue
                dx = (lon_b - lon_a) * sx
                dy = (lat_b - lat_a) * 110540.0
                along = dx * ta_x + dy * ta_y
                perp = abs(dx * (-ta_y) + dy * ta_x)
                if not (-25.0 <= along <= 65.0):
                    continue
                if not (8.0 <= perp <= 40.0):
                    continue
                if best is None or d < best[0]:
                    best = (d, j, r_b, lon_b, lat_b, along, perp)

            if best is None:
                continue
            d, j, r_b, lon_b, lat_b, along, perp = best
            pair_key = (min(r_a, r_b), max(r_a, r_b))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)

            mid_lon, mid_lat = 0.5 * (lon_a + lon_b), 0.5 * (lat_a + lat_b)
            # Check if a visible connector or line already spans across between A and B at zoom z
            has_visible_connector = False
            for _dist, _cl, _ct, _otx, _oty, o_idx in seg_grid.query_near_point(mid_lon, mid_lat, 5.0):
                if o_idx not in (r_a, r_b):
                    has_visible_connector = True
                    break
            if has_visible_connector:
                continue

            # Compare against z15: did generalization defer a same-side continuation at A or B?
            deferred_same_side = []
            if z < 15:
                for src_r, ep_lon, ep_lat, etx, ety in (
                    (r_a, lon_a, lat_a, ta_x, ta_y),
                    (r_b, lon_b, lat_b, eps[j][4], eps[j][5]),
                ):
                    for _ed, _px, _py, (cand_idx, (ctx_x, ctx_y)) in z15_ep_grid.query_radius(ep_lon, ep_lat, 8.0):
                        if cand_idx in (r_a, r_b):
                            continue
                        if records[cand_idx]["minzoom"] > z and (etx * ctx_x + ety * ctx_y) <= -0.80:
                            deferred_same_side.append(cand_idx)
            same_z15_comp = (
                z < 15
                and z15_rec_to_comp.get(r_a) is not None
                and z15_rec_to_comp.get(r_a) == z15_rec_to_comp.get(r_b)
            )
            is_gen = bool(deferred_same_side) or same_z15_comp

            rec_a, rec_b = records[r_a], records[r_b]
            featured = rec_a["featured_route"] or rec_b["featured_route"]
            tier = min(rec_a["bike_tier"], rec_b["bike_tier"])
            name = best_corridor_name(rec_a) if rec_a["label_name"] or rec_a["featured_route"] else best_corridor_name(rec_b)
            rc = ROOT_CAUSE_GEN if is_gen else ROOT_CAUSE_RAW
            sev = "high" if is_gen or featured else "medium"
            geoms = [
                _line_geom(rec_a["coords"], role="offending", label=f"Side A ({rec_a['style_key']})"),
                _line_geom(rec_b["coords"], role="offending", label=f"Side B ({rec_b['style_key']})"),
                _line_geom([[lon_a, lat_a], [lon_b, lat_b]], role="gap", label=f"Lateral flip ({perp:.0f} m)"),
            ]
            for h_idx in deferred_same_side[:2]:
                geoms.append(_line_geom(records[h_idx]["coords"], role="hidden_z15", label=f"Deferred same-side z{records[h_idx]['minzoom']}"))

            findings.append(
                make_finding(
                    detector="cross_street_side_flips",
                    subtype="gen_side_flip" if is_gen else "raw_side_flip",
                    phase="display",
                    root_cause=rc,
                    severity=sev,
                    zoom=z,
                    lat=mid_lat,
                    lon=mid_lon,
                    corridor_name=name,
                    featured_route=featured,
                    route_category=rec_a["route_category"],
                    path_subtype=rec_a["path_subtype"],
                    bike_tier=tier,
                    message=(
                        f"Cross-street side flip at z{z}: {perp:.0f} m lateral shift "
                        f"({along:+.0f} m along corridor) "
                        + (
                            f"(same-side continuation deferred to z>{z}!)."
                            if deferred_same_side
                            else ("(connected at z15)." if is_gen else "(exists at z15).")
                        )
                    ),
                    metrics={
                        "lateral_shift_m": round(perp, 1),
                        "along_m": round(along, 1),
                        "deferred_same_side_count": len(deferred_same_side),
                    },
                    geometries=geoms,
                )
            )
    return findings


def detect_parallel_overview_lines(
    records: list[dict],
    zooms: list[int],
    zoom_ctxs: dict[int, dict],
) -> list[dict]:
    """Detector 5: Surviving non-connector lines running abreast within 5-40 m at z12-z13."""
    findings = []
    for z in zooms:
        if z not in (12, 13):
            continue
        ctx = zoom_ctxs[z]
        active = ctx["active"]
        seg_grid = ctx["seg_grid"]

        # Accumulate parallel overlap length & lateral spacing per ordered pair (i < j)
        pair_overlap: dict[tuple[int, int], list[float]] = {}  # (i, j) -> [overlap_m, sum_perp_weighted, sample_lon, sample_lat]
        for r_idx in active:
            rec = records[r_idx]
            if rec["length_m"] < 40.0:
                continue
            samples = sample_polyline(rec["coords"], step_m=15.0)
            for mlon, mlat, tx, ty, slen in samples:
                hits = seg_grid.query_parallel_abreast(
                    mlon, mlat, tx, ty,
                    min_perp_m=5.0,
                    max_perp_m=40.0,
                    min_alignment=0.85,
                    max_along_m=4.0,
                )
                seen_others = {}
                for perp, o_idx in hits:
                    if o_idx == r_idx:
                        continue
                    prev_p = seen_others.get(o_idx)
                    if prev_p is None or perp < prev_p:
                        seen_others[o_idx] = perp
                for o_idx, perp in seen_others.items():
                    if r_idx < o_idx:
                        key = (r_idx, o_idx)
                    else:
                        continue
                    # Distinct featured routes sharing a corridor are intentional (e.g., B180 + Boulder Creek)
                    fa, fb = rec["featured_route"], records[o_idx]["featured_route"]
                    if fa and fb and fa != fb:
                        continue
                    acc = pair_overlap.get(key)
                    if acc is None:
                        pair_overlap[key] = [slen, perp * slen, mlon, mlat]
                    else:
                        acc[0] += slen
                        acc[1] += perp * slen

        # Filter to meaningful parallel overlaps >= 45 m and detect triple+ parallel bundles
        qualifying = {k: v for k, v in pair_overlap.items() if v[0] >= 45.0}
        adj: dict[int, set[int]] = defaultdict(set)
        for a, b in qualifying:
            adj[a].add(b)
            adj[b].add(a)

        visited = set()
        for a, b in sorted(qualifying.keys()):
            if a in visited and b in visited:
                continue
            # Collect connected bundle of mutually parallel features
            bundle = set()
            stack = [a]
            while stack:
                cur = stack.pop()
                if cur in bundle:
                    continue
                bundle.add(cur)
                for nb in adj[cur]:
                    if nb not in bundle:
                        stack.append(nb)
            visited.update(bundle)
            bundle_list = sorted(bundle)
            # Find best pair metrics inside bundle
            best_overlap = 0.0
            best_perp = 0.0
            best_lon, best_lat = records[bundle_list[0]]["mid_lon"], records[bundle_list[0]]["mid_lat"]
            for u in bundle_list:
                for v in bundle_list:
                    if u < v and (u, v) in qualifying:
                        ov, sp, slon, slat = qualifying[(u, v)]
                        if ov > best_overlap:
                            best_overlap = ov
                            best_perp = sp / max(ov, 1e-6)
                            best_lon, best_lat = slon, slat

            mult = len(bundle_list)
            rep = min(bundle_list, key=lambda idx: (records[idx]["bike_tier"], -records[idx]["length_m"]))
            rec_rep = records[rep]
            featured = next((records[i]["featured_route"] for i in bundle_list if records[i]["featured_route"]), "")
            tier = min(records[i]["bike_tier"] for i in bundle_list)
            styles = sorted({records[i]["style_key"] for i in bundle_list})
            sev = "high" if (mult >= 3 or best_overlap >= 180.0 or featured) else "medium"
            geoms = [
                _line_geom(records[i]["coords"], role="offending", label=f"{records[i]['style_key']} (z{records[i]['minzoom']})")
                for i in bundle_list[:4]
            ]
            findings.append(
                make_finding(
                    detector="parallel_overview_lines",
                    subtype="triple_plus_parallel" if mult >= 3 else "double_parallel",
                    phase="display",
                    root_cause=ROOT_CAUSE_GEN,
                    severity=sev,
                    zoom=z,
                    lat=best_lat,
                    lon=best_lon,
                    corridor_name=best_corridor_name(rec_rep),
                    featured_route=featured,
                    route_category=rec_rep["route_category"],
                    path_subtype=rec_rep["path_subtype"],
                    bike_tier=tier,
                    message=(
                        f"{mult}x parallel lines abreast at z{z} (~{best_perp:.0f} m apart for {best_overlap:.0f} m; "
                        f"{', '.join(styles)})."
                    ),
                    metrics={
                        "parallel_count": mult,
                        "overlap_m": round(best_overlap, 1),
                        "avg_lateral_m": round(best_perp, 1),
                    },
                    geometries=geoms,
                )
            )
    return findings


def _find_flicker_chains_at_zoom(records: list[dict], active_indices: list[int]) -> list[tuple[list[int], list[str], float]]:
    """Walk collinear-aligned chains and detect rapid category/subtype alternations."""
    ep_grid = SpatialPointGrid(cell_deg=0.00025)
    for r_idx in active_indices:
        rec = records[r_idx]
        if rec["is_connector"] or rec["length_m"] < 2.0:
            continue
        ep_grid.add(rec["start"][0], rec["start"][1], (r_idx, 0, rec["t_start"]))
        ep_grid.add(rec["end"][0], rec["end"][1], (r_idx, 1, rec["t_end"]))

    # Build aligned continuation adjacency: for each (r_idx, end_flag) pick best collinear neighbor
    links: dict[tuple[int, int], tuple[int, int]] = {}
    for r_idx in active_indices:
        rec = records[r_idx]
        if rec["is_connector"] or rec["length_m"] < 2.0:
            continue
        for ef, (lon, lat), (tx, ty) in ((0, rec["start"], rec["t_start"]), (1, rec["end"], rec["t_end"])):
            if tx == 0.0 and ty == 0.0:
                continue
            best = None
            for d, _px, _py, (o_idx, o_ef, (otx, oty)) in ep_grid.query_radius(lon, lat, 6.0):
                if o_idx == r_idx:
                    continue
                dot = tx * otx + ty * oty
                if dot <= -0.70:  # smoothly continuing within ~45°
                    score = (dot, d)
                    if best is None or score < best[0]:
                        best = (score, o_idx, o_ef)
            if best is not None:
                links[(r_idx, ef)] = (best[1], best[2])

    # Keep only mutual links so forks don't cross-wire
    mutual: dict[tuple[int, int], tuple[int, int]] = {}
    for k, v in links.items():
        if links.get(v) == k:
            mutual[k] = v

    visited = set()
    flickers = []
    for r_idx in active_indices:
        if r_idx in visited or records[r_idx]["is_connector"]:
            continue
        # Walk to one end of the chain
        cur = r_idx
        enter_ef = 0
        steps = 0
        seen_walk = {cur}
        while (cur, enter_ef) in mutual and steps < 500:
            nxt, nxt_ef = mutual[(cur, enter_ef)]
            if nxt in seen_walk:
                break
            seen_walk.add(nxt)
            cur = nxt
            enter_ef = 1 - nxt_ef
            steps += 1
        # Now walk forward from `cur` exiting via `1 - enter_ef`
        chain = [cur]
        visited.add(cur)
        exit_ef = 1 - enter_ef
        steps = 0
        while (cur, exit_ef) in mutual and steps < 500:
            nxt, nxt_ef = mutual[(cur, exit_ef)]
            if nxt in visited:
                break
            visited.add(nxt)
            chain.append(nxt)
            cur = nxt
            exit_ef = 1 - nxt_ef
            steps += 1

        if len(chain) < 3:
            continue
        # Collapse consecutive segments with identical style_key into runs
        runs = []  # [(style_key, length_m, [r_idx, ...])]
        for seg_idx in chain:
            sk = records[seg_idx]["style_key"]
            ln = records[seg_idx]["length_m"]
            if runs and runs[-1][0] == sk:
                runs[-1][1] += ln
                runs[-1][2].append(seg_idx)
            else:
                runs.append([sk, ln, [seg_idx]])

        if len(runs) < 3:
            continue

        # Detect barber-pole windows: A -> B -> A with short middle B (<250m)
        # OR >= 3 transitions in a window < 550 m
        i = 0
        while i <= len(runs) - 3:
            r0, r1, r2 = runs[i], runs[i + 1], runs[i + 2]
            is_aba = r0[0] == r2[0] and r1[1] < 250.0
            is_rapid_4 = (
                i <= len(runs) - 4
                and (r1[1] + r2[1]) < 350.0
                and len({r0[0], r1[0], r2[0], runs[i + 3][0]}) >= 2
            )
            if is_aba or is_rapid_4:
                end_i = min(len(runs), i + (4 if is_rapid_4 else 3))
                # Extend while consecutive runs stay short (< 220 m)
                while end_i < len(runs) and runs[end_i - 1][1] < 220.0 and end_i - i < 8:
                    end_i += 1
                sub_runs = runs[i:end_i]
                seg_idxs = [s for r in sub_runs for s in r[2]]
                styles_seq = [r[0] for r in sub_runs]
                span_m = sum(r[1] for r in sub_runs[1:-1]) if len(sub_runs) > 2 else sum(r[1] for r in sub_runs)
                flickers.append((seg_idxs, styles_seq, span_m))
                i = end_i
            else:
                i += 1
    return flickers


def detect_category_color_flicker(
    records: list[dict],
    zooms: list[int],
    zoom_ctxs: dict[int, dict],
) -> list[dict]:
    """Detector 6: Continuous chains rapidly alternating route_category/path_subtype (barber-pole)."""
    findings = []
    # Compute z15 flickers first for root-cause comparison
    z15_active = [r["idx"] for r in records if not r["is_connector"]]
    z15_flickers = _find_flicker_chains_at_zoom(records, z15_active)
    z15_flicker_grid = SpatialPointGrid(cell_deg=0.001)
    for seg_idxs, _seq, _span in z15_flickers:
        mid_rec = records[seg_idxs[len(seg_idxs) // 2]]
        z15_flicker_grid.add(mid_rec["mid_lon"], mid_rec["mid_lat"], True)

    for z in zooms:
        if z == 15:
            flickers = z15_flickers
        else:
            flickers = _find_flicker_chains_at_zoom(records, zoom_ctxs[z]["active"])
        for seg_idxs, styles_seq, inner_span_m in flickers:
            mid_rec = records[seg_idxs[len(seg_idxs) // 2]]
            existed_at_z15 = z == 15 or bool(z15_flicker_grid.query_radius(mid_rec["mid_lon"], mid_rec["mid_lat"], 80.0))
            rc = ROOT_CAUSE_RAW if existed_at_z15 else ROOT_CAUSE_GEN
            featured = next((records[i]["featured_route"] for i in seg_idxs if records[i]["featured_route"]), "")
            tier = min(records[i]["bike_tier"] for i in seg_idxs)
            transitions = len(styles_seq) - 1
            sev = "high" if (transitions >= 4 or (featured and transitions >= 2) or rc == ROOT_CAUSE_GEN) else "medium"
            geoms = [
                _line_geom(records[i]["coords"], role="offending", label=records[i]["style_key"])
                for i in seg_idxs[:8]
            ]
            findings.append(
                make_finding(
                    detector="category_color_flicker",
                    subtype="barber_pole_corridor",
                    phase="display",
                    root_cause=rc,
                    severity=sev,
                    zoom=z,
                    lat=mid_rec["mid_lat"],
                    lon=mid_rec["mid_lon"],
                    corridor_name=best_corridor_name(mid_rec),
                    featured_route=featured,
                    route_category=mid_rec["route_category"],
                    path_subtype=mid_rec["path_subtype"],
                    bike_tier=tier,
                    message=(
                        f"Barber-pole style flicker at z{z}: {' -> '.join(styles_seq[:6])} "
                        f"({transitions} transitions across {inner_span_m:.0f} m)."
                    ),
                    metrics={
                        "transitions": transitions,
                        "inner_span_m": round(inner_span_m, 1),
                        "styles": styles_seq[:8],
                    },
                    geometries=geoms,
                )
            )
    return findings


def detect_dangling_spurs_and_undershoots(
    records: list[dict],
    zooms: list[int],
    zoom_ctxs: dict[int, dict],
    z15_seg_grid: SpatialSegmentGrid,
) -> list[dict]:
    """Detector 7: Dead-end whiskers (<35 m) sticking off corridors & T-junction undershoots (5-15 m)."""
    findings = []
    for z in zooms:
        ctx = zoom_ctxs[z]
        active = ctx["active"]
        seg_grid = ctx["seg_grid"]

        # 7a. Dangling spurs (< 35 m): one end touches a longer corridor (<= 6 m), other end dangles (> 12 m)
        for r_idx in active:
            rec = records[r_idx]
            if rec["is_connector"] or rec["featured_route"] or rec["length_m"] >= 35.0 or rec["length_m"] < 2.0:
                continue
            touches = []
            for lon, lat in (rec["start"], rec["end"]):
                near_other = [
                    o_idx
                    for _d, _cl, _ct, _tx, _ty, o_idx in seg_grid.query_near_point(lon, lat, 6.0)
                    if o_idx != r_idx
                ]
                touches.append(near_other)
            if bool(touches[0]) == bool(touches[1]):
                continue  # either both connected or floating island (handled by Detector 2)
            free_lon, free_lat = rec["end"] if touches[0] else rec["start"]
            conn_others = touches[0] if touches[0] else touches[1]
            # Confirm free end truly dangles (> 12 m from any other line)
            near_free = [
                o_idx
                for _d, _cl, _ct, _tx, _ty, o_idx in seg_grid.query_near_point(free_lon, free_lat, 12.0)
                if o_idx != r_idx
            ]
            if near_free:
                continue
            # Confirm anchored to a longer corridor (> 50 m)
            parent_idx = max(conn_others, key=lambda idx: records[idx]["length_m"])
            if records[parent_idx]["length_m"] <= 50.0:
                continue

            # Root cause: did z15 have a continuation at free end, or did z<=13 stub filter miss it?
            has_z15_cont = False
            if z < 15:
                for _d, _cl, _ct, _tx, _ty, o_idx in z15_seg_grid.query_near_point(free_lon, free_lat, 6.0):
                    if o_idx != r_idx and records[o_idx]["minzoom"] > z:
                        has_z15_cont = True
                        break
            rc = ROOT_CAUSE_GEN if has_z15_cont else ROOT_CAUSE_RAW
            sev = "medium" if (rc == ROOT_CAUSE_GEN or z <= 13) else "low"
            findings.append(
                make_finding(
                    detector="dangling_spurs_and_undershoots",
                    subtype="dangling_spur",
                    phase="display",
                    root_cause=rc,
                    severity=sev,
                    zoom=z,
                    lat=rec["mid_lat"],
                    lon=rec["mid_lon"],
                    corridor_name=best_corridor_name(records[parent_idx]),
                    featured_route=records[parent_idx]["featured_route"],
                    route_category=rec["route_category"],
                    path_subtype=rec["path_subtype"],
                    bike_tier=rec["bike_tier"],
                    message=(
                        f"Dangling {rec['length_m']:.0f} m whisker ({rec['style_key']}) sticking off "
                        f"{best_corridor_name(records[parent_idx])} at z{z}"
                        + (" (truncated by z>{z} deferral)." if has_z15_cont else ".")
                    ),
                    metrics={"spur_length_m": round(rec["length_m"], 1)},
                    geometries=[
                        _line_geom(rec["coords"], role="offending", label=f"Spur ({rec['length_m']:.0f} m)"),
                        _line_geom(records[parent_idx]["coords"], role="context", label="Parent corridor"),
                    ],
                )
            )

        # 7b. T-junction undershoots: true degree-1 endpoint stopping 5-15 m short of an intersecting corridor
        for r_idx, _ef, lon, lat, tx, ty in ctx["dangling_eps"]:
            rec = records[r_idx]
            sx = _scale_x(lat)
            best_hit = None
            for d, clon, clat, otx, oty, o_idx in seg_grid.query_near_point(lon, lat, 15.0):
                if o_idx == r_idx or d < 5.0:
                    continue
                # Non-parallel intersecting corridor (avoid flagging parallel lines)
                if abs(tx * otx + ty * oty) >= 0.85:
                    continue
                dx = (clon - lon) * sx
                dy = (clat - lat) * 110540.0
                dist = math.hypot(dx, dy)
                if dist < 5.0:
                    continue
                # Endpoint outward tangent must point toward the target corridor
                if (tx * dx + ty * dy) / dist < 0.65:
                    continue
                if best_hit is None or dist < best_hit[0]:
                    best_hit = (dist, clon, clat, o_idx)

            if best_hit is None:
                continue
            dist, clon, clat, o_idx = best_hit
            mid_lon, mid_lat = 0.5 * (lon + clon), 0.5 * (lat + clat)
            bridged_z15 = False
            if z < 15:
                for _hd, _hcl, _hct, _htx, _hty, h_idx in z15_seg_grid.query_near_point(mid_lon, mid_lat, 5.0):
                    if h_idx not in (r_idx, o_idx) and records[h_idx]["minzoom"] > z:
                        bridged_z15 = True
                        break
            rc = ROOT_CAUSE_GEN if bridged_z15 else ROOT_CAUSE_RAW
            target_rec = records[o_idx]
            featured = rec["featured_route"] or target_rec["featured_route"]
            sev = "high" if (bridged_z15 or featured) else "medium"
            findings.append(
                make_finding(
                    detector="dangling_spurs_and_undershoots",
                    subtype="t_junction_undershoot",
                    phase="display",
                    root_cause=rc,
                    severity=sev,
                    zoom=z,
                    lat=mid_lat,
                    lon=mid_lon,
                    corridor_name=best_corridor_name(rec),
                    featured_route=featured,
                    route_category=rec["route_category"],
                    path_subtype=rec["path_subtype"],
                    bike_tier=min(rec["bike_tier"], target_rec["bike_tier"]),
                    message=(
                        f"T-junction undershoot at z{z}: {best_corridor_name(rec)} stops {dist:.1f} m short of "
                        f"{best_corridor_name(target_rec)}"
                        + (f" (bridged by deferred z>{z} segment)." if bridged_z15 else ".")
                    ),
                    metrics={"undershoot_m": round(dist, 1)},
                    geometries=[
                        _line_geom(rec["coords"], role="offending", label="Undershooting line"),
                        _line_geom(target_rec["coords"], role="context", label="Intersecting corridor"),
                        _line_geom([[lon, lat], [clon, clat]], role="gap", label=f"Undershoot ({dist:.1f} m)"),
                    ],
                )
            )
    return findings


def detect_jurisdiction_seam_anomalies(
    records: list[dict],
    zooms: list[int],
    zoom_ctxs: dict[int, dict],
) -> list[dict]:
    """Detector 8: Gaps, overlaps, or abrupt tier/category drops along SOURCE_REGION boundaries."""
    findings = []
    # Check if any features carry source_region
    has_sr = any(r["source_region"] and r["source_region"] != "official_loop" for r in records)
    if not has_sr:
        return findings

    # Run at z15 (baseline raw GIS seams) plus z13 (overview seams) if requested
    check_zooms = [z for z in (15, 13) if z in zooms] or [max(zooms)]
    seen_seam_spots: set[tuple[str, int, int]] = set()  # deduplicate across z15 & z13

    for z in check_zooms:
        ctx = zoom_ctxs[z]
        active = [
            i for i in ctx["active"]
            if records[i]["source_region"] and records[i]["source_region"] != "official_loop"
        ]
        if not active:
            continue

        # 8a & 8c: Endpoint-based seam gaps & abrupt tier/category drops across different source_regions
        ep_grid = SpatialPointGrid(cell_deg=0.0006)
        for r_idx in active:
            rec = records[r_idx]
            ep_grid.add(rec["start"][0], rec["start"][1], (r_idx, 0, rec["t_start"]))
            ep_grid.add(rec["end"][0], rec["end"][1], (r_idx, 1, rec["t_end"]))

        dangling_set = {(r_idx, ef) for (r_idx, ef, *_rest) in ctx["dangling_eps"]}
        seen_pairs = set()

        for r_a in active:
            rec_a = records[r_a]
            sr_a = rec_a["source_region"]
            for ef_a, (lon_a, lat_a), (ta_x, ta_y) in (
                (0, rec_a["start"], rec_a["t_start"]),
                (1, rec_a["end"], rec_a["t_end"]),
            ):
                if ta_x == 0.0 and ta_y == 0.0:
                    continue
                sx = _scale_x(lat_a)
                for d, lon_b, lat_b, (r_b, ef_b, (tb_x, tb_y)) in ep_grid.query_radius(lon_a, lat_a, 50.0):
                    if r_b <= r_a:
                        continue
                    rec_b = records[r_b]
                    sr_b = rec_b["source_region"]
                    if sr_b == sr_a:
                        continue
                    pair_key = (r_a, r_b)
                    if pair_key in seen_pairs:
                        continue
                    mid_lon, mid_lat = 0.5 * (lon_a + lon_b), 0.5 * (lat_a + lat_b)

                    # 8c. Touching (<= 10 m) collinear seam with abrupt tier or category drop
                    if d <= 10.0 and (ta_x * tb_x + ta_y * tb_y) <= -0.75:
                        tier_diff = abs(rec_a["bike_tier"] - rec_b["bike_tier"])
                        cat_drop = (
                            (rec_a["style_key"] == "paths:paved" and rec_b["style_key"] in ("designated", "paths:soft"))
                            or (rec_b["style_key"] == "paths:paved" and rec_a["style_key"] in ("designated", "paths:soft"))
                        )
                        if tier_diff >= 2 or cat_drop:
                            spot_key = ("drop", int(round(mid_lat * 2000)), int(round(mid_lon * 2000)))
                            if spot_key in seen_seam_spots:
                                continue
                            seen_seam_spots.add(spot_key)
                            seen_pairs.add(pair_key)
                            rc = ROOT_CAUSE_RAW if z == 15 else ROOT_CAUSE_GEN
                            featured = rec_a["featured_route"] or rec_b["featured_route"]
                            findings.append(
                                make_finding(
                                    detector="jurisdiction_seam_anomalies",
                                    subtype="seam_tier_or_category_drop",
                                    phase="display",
                                    root_cause=rc,
                                    severity="high" if featured or tier_diff >= 3 else "medium",
                                    zoom=z,
                                    lat=mid_lat,
                                    lon=mid_lon,
                                    corridor_name=best_corridor_name(rec_a),
                                    featured_route=featured,
                                    route_category=rec_a["route_category"],
                                    path_subtype=rec_a["path_subtype"],
                                    bike_tier=min(rec_a["bike_tier"], rec_b["bike_tier"]),
                                    message=(
                                        f"Jurisdiction seam tier/category drop ({sr_a} -> {sr_b}): "
                                        f"T{rec_a['bike_tier']} {rec_a['style_key']} -> T{rec_b['bike_tier']} {rec_b['style_key']}."
                                    ),
                                    metrics={
                                        "source_a": sr_a,
                                        "source_b": sr_b,
                                        "tier_diff": tier_diff,
                                    },
                                    geometries=[
                                        _line_geom(rec_a["coords"], role="offending", label=f"{sr_a}: T{rec_a['bike_tier']} {rec_a['style_key']}"),
                                        _line_geom(rec_b["coords"], role="offending", label=f"{sr_b}: T{rec_b['bike_tier']} {rec_b['style_key']}"),
                                    ],
                                )
                            )
                            continue

                    # 8a. Seam gap (5-50 m) between opposing degree-1 endpoints of different jurisdictions
                    if 5.0 < d <= 50.0 and (r_a, ef_a) in dangling_set and (r_b, ef_b) in dangling_set:
                        dx = (lon_b - lon_a) * sx
                        dy = (lat_b - lat_a) * 110540.0
                        ux, uy = dx / d, dy / d
                        if (ta_x * ux + ta_y * uy) >= 0.75 and (tb_x * (-ux) + tb_y * (-uy)) >= 0.75:
                            spot_key = ("gap", int(round(mid_lat * 2000)), int(round(mid_lon * 2000)))
                            if spot_key in seen_seam_spots:
                                continue
                            seen_seam_spots.add(spot_key)
                            seen_pairs.add(pair_key)
                            rc = ROOT_CAUSE_RAW if z == 15 else ROOT_CAUSE_GEN
                            featured = rec_a["featured_route"] or rec_b["featured_route"]
                            findings.append(
                                make_finding(
                                    detector="jurisdiction_seam_anomalies",
                                    subtype="seam_gap",
                                    phase="display",
                                    root_cause=rc,
                                    severity="high" if featured or d >= 15.0 else "medium",
                                    zoom=z,
                                    lat=mid_lat,
                                    lon=mid_lon,
                                    corridor_name=best_corridor_name(rec_a),
                                    featured_route=featured,
                                    route_category=rec_a["route_category"],
                                    path_subtype=rec_a["path_subtype"],
                                    bike_tier=min(rec_a["bike_tier"], rec_b["bike_tier"]),
                                    message=f"Jurisdiction seam gap ({d:.0f} m) between {sr_a} and {sr_b}.",
                                    metrics={"source_a": sr_a, "source_b": sr_b, "gap_m": round(d, 1)},
                                    geometries=[
                                        _line_geom(rec_a["coords"], role="offending", label=sr_a),
                                        _line_geom(rec_b["coords"], role="offending", label=sr_b),
                                        _line_geom([[lon_a, lat_a], [lon_b, lat_b]], role="gap", label=f"Seam gap ({d:.0f} m)"),
                                    ],
                                )
                            )

        # 8b. Seam overlaps: parallel segments from DIFFERENT source_regions within 0-15 m for >= 40 m
        #     within the same facility domain (on-street vs on-street or off-street vs off-street;
        #     an on-street bike lane 8-12 m beside a detached off-street path is distinct infrastructure).
        onstreet_cats = {"lanes", "protected", "designated"}
        seg_grid = ctx["seg_grid"]
        overlap_acc: dict[tuple[int, int], list[float]] = {}
        for r_a in active:
            rec_a = records[r_a]
            if rec_a["length_m"] < 35.0:
                continue
            sr_a = rec_a["source_region"]
            a_onstreet = rec_a["route_category"] in onstreet_cats
            for mlon, mlat, tx, ty, slen in sample_polyline(rec_a["coords"], step_m=15.0):
                hits = seg_grid.query_parallel_abreast(
                    mlon, mlat, tx, ty, min_perp_m=0.0, max_perp_m=15.0, min_alignment=0.85, max_along_m=4.0
                )
                seen_b = {}
                for perp, r_b in hits:
                    if r_b <= r_a:
                        continue
                    sr_b = records[r_b]["source_region"]
                    if not sr_b or sr_b == sr_a or sr_b == "official_loop":
                        continue
                    if (records[r_b]["route_category"] in onstreet_cats) != a_onstreet:
                        continue
                    if r_b not in seen_b or perp < seen_b[r_b]:
                        seen_b[r_b] = perp
                for r_b, perp in seen_b.items():
                    key = (r_a, r_b)
                    cur = overlap_acc.get(key)
                    if cur is None:
                        overlap_acc[key] = [slen, perp * slen, mlon, mlat]
                    else:
                        cur[0] += slen
                        cur[1] += perp * slen

        for (r_a, r_b), (ov_m, sp_sum, slon, slat) in overlap_acc.items():
            if ov_m < 40.0:
                continue
            spot_key = ("overlap", int(round(slat * 2000)), int(round(slon * 2000)))
            if spot_key in seen_seam_spots:
                continue
            seen_seam_spots.add(spot_key)
            rec_a, rec_b = records[r_a], records[r_b]
            avg_perp = sp_sum / max(ov_m, 1e-6)
            rc = ROOT_CAUSE_RAW if z == 15 else ROOT_CAUSE_GEN
            featured = rec_a["featured_route"] or rec_b["featured_route"]
            findings.append(
                make_finding(
                    detector="jurisdiction_seam_anomalies",
                    subtype="seam_overlap",
                    phase="display",
                    root_cause=rc,
                    severity="medium" if ov_m >= 80.0 else "low",
                    zoom=z,
                    lat=slat,
                    lon=slon,
                    corridor_name=best_corridor_name(rec_a),
                    featured_route=featured,
                    route_category=rec_a["route_category"],
                    path_subtype=rec_a["path_subtype"],
                    bike_tier=min(rec_a["bike_tier"], rec_b["bike_tier"]),
                    message=(
                        f"Jurisdiction seam overlap ({ov_m:.0f} m, ~{avg_perp:.1f} m apart) between "
                        f"{rec_a['source_region']} ({rec_a['style_key']}) and {rec_b['source_region']} ({rec_b['style_key']})."
                    ),
                    metrics={
                        "source_a": rec_a["source_region"],
                        "source_b": rec_b["source_region"],
                        "overlap_m": round(ov_m, 1),
                        "avg_lateral_m": round(avg_perp, 1),
                    },
                    geometries=[
                        _line_geom(rec_a["coords"], role="offending", label=rec_a["source_region"]),
                        _line_geom(rec_b["coords"], role="offending", label=rec_b["source_region"]),
                    ],
                )
            )
    return findings


def _is_junk_label(text: str) -> str | None:
    """Return reason string if text looks like a junk/garbled label, else None."""
    s = str(text or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in JUNK_LABEL_EXACT:
        return f"placeholder '{s}'"
    if _JUNK_LABEL_RE.search(s):
        return f"junk pattern '{s}'"
    if len(s) > 64:
        return f"overlong label ({len(s)} chars)"
    if re.search(r"\s{2,}", s):
        return f"uncleaned whitespace '{s}'"
    return None


def detect_featured_continuity_and_labels(
    records: list[dict],
    zooms: list[int],
) -> list[dict]:
    """Detector 9: Gaps in named featured_route chains and junk/placeholder/missing labels."""
    findings = []

    # Group features by featured_route slug
    by_slug: dict[str, list[int]] = defaultdict(list)
    for rec in records:
        if rec["featured_route"]:
            by_slug[rec["featured_route"]].append(rec["idx"])

    # Compute z15 component map per slug for root-cause classification
    slug_z15_comps: dict[str, dict[int, int]] = {}
    for slug, idxs in by_slug.items():
        r2c_15, _ = build_connected_components(records, idxs, endpoint_snap_m=15.0, tjunction_snap_m=10.0)
        slug_z15_comps[slug] = r2c_15

    # 9a. Featured-route continuity across requested zooms
    reported_raw_gaps: set[tuple[str, int, int]] = set()
    for z in sorted(zooms, reverse=True):  # check z15 first so raw gaps aren't duplicated noisily
        for slug, all_idxs in sorted(by_slug.items()):
            vis_idxs = [i for i in all_idxs if records[i]["minzoom"] <= z]
            if len(vis_idxs) < 2:
                continue
            _r2c, comp_members = build_connected_components(records, vis_idxs, endpoint_snap_m=15.0, tjunction_snap_m=10.0)
            if len(comp_members) < 2:
                continue

            # Compute MST closest-endpoint gaps between disconnected components of this featured route
            cids = sorted(comp_members.keys())
            comp_eps = {}
            for cid in cids:
                pts = []
                for r_idx in comp_members[cid]:
                    pts.append((records[r_idx]["start"][0], records[r_idx]["start"][1], r_idx))
                    pts.append((records[r_idx]["end"][0], records[r_idx]["end"][1], r_idx))
                comp_eps[cid] = pts

            # Pairwise closest distance between components
            edges = []
            for a_i in range(len(cids)):
                cid_a = cids[a_i]
                for b_i in range(a_i + 1, len(cids)):
                    cid_b = cids[b_i]
                    best_d = float("inf")
                    best_pair = None
                    for lon_a, lat_a, r_a in comp_eps[cid_a]:
                        for lon_b, lat_b, r_b in comp_eps[cid_b]:
                            d = point_distance_m(lon_a, lat_a, lon_b, lat_b)
                            if d < best_d:
                                best_d = d
                                best_pair = (lon_a, lat_a, r_a, lon_b, lat_b, r_b)
                    if best_pair is not None:
                        edges.append((best_d, a_i, b_i, best_pair))

            edges.sort(key=lambda e: e[0])
            uf = UnionFind(len(cids))
            r2c_15 = slug_z15_comps[slug]
            for gap_m, a_i, b_i, (lon_a, lat_a, r_a, lon_b, lat_b, r_b) in edges:
                if uf.find(a_i) == uf.find(b_i):
                    continue
                uf.union(a_i, b_i)
                mid_lon, mid_lat = 0.5 * (lon_a + lon_b), 0.5 * (lat_a + lat_b)
                connected_at_15 = z < 15 and r2c_15.get(r_a) == r2c_15.get(r_b)
                rc = ROOT_CAUSE_GEN if connected_at_15 else ROOT_CAUSE_RAW
                spot = (slug, int(round(mid_lat * 1000)), int(round(mid_lon * 1000)))
                if rc == ROOT_CAUSE_RAW:
                    if spot in reported_raw_gaps:
                        continue
                    reported_raw_gaps.add(spot)
                sev = "critical" if rc == ROOT_CAUSE_GEN else ("high" if gap_m <= 500.0 else "medium")
                findings.append(
                    make_finding(
                        detector="featured_continuity_and_labels",
                        subtype="featured_route_gap",
                        phase="display",
                        root_cause=rc,
                        severity=sev,
                        zoom=z,
                        lat=mid_lat,
                        lon=mid_lon,
                        corridor_name=records[r_a]["label_name"] or slug,
                        featured_route=slug,
                        route_category=records[r_a]["route_category"],
                        path_subtype=records[r_a]["path_subtype"],
                        bike_tier=min(records[r_a]["bike_tier"], records[r_b]["bike_tier"]),
                        message=(
                            f"Featured route '{slug}' has a {gap_m:.0f} m continuity gap at z{z} "
                            f"({len(cids)} components"
                            + ("; connected at z15!)." if connected_at_15 else "; broken even at z15).")
                        ),
                        metrics={
                            "featured_route": slug,
                            "gap_m": round(gap_m, 1),
                            "components_count": len(cids),
                        },
                        geometries=[
                            _line_geom(records[r_a]["coords"], role="offending", label=f"{slug} part A"),
                            _line_geom(records[r_b]["coords"], role="offending", label=f"{slug} part B"),
                            _line_geom([[lon_a, lat_a], [lon_b, lat_b]], role="gap", label=f"Gap ({gap_m:.0f} m)"),
                        ],
                    )
                )

    # 9b. Label hygiene: junk strings in label_name or missing label_name on featured routes
    for rec in records:
        lbl = rec["label_name"]
        reason = _is_junk_label(lbl)
        if reason is None and rec["featured_route"] and not lbl:
            reason = f"empty label_name on featured route '{rec['featured_route']}'"
        if reason is not None:
            findings.append(
                make_finding(
                    detector="featured_continuity_and_labels",
                    subtype="junk_label",
                    phase="display",
                    root_cause=ROOT_CAUSE_RAW,
                    severity="high" if rec["featured_route"] else "medium",
                    zoom=rec["minzoom"],
                    lat=rec["mid_lat"],
                    lon=rec["mid_lon"],
                    corridor_name=rec["featured_route"] or lbl or rec["name"] or "Bad Label",
                    featured_route=rec["featured_route"],
                    route_category=rec["route_category"],
                    path_subtype=rec["path_subtype"],
                    bike_tier=rec["bike_tier"],
                    message=f"Label hygiene defect ({reason}) on {rec['style_key']}.",
                    metrics={"label_name": lbl, "raw_name": rec["name"], "reason": reason},
                    geometries=[_line_geom(rec["coords"], role="offending", label=lbl or "Missing label")],
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Minimal Stdlib MVT v2 Protobuf Decoder + Detector 10 (PMTiles Sanity)
# ---------------------------------------------------------------------------


def _pb_read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("protobuf varint overflow")
    raise ValueError("unexpected EOF reading protobuf varint")


def _pb_skip_field(buf: bytes, pos: int, wire_type: int) -> int:
    n = len(buf)
    if wire_type == 0:
        _, pos = _pb_read_varint(buf, pos)
        return pos
    if wire_type == 1:
        if pos + 8 > n:
            raise ValueError("truncated 64-bit protobuf field")
        return pos + 8
    if wire_type == 2:
        length, pos = _pb_read_varint(buf, pos)
        if pos + length > n:
            raise ValueError("truncated length-delimited protobuf field")
        return pos + length
    if wire_type == 5:
        if pos + 4 > n:
            raise ValueError("truncated 32-bit protobuf field")
        return pos + 4
    raise ValueError(f"unsupported protobuf wire type {wire_type}")


def _decode_mvt_value(buf: bytes) -> object:
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _pb_read_varint(buf, pos)
        field_num, wt = tag >> 3, tag & 0x7
        if field_num == 1 and wt == 2:  # string_value
            ln, pos = _pb_read_varint(buf, pos)
            if pos + ln > n:
                raise ValueError("truncated MVT string value")
            return buf[pos : pos + ln].decode("utf-8", errors="replace")
        if field_num in (4, 5, 6) and wt == 0:  # int/uint/sint
            val, pos = _pb_read_varint(buf, pos)
            if field_num == 6:
                val = (val >> 1) ^ -(val & 1)
            return val
        if field_num == 7 and wt == 0:  # bool_value
            val, pos = _pb_read_varint(buf, pos)
            return bool(val)
        pos = _pb_skip_field(buf, pos, wt)
    return None


def decode_mvt_tile_summary(raw_mvt_bytes: bytes, target_layer: str = "bike_routes") -> dict:
    """Decode MVT v2 protobuf into lightweight layer/feature property counts (zero external deps)."""
    pos = 0
    n = len(raw_mvt_bytes)
    summary = {
        "layers": [],
        "feature_count": 0,
        "categories": Counter(),
        "featured_routes": set(),
        "tiers": Counter(),
    }
    while pos < n:
        tag, pos = _pb_read_varint(raw_mvt_bytes, pos)
        field_num, wt = tag >> 3, tag & 0x7
        if field_num == 3 and wt == 2:  # Tile.layers
            ln, pos = _pb_read_varint(raw_mvt_bytes, pos)
            if pos + ln > n:
                raise ValueError("truncated MVT layer message")
            layer_buf = raw_mvt_bytes[pos : pos + ln]
            pos += ln
            # Parse Layer message
            lpos = 0
            ln_len = len(layer_buf)
            layer_name = ""
            keys = []
            values = []
            raw_features = []
            while lpos < ln_len:
                ltag, lpos = _pb_read_varint(layer_buf, lpos)
                lfnum, lwt = ltag >> 3, ltag & 0x7
                if lfnum == 1 and lwt == 2:  # name
                    slen, lpos = _pb_read_varint(layer_buf, lpos)
                    if lpos + slen > ln_len:
                        raise ValueError("truncated MVT layer name")
                    layer_name = layer_buf[lpos : lpos + slen].decode("utf-8", errors="replace")
                    lpos += slen
                elif lfnum == 2 and lwt == 2:  # features
                    flen, lpos = _pb_read_varint(layer_buf, lpos)
                    if lpos + flen > ln_len:
                        raise ValueError("truncated MVT feature message")
                    raw_features.append(layer_buf[lpos : lpos + flen])
                    lpos += flen
                elif lfnum == 3 and lwt == 2:  # keys
                    klen, lpos = _pb_read_varint(layer_buf, lpos)
                    if lpos + klen > ln_len:
                        raise ValueError("truncated MVT key string")
                    keys.append(layer_buf[lpos : lpos + klen].decode("utf-8", errors="replace"))
                    lpos += klen
                elif lfnum == 4 and lwt == 2:  # values
                    vlen, lpos = _pb_read_varint(layer_buf, lpos)
                    if lpos + vlen > ln_len:
                        raise ValueError("truncated MVT value message")
                    values.append(_decode_mvt_value(layer_buf[lpos : lpos + vlen]))
                    lpos += vlen
                else:
                    lpos = _pb_skip_field(layer_buf, lpos, lwt)

            summary["layers"].append(layer_name)
            if layer_name != target_layer:
                continue
            summary["feature_count"] += len(raw_features)
            for fbuf in raw_features:
                fpos = 0
                fn = len(fbuf)
                tags = []
                while fpos < fn:
                    ftag, fpos = _pb_read_varint(fbuf, fpos)
                    ffnum, fwt = ftag >> 3, ftag & 0x7
                    if ffnum == 2 and fwt == 2:  # packed tags
                        tlen, fpos = _pb_read_varint(fbuf, fpos)
                        if fpos + tlen > fn:
                            raise ValueError("truncated MVT packed feature tags")
                        tend = fpos + tlen
                        while fpos < tend:
                            tv, fpos = _pb_read_varint(fbuf, fpos)
                            tags.append(tv)
                    elif ffnum == 2 and fwt == 0:
                        tv, fpos = _pb_read_varint(fbuf, fpos)
                        tags.append(tv)
                    else:
                        fpos = _pb_skip_field(fbuf, fpos, fwt)
                for ti in range(0, len(tags) - 1, 2):
                    ki, vi = tags[ti], tags[ti + 1]
                    if ki < len(keys) and vi < len(values):
                        k = keys[ki]
                        v = values[vi]
                        if k == "route_category" and v:
                            summary["categories"][str(v)] += 1
                        elif k == "featured_route" and v:
                            summary["featured_routes"].add(str(v))
                        elif k == "bike_tier" and v is not None:
                            summary["tiers"][int(v)] += 1
        else:
            pos = _pb_skip_field(raw_mvt_bytes, pos, wt)
    return summary


def lonlat_to_tile_xy(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 1 << z
    x = int(math.floor((lon + 180.0) / 360.0 * n))
    lat_rad = math.radians(max(-85.0511, min(85.0511, lat)))
    y = int(math.floor((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n))
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def tile_xy_to_center_lonlat(z: int, x: int, y: int) -> tuple[float, float]:
    n = float(1 << z)
    lon = (x + 0.5) / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * (y + 0.5) / n)))
    return lon, math.degrees(lat_rad)


def detect_pmtiles_sanity(
    records: list[dict],
    pmtiles_path: str | None,
    zooms: list[int],
    size_warn_bytes: int = 300_000,
    size_critical_bytes: int = 450_000,
) -> tuple[list[dict], dict]:
    """Detector 10: Spot-check compiled PMTiles archive for tippecanoe drop limits & missing backbone."""
    findings = []
    summary = {
        "path": pmtiles_path,
        "available": False,
        "checked_tiles": 0,
        "non_empty_tiles": 0,
        "max_tile_gzip_bytes": 0,
        "max_tile_zxy": None,
        "approaching_limit": 0,
        "missing_backbone_drops": 0,
    }
    if not pmtiles_path:
        return findings, summary
    if not os.path.exists(pmtiles_path):
        findings.append(
            make_finding(
                detector="pmtiles_sanity",
                subtype="missing_pmtiles_archive",
                phase="display",
                root_cause=ROOT_CAUSE_TILE,
                severity="critical",
                zoom=12,
                lat=39.98,
                lon=-105.16,
                corridor_name=os.path.basename(pmtiles_path),
                message=f"Configured PMTiles archive does not exist: {pmtiles_path}",
                metrics={"path": pmtiles_path},
            )
        )
        return findings, summary

    from pmtiles_reader import COMPRESSION_GZIP, PMTilesReader

    # Index expected z12/z13 backbone featured routes & tier 1-2 features per tile
    expected_featured_by_tile: dict[tuple[int, int, int], set[str]] = defaultdict(set)
    expected_backbone_count: dict[tuple[int, int, int], int] = Counter()
    probe_zooms = sorted({z for z in zooms if 8 <= z <= 15})
    for rec in records:
        if rec["is_connector"]:
            continue
        for z in probe_zooms:
            if rec["minzoom"] > z or z > rec.get("maxzoom", 99):
                continue
            if z in (12, 13) and (rec["featured_route"] or rec["bike_tier"] <= 2):
                tx, ty = lonlat_to_tile_xy(rec["mid_lon"], rec["mid_lat"], z)
                if rec["featured_route"]:
                    expected_featured_by_tile[(z, tx, ty)].add(rec["featured_route"])
                expected_backbone_count[(z, tx, ty)] += 1

    # Determine tiles to inspect: all tiles with features at z12-z13, plus dense sample centers at z14-z15
    tiles_to_check: set[tuple[int, int, int]] = set(expected_backbone_count.keys())
    # Also include tiles covering all records at every requested zoom (capped cleanly for z14-z15)
    tile_feature_density: dict[int, Counter] = defaultdict(Counter)
    for rec in records:
        for z in probe_zooms:
            if rec["minzoom"] <= z <= rec.get("maxzoom", 99):
                tx, ty = lonlat_to_tile_xy(rec["mid_lon"], rec["mid_lat"], z)
                tile_feature_density[z][(tx, ty)] += 1
    for z in probe_zooms:
        if z <= 13:
            for tx, ty in tile_feature_density[z]:
                tiles_to_check.add((z, tx, ty))
        else:
            # Top 30 densest tiles at z14 / z15
            for (tx, ty), _cnt in tile_feature_density[z].most_common(30):
                tiles_to_check.add((z, tx, ty))

    with PMTilesReader(pmtiles_path) as reader:
        summary["available"] = True
        summary["min_zoom"] = reader.header.min_zoom
        summary["max_zoom"] = reader.header.max_zoom
        summary["file_size_bytes"] = os.path.getsize(pmtiles_path)
        meta_layers = [l.get("id") for l in (reader.metadata.get("vector_layers") or [])]
        summary["vector_layers"] = meta_layers

        if "bike_routes" not in meta_layers:
            findings.append(
                make_finding(
                    detector="pmtiles_sanity",
                    subtype="missing_vector_layer",
                    phase="display",
                    root_cause=ROOT_CAUSE_TILE,
                    severity="critical",
                    zoom=12,
                    lat=39.98,
                    lon=-105.16,
                    corridor_name="bike-routes.pmtiles",
                    message="PMTiles archive metadata is missing expected 'bike_routes' vector layer.",
                    metrics={"layers": meta_layers},
                )
            )

        for z, tx, ty in sorted(tiles_to_check):
            summary["checked_tiles"] += 1
            gz_bytes = reader.get_tile_gzipped(z, tx, ty)
            clon, clat = tile_xy_to_center_lonlat(z, tx, ty)
            exp_feat = expected_featured_by_tile.get((z, tx, ty), set())
            exp_bb = expected_backbone_count.get((z, tx, ty), 0)

            if gz_bytes is None:
                if exp_feat or exp_bb >= 3:
                    summary["missing_backbone_drops"] += 1
                    findings.append(
                        make_finding(
                            detector="pmtiles_sanity",
                            subtype="missing_tile_with_backbone",
                            phase="display",
                            root_cause=ROOT_CAUSE_TILE,
                            severity="critical",
                            zoom=z,
                            lat=clat,
                            lon=clon,
                            corridor_name=next(iter(sorted(exp_feat)), f"Tile {z}/{tx}/{ty}"),
                            featured_route=next(iter(sorted(exp_feat)), ""),
                            bike_tier=1 if exp_feat else 2,
                            message=(
                                f"Compiled tile {z}/{tx}/{ty} is empty in PMTiles despite "
                                f"{exp_bb} expected backbone features ({', '.join(sorted(exp_feat)) or 'tier 1-2'})."
                            ),
                            metrics={"tile": f"{z}/{tx}/{ty}", "expected_backbone": exp_bb},
                        )
                    )
                continue

            summary["non_empty_tiles"] += 1
            gz_len = len(gz_bytes)
            if gz_len > summary["max_tile_gzip_bytes"]:
                summary["max_tile_gzip_bytes"] = gz_len
                summary["max_tile_zxy"] = f"{z}/{tx}/{ty}"

            if gz_len >= size_warn_bytes:
                summary["approaching_limit"] += 1
                sev = "critical" if gz_len >= size_critical_bytes else "high"
                findings.append(
                    make_finding(
                        detector="pmtiles_sanity",
                        subtype="tile_approaching_size_limit",
                        phase="display",
                        root_cause=ROOT_CAUSE_TILE,
                        severity=sev,
                        zoom=z,
                        lat=clat,
                        lon=clon,
                        corridor_name=f"Tile {z}/{tx}/{ty}",
                        bike_tier=2,
                        message=(
                            f"Compiled tile {z}/{tx}/{ty} is {gz_len / 1024:.1f} KiB gzipped "
                            f"(approaching tippecanoe 500 KiB drop limit)."
                        ),
                        metrics={"tile": f"{z}/{tx}/{ty}", "gzip_bytes": gz_len},
                    )
                )

            # Decode MVT payload to verify expected z12-z13 featured & tier 1-2 backbone presence
            if z in (12, 13) and (exp_feat or exp_bb >= 3):
                try:
                    raw_mvt = gzip.decompress(gz_bytes) if reader.header.tile_compression == COMPRESSION_GZIP else reader.get_tile(z, tx, ty)
                    tile_info = decode_mvt_tile_summary(raw_mvt, target_layer="bike_routes")
                    missing_slugs = sorted(exp_feat - tile_info["featured_routes"])
                    if missing_slugs:
                        summary["missing_backbone_drops"] += len(missing_slugs)
                        for slug in missing_slugs:
                            findings.append(
                                make_finding(
                                    detector="pmtiles_sanity",
                                    subtype="missing_featured_in_tile",
                                    phase="display",
                                    root_cause=ROOT_CAUSE_TILE,
                                    severity="critical",
                                    zoom=z,
                                    lat=clat,
                                    lon=clon,
                                    corridor_name=slug,
                                    featured_route=slug,
                                    bike_tier=1,
                                    message=(
                                        f"Featured route '{slug}' present in z{z} GeoJSON is missing "
                                        f"from compiled PMTiles tile {z}/{tx}/{ty} (decoded {tile_info['feature_count']} features)."
                                    ),
                                    metrics={
                                        "tile": f"{z}/{tx}/{ty}",
                                        "featured_route": slug,
                                        "tile_feature_count": tile_info["feature_count"],
                                        "gzip_bytes": gz_len,
                                    },
                                )
                            )
                    # Check for partial/complete backbone drop in non-empty tiles (allowing for tippecanoe coalescing)
                    decoded_cnt = tile_info["feature_count"]
                    if (exp_bb >= 3 and decoded_cnt == 0) or (exp_bb >= 8 and decoded_cnt < max(1, int(exp_bb * 0.25))):
                        summary["missing_backbone_drops"] += 1
                        findings.append(
                            make_finding(
                                detector="pmtiles_sanity",
                                subtype="partial_backbone_drop",
                                phase="display",
                                root_cause=ROOT_CAUSE_TILE,
                                severity="high" if decoded_cnt > 0 else "critical",
                                zoom=z,
                                lat=clat,
                                lon=clon,
                                corridor_name=f"Tile {z}/{tx}/{ty}",
                                bike_tier=2,
                                message=(
                                    f"Compiled tile {z}/{tx}/{ty} decoded only {decoded_cnt} feature(s) "
                                    f"despite {exp_bb} expected z{z} tier 1-2 backbone features."
                                ),
                                metrics={
                                    "tile": f"{z}/{tx}/{ty}",
                                    "decoded_features": decoded_cnt,
                                    "expected_backbone": exp_bb,
                                    "gzip_bytes": gz_len,
                                },
                            )
                        )
                except Exception as exc:
                    findings.append(
                        make_finding(
                            detector="pmtiles_sanity",
                            subtype="mvt_decode_error",
                            phase="display",
                            root_cause=ROOT_CAUSE_TILE,
                            severity="high",
                            zoom=z,
                            lat=clat,
                            lon=clon,
                            corridor_name=f"Tile {z}/{tx}/{ty}",
                            message=f"Failed to decode MVT tile {z}/{tx}/{ty}: {exc}",
                            metrics={"tile": f"{z}/{tx}/{ty}"},
                        )
                    )

    return findings, summary


# ---------------------------------------------------------------------------
# Phase B — Routing Graph & Display-vs-Router Alignment (11..15)
# ---------------------------------------------------------------------------


def _parse_osm_layer(tags: dict) -> int:
    raw = str((tags or {}).get("layer") or "").strip()
    if raw:
        try:
            return int(float(raw.split(";")[0]))
        except ValueError:
            pass
    tunnel = str((tags or {}).get("tunnel") or "").strip().lower()
    bridge = str((tags or {}).get("bridge") or "").strip().lower()
    if tunnel in ("yes", "building_passage", "culvert", "underpass"):
        return -1
    if bridge in ("yes", "viaduct", "boardwalk"):
        return 1
    return 0


def _node_base_id(node_id) -> str:
    s = str(node_id)
    if s.endswith("_side1") or s.endswith("_side2"):
        return s.rsplit("_", 1)[0]
    if "_L" in s:
        head, tail = s.rsplit("_L", 1)
        if tail.lstrip("-").isdigit():
            return head
    return s


def detect_routing_graph_defects(
    G,
    display_records: list[dict] | None = None,
    max_near_miss: int = 250,
    max_conflation: int = 250,
) -> tuple[list[dict], dict]:
    """Run Phase B detectors (11..15) on a NetworkX DiGraph routing graph."""
    import networkx as nx

    findings = []
    n_nodes = G.number_of_nodes()
    n_edges = G.number_of_edges()

    # Build undirected view and edge spatial index
    U = G.to_undirected(as_view=False)
    weak_comps = list(nx.weakly_connected_components(G)) if n_nodes else []
    strong_comps = list(nx.strongly_connected_components(G)) if n_nodes else []
    routing_summary = {
        "nodes": n_nodes,
        "edges": n_edges,
        "weak_components": len(weak_comps),
        "strong_components": len(strong_comps),
    }

    if n_nodes == 0:
        return findings, routing_summary

    edge_grid = SpatialSegmentGrid(cell_deg=0.0005)
    low_stress_grid = SpatialSegmentGrid(cell_deg=0.0006)
    seen_undir_edges = set()
    low_stress_edge_count = 0

    for u, v, data in G.edges(data=True):
        nu, nv = G.nodes[u], G.nodes[v]
        if "lat" not in nu or "lon" not in nu or "lat" not in nv or "lon" not in nv:
            continue
        lon1, lat1 = float(nu["lon"]), float(nu["lat"])
        lon2, lat2 = float(nv["lon"]), float(nv["lat"])
        ekey = (str(u), str(v)) if str(u) <= str(v) else (str(v), str(u))
        if ekey not in seen_undir_edges:
            seen_undir_edges.add(ekey)
            coords = [[lon1, lat1], [lon2, lat2]]
            layer_val = _parse_osm_layer(data.get("tags") or {})
            edge_grid.add_polyline(coords, (u, v, layer_val, data), step_m=25.0)

            etype = str(data.get("type") or "")
            fac = str(data.get("facility_type") or "")
            stress = str(data.get("bikestress") or "")
            mult = float(data.get("multiplier") or 10.0)
            is_low_stress = (
                etype in ("separated_path", "residential", "sharrow_minor")
                or fac in (
                    "Protected Bike Lane",
                    "Separated Bike Lane",
                    "On-Street Bike Lane",
                    "Designated Bike Route",
                    "Contra Flow Bike Lane",
                )
                or stress == "Low"
                or mult <= 1.5
            )
            if is_low_stress and etype != "blocked" and mult < 100000.0:
                low_stress_edge_count += 1
                low_stress_grid.add_polyline(coords, (u, v), step_m=20.0)

    routing_summary["low_stress_edges"] = low_stress_edge_count

    # --- Detector 11: Near-miss unlinked junctions (2-15 m) ---
    near_miss_found = 0
    for node in U.nodes():
        if near_miss_found >= max_near_miss:
            break
        deg = U.degree(node)
        if deg != 1:
            continue
        nd = G.nodes[node]
        if "lat" not in nd or "lon" not in nd:
            continue
        lon, lat = float(nd["lon"]), float(nd["lat"])
        nbr = next(iter(U.neighbors(node)))
        inc_data = G.get_edge_data(node, nbr) or G.get_edge_data(nbr, node) or {}
        node_layer = _parse_osm_layer(inc_data.get("tags") or {})
        base_u = _node_base_id(node)

        # Quick 3-hop BFS (max 45 m) to exclude already-connected local geometry
        reachable = {node}
        q = deque([(node, 0, 0.0)])
        while q:
            cur, hops, d_acc = q.popleft()
            if hops >= 3:
                continue
            for nxt in U.neighbors(cur):
                if nxt in reachable:
                    continue
                ed = G.get_edge_data(cur, nxt) or G.get_edge_data(nxt, cur) or {}
                elen = float(ed.get("length") or 15.0)
                if d_acc + elen <= 45.0:
                    reachable.add(nxt)
                    q.append((nxt, hops + 1, d_acc + elen))

        best_hit = None
        for dist_m, clon, clat, _tx, _ty, (ea, eb, elayer, edata) in edge_grid.query_near_point(lon, lat, 15.0):
            if dist_m < 2.0:
                continue
            if ea in reachable or eb in reachable:
                continue
            if _node_base_id(ea) == base_u or _node_base_id(eb) == base_u:
                continue
            if elayer != node_layer:
                continue  # true grade separation
            if best_hit is None or dist_m < best_hit[0]:
                best_hit = (dist_m, clon, clat, ea, eb, edata)

        if best_hit is not None:
            dist_m, clon, clat, ea, eb, edata = best_hit
            near_miss_found += 1
            inc_name = str(inc_data.get("name") or "Unnamed Edge")
            tgt_name = str(edata.get("name") or "Unnamed Edge")
            nbr_nd = G.nodes[nbr]
            findings.append(
                make_finding(
                    detector="near_miss_unlinked_junctions",
                    subtype="near_miss_junction",
                    phase="routing",
                    root_cause=ROOT_CAUSE_ROUTING,
                    severity="high" if dist_m <= 6.0 else "medium",
                    zoom=15,
                    lat=lat,
                    lon=lon,
                    corridor_name=inc_name if inc_name != "Unnamed Path" else tgt_name,
                    message=(
                        f"Dead-end routing node on '{inc_name}' stops {dist_m:.1f} m from "
                        f"'{tgt_name}' with no shared node or connector."
                    ),
                    metrics={"gap_m": round(dist_m, 1), "node_id": str(node)},
                    geometries=[
                        _line_geom([[float(nbr_nd["lon"]), float(nbr_nd["lat"])], [lon, lat]], role="offending", label=inc_name),
                        _line_geom([[lon, lat], [clon, clat]], role="gap", label=f"Unlinked ({dist_m:.1f} m)"),
                    ],
                )
            )

    # --- Detector 12: Disconnected routing islands & one-way traps ---
    if len(weak_comps) > 1:
        weak_sorted = sorted(weak_comps, key=len, reverse=True)
        for comp in weak_sorted[1:]:
            if len(comp) < 2:
                continue
            sub_g = G.subgraph(comp)
            # Deduplicate undirected edges so one-way islands keep their full physical length
            seen_island_edges = set()
            tot_len = 0.0
            for eu, ev, d in sub_g.edges(data=True):
                ek = (str(eu), str(ev)) if str(eu) <= str(ev) else (str(ev), str(eu))
                if ek not in seen_island_edges:
                    seen_island_edges.add(ek)
                    tot_len += float(d.get("length") or 0.0)
            if tot_len < 20.0:
                continue
            rep = next(iter(comp))
            nd = G.nodes[rep]
            sample_lines = []
            for eu, ev in list(sub_g.edges())[:4]:
                nu, nv = G.nodes[eu], G.nodes[ev]
                sample_lines.append(_line_geom([[float(nu["lon"]), float(nu["lat"])], [float(nv["lon"]), float(nv["lat"])]], role="offending", label="Disconnected island"))
            findings.append(
                make_finding(
                    detector="disconnected_islands_and_oneway_traps",
                    subtype="disconnected_routing_island",
                    phase="routing",
                    root_cause=ROOT_CAUSE_ROUTING,
                    severity="high" if len(comp) >= 10 or tot_len >= 200.0 else "medium",
                    zoom=14,
                    lat=float(nd["lat"]),
                    lon=float(nd["lon"]),
                    corridor_name=f"Routing Island ({len(comp)} nodes)",
                    message=f"Disconnected routing island with {len(comp)} nodes (~{tot_len:.0f} m of edges).",
                    metrics={"node_count": len(comp), "approx_length_m": round(tot_len, 1)},
                    geometries=sample_lines,
                )
            )

    # One-way traps via non-largest strongly connected components
    if len(strong_comps) > 1:
        strong_sorted = sorted(strong_comps, key=len, reverse=True)
        main_scc = strong_sorted[0]
        # Group adjacent non-main-SCC nodes into trap clusters so a 20-node one-way cul-de-sac is 1 finding
        non_main = set()
        for scc in strong_sorted[1:]:
            non_main.update(scc)
        trap_sub = U.subgraph(non_main)
        for cluster in sorted(nx.connected_components(trap_sub), key=len, reverse=True)[:100]:
            # Classify whether sink (entered from main_scc, cannot exit) or source (can exit, cannot enter)
            can_enter = any(pred in main_scc for n in cluster for pred in G.predecessors(n))
            can_exit = any(succ in main_scc for n in cluster for succ in G.successors(n))
            if can_enter and can_exit:
                continue
            edge_lens = []
            sample_lines = []
            names = []
            for n in cluster:
                for succ in G.successors(n):
                    if succ in cluster or succ in main_scc:
                        ed = G[n][succ]
                        edge_lens.append(float(ed.get("length") or 0.0))
                        nm = str(ed.get("name") or "")
                        if nm and nm != "Unnamed Path":
                            names.append(nm)
                        if len(sample_lines) < 4:
                            nu, nv = G.nodes[n], G.nodes[succ]
                            sample_lines.append(_line_geom([[float(nu["lon"]), float(nu["lat"])], [float(nv["lon"]), float(nv["lat"])]], role="offending", label=nm or "One-way trap"))
            tot_len = sum(edge_lens)
            if len(cluster) < 2 and tot_len < 15.0:
                continue
            rep = next(iter(cluster))
            nd = G.nodes[rep]
            trap_kind = "oneway_sink_trap" if (can_enter and not can_exit) else ("oneway_source_trap" if (can_exit and not can_enter) else "oneway_isolated_trap")
            corridor = names[0] if names else f"One-way trap ({len(cluster)} nodes)"
            findings.append(
                make_finding(
                    detector="disconnected_islands_and_oneway_traps",
                    subtype=trap_kind,
                    phase="routing",
                    root_cause=ROOT_CAUSE_ROUTING,
                    severity="high" if len(cluster) >= 4 or tot_len >= 100.0 else "medium",
                    zoom=15,
                    lat=float(nd["lat"]),
                    lon=float(nd["lon"]),
                    corridor_name=corridor,
                    message=f"One-way routing trap ({trap_kind}): {len(cluster)} node(s), {tot_len:.0f} m on '{corridor}'.",
                    metrics={"node_count": len(cluster), "length_m": round(tot_len, 1), "trap_kind": trap_kind},
                    geometries=sample_lines,
                )
            )

    # --- Detector 13: Illegal / dangerous edge leakage ---
    seen_illegal = set()
    for u, v, data in G.edges(data=True):
        ekey = (str(u), str(v)) if str(u) <= str(v) else (str(v), str(u))
        if ekey in seen_illegal:
            continue
        mult = float(data.get("multiplier") or 1.0)
        etype = str(data.get("type") or "")
        if etype == "blocked" or mult >= 100000.0:
            continue
        tags = data.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        bicycle = str(tags.get("bicycle") or "").strip().lower()
        bicycles_allowed = str(data.get("bicycles_allowed") or "").strip().lower()
        fac = str(data.get("facility_type") or "")
        reason = None
        sev = "critical"
        if hw in ("motorway", "motorway_link"):
            reason = f"routable {hw}"
        elif hw == "steps":
            reason = "routable stairs (highway=steps)"
            sev = "high"
        elif bicycle in ("no", "prohibited"):
            reason = f"bicycle={bicycle} edge is routable"
        elif bicycles_allowed == "no":
            reason = "GIS bicycles_allowed=No trail is routable"
            sev = "high"
        elif hw in ("trunk", "trunk_link") and etype != "separated_path" and fac in ("", "None"):
            reason = f"unseparated {hw} edge is routable"
            sev = "high"

        if reason is not None:
            seen_illegal.add(ekey)
            nu, nv = G.nodes[u], G.nodes[v]
            mid_lat = 0.5 * (float(nu["lat"]) + float(nv["lat"]))
            mid_lon = 0.5 * (float(nu["lon"]) + float(nv["lon"]))
            nm = str(data.get("name") or hw or "Illegal Edge")
            findings.append(
                make_finding(
                    detector="illegal_dangerous_edge_leakage",
                    subtype=hw or "bicycle_forbidden",
                    phase="routing",
                    root_cause=ROOT_CAUSE_ROUTING,
                    severity=sev,
                    zoom=15,
                    lat=mid_lat,
                    lon=mid_lon,
                    corridor_name=nm,
                    message=f"Illegal/dangerous routing edge leakage on '{nm}': {reason} (multiplier={mult:.2f}).",
                    metrics={"highway": hw, "bicycle": bicycle, "bicycles_allowed": bicycles_allowed, "multiplier": round(mult, 2)},
                    geometries=[_line_geom([[float(nu["lon"]), float(nu["lat"])], [float(nv["lon"]), float(nv["lat"])]], role="offending", label=reason)],
                )
            )

    # --- Detector 14: False grade-separation snaps & elevation spikes ---
    # 14a. False grade-separation snaps at shared nodes
    major_hws = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link", "secondary", "secondary_link"}
    for node in U.nodes():
        if U.degree(node) < 2:
            continue
        grade_sep_edges = []
        arterial_edges = []
        for nbr in U.neighbors(node):
            ed = G.get_edge_data(node, nbr) or G.get_edge_data(nbr, node) or {}
            tags = ed.get("tags") or {}
            hw = str(tags.get("highway") or "").lower()
            layer_val = _parse_osm_layer(tags)
            tunnel = str(tags.get("tunnel") or "").lower()
            bridge = str(tags.get("bridge") or "").lower()
            if tunnel in ("yes", "building_passage", "culvert") or bridge == "yes" or layer_val != 0:
                grade_sep_edges.append((nbr, layer_val, ed))
            if hw in major_hws or ed.get("is_major"):
                arterial_edges.append((nbr, layer_val, ed))
        if grade_sep_edges and arterial_edges:
            # Flag if a grade-separated edge (tunnel/bridge/non-zero layer) shares a node with an arterial
            # at a DIFFERENT layer — excluding normal bridge/tunnel portal abutments along the same named road.
            for g_nbr, g_layer, g_ed in grade_sep_edges:
                g_name = str(g_ed.get("name") or "").strip()
                g_hw = str((g_ed.get("tags") or {}).get("highway") or "").lower()
                g_is_road = g_hw not in ("footway", "path", "pedestrian", "steps", "cycleway", "")
                for a_nbr, a_layer, a_ed in arterial_edges:
                    if g_nbr == a_nbr or g_layer == a_layer:
                        continue
                    a_name = str(a_ed.get("name") or "").strip()
                    a_hw = str((a_ed.get("tags") or {}).get("highway") or "").lower()
                    # Same road transitioning onto/off its own bridge or tunnel portal is valid topology;
                    # two differently named roads of the same highway class are NOT a same-road portal.
                    if g_is_road and (
                        (g_name and a_name and g_name.lower() == a_name.lower())
                        or (not g_name and not a_name and g_hw == a_hw)
                    ):
                        continue
                    nd = G.nodes[node]
                    gn = G.nodes[g_nbr]
                    an = G.nodes[a_nbr]
                    g_label = g_name or "Underpass/Bridge"
                    a_label = a_name or "Arterial"
                    findings.append(
                        make_finding(
                            detector="false_grade_separation_and_elevation_spikes",
                            subtype="false_grade_separation_snap",
                            phase="routing",
                            root_cause=ROOT_CAUSE_ROUTING,
                            severity="critical",
                            zoom=15,
                            lat=float(nd["lat"]),
                            lon=float(nd["lon"]),
                            corridor_name=f"{g_label} / {a_label}",
                            message=(
                                f"False grade-separation snap: '{g_label}' (layer={g_layer}) shares routing node "
                                f"with arterial '{a_label}' (layer={a_layer})."
                            ),
                            metrics={"path_layer": g_layer, "arterial_layer": a_layer, "node_id": str(node)},
                            geometries=[
                                _line_geom([[float(nd["lon"]), float(nd["lat"])], [float(gn["lon"]), float(gn["lat"])]], role="offending", label=f"{g_label} (L{g_layer})"),
                                _line_geom([[float(nd["lon"]), float(nd["lat"])], [float(an["lon"]), float(an["lat"])]], role="context", label=f"{a_label} (L{a_layer})"),
                            ],
                        )
                    )
                    break
                else:
                    continue
                break

    # 14b. Elevation / grade spikes
    seen_elev = set()
    for u, v, data in G.edges(data=True):
        ekey = (str(u), str(v)) if str(u) <= str(v) else (str(v), str(u))
        if ekey in seen_elev:
            continue
        elen = float(data.get("length") or 0.0)
        grade = abs(float(data.get("grade_pct") or 0.0))
        etype = str(data.get("type") or "")
        off_type = str(data.get("offstreet_type") or "")
        surface = str((data.get("tags") or {}).get("surface") or "").strip().lower()
        is_unpaved = off_type == "Soft Surface Trail" or surface in {
            "dirt", "gravel", "unpaved", "ground", "earth", "rock",
            "grass", "sand", "mud", "fine_gravel", "compacted", "woodchips",
        }
        is_mup = (etype == "separated_path" or off_type in ("Multi-Use Path", "Bike Park Path")) and not is_unpaved
        if (is_mup and elen >= 10.0 and grade >= 12.0) or (elen >= 15.0 and grade >= 22.0):
            seen_elev.add(ekey)
            nu, nv = G.nodes[u], G.nodes[v]
            mid_lat = 0.5 * (float(nu["lat"]) + float(nv["lat"]))
            mid_lon = 0.5 * (float(nu["lon"]) + float(nv["lon"]))
            nm = str(data.get("name") or off_type or "Path")
            findings.append(
                make_finding(
                    detector="false_grade_separation_and_elevation_spikes",
                    subtype="elevation_spike",
                    phase="routing",
                    root_cause=ROOT_CAUSE_ROUTING,
                    severity="high" if (is_mup and grade >= 16.0) else "medium",
                    zoom=15,
                    lat=mid_lat,
                    lon=mid_lon,
                    corridor_name=nm,
                    message=f"Unrealistic {grade:.1f}% grade spike over {elen:.0f} m on '{nm}' ({etype}).",
                    metrics={"grade_pct": round(grade, 1), "length_m": round(elen, 1), "edge_type": etype},
                    geometries=[_line_geom([[float(nu["lon"]), float(nu["lat"])], [float(nv["lon"]), float(nv["lat"])]], role="offending", label=f"{grade:.1f}% grade")],
                )
            )

    # --- Detector 15: Display-vs-router conflation misses ---
    if display_records:
        conflation_found = 0
        for rec in display_records:
            if conflation_found >= max_conflation:
                break
            if rec["is_connector"] or rec["path_subtype"] == "soft" or rec["length_m"] < 60.0:
                continue
            if rec["route_category"] not in ("paths", "protected", "lanes", "featured"):
                continue
            if rec["bike_tier"] > 3:
                continue
            samples = sample_polyline(rec["coords"], step_m=30.0)
            if not samples:
                continue
            matched_len = 0.0
            total_len = 0.0
            for mlon, mlat, _tx, _ty, slen in samples:
                total_len += slen
                if low_stress_grid.query_near_point(mlon, mlat, 25.0):
                    matched_len += slen
            cov_ratio = matched_len / max(total_len, 1e-6)
            if cov_ratio < 0.40:
                conflation_found += 1
                any_routable = bool(edge_grid.query_near_point(rec["mid_lon"], rec["mid_lat"], 25.0))
                sev = "high" if (rec["featured_route"] or rec["bike_tier"] <= 2 or not any_routable) else "medium"
                findings.append(
                    make_finding(
                        detector="display_vs_router_conflation_misses",
                        subtype="no_routable_edge" if not any_routable else "high_stress_mismatch",
                        phase="routing",
                        root_cause=ROOT_CAUSE_ROUTING,
                        severity=sev,
                        zoom=rec["minzoom"],
                        lat=rec["mid_lat"],
                        lon=rec["mid_lon"],
                        corridor_name=best_corridor_name(rec),
                        featured_route=rec["featured_route"],
                        route_category=rec["route_category"],
                        path_subtype=rec["path_subtype"],
                        bike_tier=rec["bike_tier"],
                        message=(
                            f"Prominent display {rec['style_key']} (T{rec['bike_tier']}, {rec['length_m']:.0f} m) "
                            f"only {cov_ratio * 100:.0f}% matched by low-stress routing edges "
                            + ("(no routable edge nearby)." if not any_routable else "(nearby routing edge is high-stress).")
                        ),
                        metrics={
                            "low_stress_coverage_pct": round(cov_ratio * 100.0, 1),
                            "length_m": round(rec["length_m"], 1),
                            "any_routable_nearby": any_routable,
                        },
                        geometries=[_line_geom(rec["coords"], role="offending", label=f"Unconflated {rec['style_key']}")],
                    )
                )

    return findings, routing_summary


# ---------------------------------------------------------------------------
# Hotspot Clustering, Scorecard & Baseline Ratchet
# ---------------------------------------------------------------------------


def cluster_hotspots(
    findings: list[dict],
    radius_m: float = 250.0,
    top_n: int = 30,
) -> list[dict]:
    """Greedy highest-severity seed clustering (~250 m radius) into ranked hotspots."""
    if not findings:
        return []
    # Sort findings highest severity_score first so seeds always anchor the worst defects
    order = sorted(range(len(findings)), key=lambda i: (-findings[i]["severity_score"], findings[i]["lat"], findings[i]["lon"]))
    grid = SpatialPointGrid(cell_deg=0.0025)
    for idx in order:
        f = findings[idx]
        grid.add(f["lon"], f["lat"], idx)

    assigned = set()
    hotspots = []
    for seed_idx in order:
        if seed_idx in assigned:
            continue
        seed = findings[seed_idx]
        members = [seed_idx]
        assigned.add(seed_idx)
        for _d, _px, _py, cand_idx in grid.query_radius(seed["lon"], seed["lat"], radius_m):
            if cand_idx not in assigned:
                assigned.add(cand_idx)
                members.append(cand_idx)

        member_objs = [findings[i] for i in members]
        member_objs.sort(key=lambda f: -f["severity_score"])

        # Diminishing-returns aggregate severity score so concentrated high-severity clusters rank highest
        scores = [f["severity_score"] for f in member_objs]
        agg_score = scores[0] + sum(0.35 * s / (1.0 + 0.15 * k) for k, s in enumerate(scores[1:], start=1))

        # Weighted centroid
        w_sum = sum(f["severity_score"] for f in member_objs) or 1.0
        c_lat = sum(f["lat"] * f["severity_score"] for f in member_objs) / w_sum
        c_lon = sum(f["lon"] * f["severity_score"] for f in member_objs) / w_sum
        region, subregion = classify_region(c_lat, c_lon)

        rc_counts = Counter(f["root_cause"] for f in member_objs)
        det_counts = Counter(f["detector"] for f in member_objs)
        zoom_list = sorted({f["zoom"] for f in member_objs if f["zoom"] is not None})
        featured_list = sorted({f["featured_route"] for f in member_objs if f["featured_route"]})

        # Pick best display title from highest-scoring named corridor
        primary_name = next(
            (f["corridor_name"] for f in member_objs if f["corridor_name"] and not f["corridor_name"].startswith("Tile ")),
            member_objs[0]["corridor_name"],
        )
        primary_rc = rc_counts.most_common(1)[0][0]
        primary_zoom = min(zoom_list) if zoom_list else 14

        # Collect deduplicated highlight geometries (cap at 18 polylines per hotspot card for snappy rendering)
        geoms = []
        seen_geom = set()
        for f in member_objs[:10]:
            for g in f.get("geometries") or []:
                pts = g.get("coordinates") or []
                if len(pts) < 2:
                    continue
                gkey = (g.get("role"), tuple(pts[0]), tuple(pts[-1]), len(pts))
                if gkey in seen_geom:
                    continue
                seen_geom.add(gkey)
                geoms.append({**g, "root_cause": f["root_cause"], "detector": f["detector"], "zoom": f["zoom"]})
                if len(geoms) >= 18:
                    break
            if len(geoms) >= 18:
                break

        markers = [
            {
                "lat": f["lat"],
                "lon": f["lon"],
                "root_cause": f["root_cause"],
                "detector": f["detector"],
                "zoom": f["zoom"],
                "severity": f["severity"],
                "message": f["message"],
            }
            for f in member_objs[:12]
        ]

        hotspots.append(
            {
                "title": primary_name,
                "severity_score": round(agg_score, 1),
                "finding_count": len(member_objs),
                "lat": round(c_lat, 6),
                "lon": round(c_lon, 6),
                "region": region,
                "subregion": subregion,
                "primary_root_cause": primary_rc,
                "primary_zoom": primary_zoom,
                "zooms": zoom_list,
                "featured_routes": featured_list,
                "root_cause_counts": dict(rc_counts),
                "detector_counts": dict(det_counts),
                "detectors": sorted(det_counts.keys()),
                "top_findings": [
                    {
                        "detector": f["detector"],
                        "subtype": f["subtype"],
                        "root_cause": f["root_cause"],
                        "severity": f["severity"],
                        "severity_score": f["severity_score"],
                        "zoom": f["zoom"],
                        "message": f["message"],
                        "metrics": f["metrics"],
                    }
                    for f in member_objs[:8]
                ],
                "geometries": geoms,
                "markers": markers,
            }
        )

    hotspots.sort(key=lambda h: (-h["severity_score"], -h["finding_count"], h["lat"], h["lon"]))
    ranked = hotspots[:top_n]
    for rank, h in enumerate(ranked, start=1):
        h["rank"] = rank
    return ranked


def compute_visibility_coverage(records: list[dict], zooms: list[int]) -> dict:
    """Compute visible corridor length (km) per zoom to prevent over-hiding regressions."""
    visible_km: dict[str, float] = {}
    featured_km: dict[str, float] = {}
    tier12_km: dict[str, float] = {}
    for z in sorted(zooms):
        vis_m = 0.0
        feat_m = 0.0
        t12_m = 0.0
        for rec in records:
            if rec["is_connector"] or rec["minzoom"] > z or z > rec.get("maxzoom", 99):
                continue
            ln = rec["length_m"]
            vis_m += ln
            if rec["featured_route"]:
                feat_m += ln
            if rec["bike_tier"] <= 2:
                t12_m += ln
        visible_km[str(z)] = round(vis_m / 1000.0, 3)
        featured_km[str(z)] = round(feat_m / 1000.0, 3)
        tier12_km[str(z)] = round(t12_m / 1000.0, 3)
    return {
        "visible_km_by_zoom": visible_km,
        "featured_km_by_zoom": featured_km,
        "tier12_km_by_zoom": tier12_km,
    }


def diff_findings(
    current_findings: list[dict],
    previous_findings: list[dict],
    match_radius_m: float = 35.0,
) -> dict:
    """Compute order-independent maximum-cardinality 1-to-1 spatial matching per bucket."""
    prev_buckets: dict[tuple, list[tuple[int, dict]]] = defaultdict(list)
    for idx, f in enumerate(previous_findings):
        key = (f.get("detector"), f.get("subtype"), f.get("root_cause"), f.get("zoom"))
        prev_buckets[key].append((idx, f))

    cur_buckets: dict[tuple, list[tuple[int, dict]]] = defaultdict(list)
    for idx, f in enumerate(current_findings):
        key = (f.get("detector"), f.get("subtype"), f.get("root_cause"), f.get("zoom"))
        cur_buckets[key].append((idx, f))

    matched_prev: set[int] = set()
    matched_cur: set[int] = set()

    # Exact maximum-cardinality bipartite matching (Kuhn's augmenting path algorithm,
    # preferring closest neighbors first) within each (detector, subtype, root_cause, zoom) bucket.
    for key, cur_items in cur_buckets.items():
        prev_items = prev_buckets.get(key)
        if not prev_items:
            continue
        grid = SpatialPointGrid(cell_deg=0.0005)
        for pidx, pf in prev_items:
            grid.add(float(pf.get("lon", 0.0)), float(pf.get("lat", 0.0)), pidx)

        adj: dict[int, list[int]] = {}
        for cidx, cf in cur_items:
            hits = grid.query_radius(float(cf.get("lon", 0.0)), float(cf.get("lat", 0.0)), match_radius_m)
            if hits:
                hits.sort(key=lambda h: h[0])
                adj[cidx] = [pidx for _d, _lon, _lat, pidx in hits]

        # Order current items with fewest candidates first (constrained items match cleanly),
        # then augment via DFS to guarantee global maximum-cardinality 1-to-1 assignment.
        match_r: dict[int, int] = {}  # pidx -> cidx

        def _try_augment(cidx: int, seen_p: set[int]) -> bool:
            for pidx in adj.get(cidx, ()):
                if pidx in seen_p:
                    continue
                seen_p.add(pidx)
                if pidx not in match_r or _try_augment(match_r[pidx], seen_p):
                    match_r[pidx] = cidx
                    return True
            return False

        for cidx in sorted(adj.keys(), key=lambda c: (len(adj[c]), c)):
            _try_augment(cidx, set())

        for pidx, cidx in match_r.items():
            matched_prev.add(pidx)
            matched_cur.add(cidx)

    persisted_count = len(matched_cur)
    introduced = [f for idx, f in enumerate(current_findings) if idx not in matched_cur]
    resolved = [f for idx, f in enumerate(previous_findings) if idx not in matched_prev]

    def _summarize(items: list[dict]) -> dict:
        by_rc = Counter(f.get("root_cause") for f in items)
        by_det = Counter(f.get("detector") for f in items)
        by_zoom = Counter(str(f.get("zoom")) for f in items if f.get("zoom") is not None)
        return {
            "total": len(items),
            "by_root_cause": dict(by_rc),
            "by_detector": dict(by_det),
            "by_zoom": dict(by_zoom),
        }

    intro_gen = [f for f in introduced if f.get("root_cause") == ROOT_CAUSE_GEN]
    intro_gen.sort(key=lambda f: (-float(f.get("severity_score", 0.0)), str(f.get("detector")), int(f.get("zoom") or 0)))

    return {
        "match_radius_m": match_radius_m,
        "persisted_count": persisted_count,
        "resolved_summary": _summarize(resolved),
        "introduced_summary": _summarize(introduced),
        "top_introduced_generalization_bugs": [
            {
                "detector": f.get("detector"),
                "subtype": f.get("subtype"),
                "zoom": f.get("zoom"),
                "severity": f.get("severity"),
                "severity_score": f.get("severity_score"),
                "lat": f.get("lat"),
                "lon": f.get("lon"),
                "corridor_name": f.get("corridor_name"),
                "message": f.get("message"),
            }
            for f in intro_gen[:25]
        ],
    }


def build_scorecard(
    findings: list[dict],
    zooms: list[int],
    island_breakdown: dict[str, dict[str, int]],
    pmtiles_summary: dict,
    routing_summary: dict | None = None,
    feature_count: int = 0,
    visibility_coverage: dict | None = None,
) -> dict:
    """Aggregate findings into a compact deterministic scorecard for ratchet & reporting."""
    totals = Counter(f["root_cause"] for f in findings)
    by_zoom: dict[str, dict[str, int]] = {}
    for z in sorted(zooms):
        z_findings = [f for f in findings if f["zoom"] == z and f["phase"] == "display"]
        zc = Counter(f["root_cause"] for f in z_findings)
        by_zoom[str(z)] = {
            ROOT_CAUSE_GEN: zc.get(ROOT_CAUSE_GEN, 0),
            ROOT_CAUSE_RAW: zc.get(ROOT_CAUSE_RAW, 0),
            ROOT_CAUSE_TILE: zc.get(ROOT_CAUSE_TILE, 0),
            "total": len(z_findings),
        }

    all_detectors = list(ALL_PHASE_A_DETECTORS) + (list(ALL_PHASE_B_DETECTORS) if routing_summary is not None else [])
    by_detector: dict[str, dict[str, int]] = {}
    by_detector_zoom: dict[str, dict[str, int]] = {}
    for det in all_detectors:
        df = [f for f in findings if f["detector"] == det]
        dc = Counter(f["root_cause"] for f in df)
        by_detector[det] = {
            "total": len(df),
            ROOT_CAUSE_GEN: dc.get(ROOT_CAUSE_GEN, 0),
            ROOT_CAUSE_RAW: dc.get(ROOT_CAUSE_RAW, 0),
            ROOT_CAUSE_TILE: dc.get(ROOT_CAUSE_TILE, 0),
            ROOT_CAUSE_ROUTING: dc.get(ROOT_CAUSE_ROUTING, 0),
        }
        by_detector_zoom[det] = {
            str(z): sum(1 for f in df if f["zoom"] == z)
            for z in sorted(zooms)
        }

    by_region = dict(Counter(f["region"] for f in findings))
    by_subregion = dict(Counter(f["subregion"] for f in findings))

    return {
        "feature_count": feature_count,
        "zooms": sorted(zooms),
        "totals": {
            "all": len(findings),
            ROOT_CAUSE_GEN: totals.get(ROOT_CAUSE_GEN, 0),
            ROOT_CAUSE_RAW: totals.get(ROOT_CAUSE_RAW, 0),
            ROOT_CAUSE_TILE: totals.get(ROOT_CAUSE_TILE, 0),
            ROOT_CAUSE_ROUTING: totals.get(ROOT_CAUSE_ROUTING, 0),
        },
        "by_zoom": by_zoom,
        "by_detector": by_detector,
        "by_detector_zoom": by_detector_zoom,
        "floating_islands_breakdown": island_breakdown,
        "by_region": by_region,
        "by_subregion": by_subregion,
        "pmtiles_summary": pmtiles_summary,
        "routing_summary": routing_summary,
        "visibility_coverage": visibility_coverage,
    }


def compare_against_baseline(
    current_report: dict,
    baseline_report: dict,
    tolerance: int = 0,
    max_coverage_drop_pct: float = 2.0,
    max_featured_drop_pct: float = 0.5,
) -> dict:
    """Compare current scorecard counts against a saved baseline scorecard for ratchet gating."""
    cur_sc = current_report.get("scorecard") or {}
    base_sc = baseline_report.get("scorecard") or {}

    regressions = []
    improvements = []
    unchanged = 0

    def _check(metric_key: str, cur_val: int, base_val: int):
        nonlocal unchanged
        delta = cur_val - base_val
        entry = {"metric": metric_key, "baseline": base_val, "current": cur_val, "delta": delta}
        if delta > tolerance:
            regressions.append(entry)
        elif delta < 0:
            improvements.append(entry)
        else:
            unchanged += 1

    # Check PMTiles availability regression (missing archive must not pass against a verified baseline)
    base_pm_avail = bool((base_sc.get("pmtiles_summary") or {}).get("available"))
    cur_pm_avail = bool((cur_sc.get("pmtiles_summary") or {}).get("available"))
    if base_pm_avail and not cur_pm_avail:
        regressions.append({
            "metric": "pmtiles.available",
            "baseline": 1,
            "current": 0,
            "delta": 1,
        })

    # Compare totals per root cause (only compare routing_graph_bug when both reports ran Phase B)
    cur_tot = cur_sc.get("totals") or {}
    base_tot = base_sc.get("totals") or {}
    cur_has_routing = cur_sc.get("routing_summary") is not None
    base_has_routing = base_sc.get("routing_summary") is not None
    has_both_routing = cur_has_routing and base_has_routing
    warnings = []
    if cur_has_routing and not base_has_routing:
        warnings.append("Baseline was created without --include-routing; Phase B routing counts have no baseline to compare.")
    for k in (ROOT_CAUSE_GEN, ROOT_CAUSE_RAW, ROOT_CAUSE_TILE, ROOT_CAUSE_ROUTING):
        if k == ROOT_CAUSE_ROUTING and not has_both_routing:
            continue
        if k in base_tot:
            _check(f"totals.{k}", int(cur_tot.get(k, 0)), int(base_tot.get(k, 0)))

    # Compare per-zoom breakdown
    cur_bz = cur_sc.get("by_zoom") or {}
    base_bz = base_sc.get("by_zoom") or {}
    for z_str, b_counts in base_bz.items():
        if z_str not in cur_bz:
            continue
        c_counts = cur_bz[z_str]
        for rc in (ROOT_CAUSE_GEN, ROOT_CAUSE_RAW, ROOT_CAUSE_TILE):
            if rc in b_counts:
                _check(f"zoom.z{z_str}.{rc}", int(c_counts.get(rc, 0)), int(b_counts.get(rc, 0)))

    # Compare per-detector totals and generalization_bug counts
    cur_bd = cur_sc.get("by_detector") or {}
    base_bd = base_sc.get("by_detector") or {}
    for det, b_counts in base_bd.items():
        if det not in cur_bd:
            continue
        c_counts = cur_bd[det]
        _check(f"detector.{det}.total", int(c_counts.get("total", 0)), int(b_counts.get("total", 0)))
        if ROOT_CAUSE_GEN in b_counts:
            _check(
                f"detector.{det}.{ROOT_CAUSE_GEN}",
                int(c_counts.get(ROOT_CAUSE_GEN, 0)),
                int(b_counts.get(ROOT_CAUSE_GEN, 0)),
            )

    # Guard against over-hiding ("cheating" gap metrics by dropping map visibility at overview zooms)
    coverage_deltas: dict[str, dict] = {}
    cur_cov = cur_sc.get("visibility_coverage") or {}
    base_cov = base_sc.get("visibility_coverage") or {}
    if cur_cov and not base_cov:
        warnings.append(
            "Baseline lacks visibility_coverage metrics; overview coverage floor guardrail was skipped "
            "(regenerate baseline with current audit_network_qc.py to enforce it)."
        )
    if cur_cov and base_cov:
        for field, label, max_drop in (
            ("visible_km_by_zoom", "visible_km", max_coverage_drop_pct),
            ("featured_km_by_zoom", "featured_km", max_featured_drop_pct),
            ("tier12_km_by_zoom", "tier12_km", max_coverage_drop_pct),
        ):
            cur_map = cur_cov.get(field) or {}
            base_map = base_cov.get(field) or {}
            for z_str, base_km in base_map.items():
                if z_str not in cur_map or int(z_str) >= 15:
                    continue
                cur_km = float(cur_map[z_str])
                base_km_f = float(base_km)
                if base_km_f <= 0.0:
                    continue
                drop_pct = (base_km_f - cur_km) / base_km_f * 100.0
                key = f"coverage.z{z_str}.{label}"
                coverage_deltas[key] = {
                    "baseline_km": round(base_km_f, 3),
                    "current_km": round(cur_km, 3),
                    "delta_km": round(cur_km - base_km_f, 3),
                    "drop_pct": round(drop_pct, 2),
                }
                if drop_pct > max_drop:
                    regressions.append({
                        "metric": key,
                        "baseline": round(base_km_f, 3),
                        "current": round(cur_km, 3),
                        "delta": round(cur_km - base_km_f, 3),
                        "drop_pct": round(drop_pct, 2),
                        "max_drop_pct": max_drop,
                    })

    return {
        "passed": len(regressions) == 0,
        "tolerance": tolerance,
        "regressions": regressions,
        "improvements": improvements,
        "unchanged_count": unchanged,
        "warnings": warnings,
        "coverage_deltas": coverage_deltas,
    }


# ---------------------------------------------------------------------------
# End-to-End Audit Runner
# ---------------------------------------------------------------------------


def run_network_qc_audit(
    geojson: dict,
    *,
    zooms: list[int] | None = None,
    pmtiles_path: str | None = None,
    routing_graph=None,
    top_hotspots: int = 30,
    cluster_radius_m: float = 250.0,
    baseline_report: dict | None = None,
    tolerance: int = 0,
    max_coverage_drop_pct: float = 2.0,
    max_featured_drop_pct: float = 0.5,
    diff_previous_report: dict | None = None,
    diff_match_radius_m: float = 35.0,
) -> dict:
    """Execute the full Phase A (+ optional Phase B) audit and return the structured report."""
    t0 = time.time()
    zoom_list = sorted({int(z) for z in (zooms or [12, 13, 14, 15])})
    if 15 not in zoom_list:
        zoom_list.append(15)
        zoom_list.sort()

    records = prepare_display_features(geojson)
    all_indices = [r["idx"] for r in records]

    # Build z15 baseline connected components & segment grid (always needed for root-cause tagging).
    # Use endpoint_snap_m=6.0 (< 8.0 m collinear gap floor) so genuine 8-10 m raw GIS gaps stay
    # disconnected at z15 and are accurately classified as raw_gis_gap rather than generalization_bug.
    z15_rec_to_comp, z15_comp_members = build_connected_components(
        records, all_indices, endpoint_snap_m=6.0, tjunction_snap_m=5.0
    )
    z15_comp_lengths = {
        cid: sum(records[m]["length_m"] for m in members if not records[m]["is_connector"])
        for cid, members in z15_comp_members.items()
    }
    z15_seg_grid = SpatialSegmentGrid(cell_deg=0.0006)
    for rec in records:
        if not rec["is_connector"]:
            z15_seg_grid.add_polyline(rec["coords"], rec["idx"], step_m=20.0)

    # Build per-zoom contexts & connected components
    zoom_ctxs: dict[int, dict] = {}
    zoom_comps: dict[int, tuple[dict[int, int], dict[int, list[int]]]] = {}
    for z in zoom_list:
        ctx = build_zoom_context(records, z, include_connectors=False)
        zoom_ctxs[z] = ctx
        if z == 15:
            zoom_comps[z] = (z15_rec_to_comp, z15_comp_members)
        else:
            zoom_comps[z] = build_connected_components(
                records, ctx["vis_all"], endpoint_snap_m=10.0, tjunction_snap_m=6.0
            )

    findings: list[dict] = []
    # Phase A Detectors 1..10
    findings.extend(detect_zoom_component_splits(records, zoom_list, z15_rec_to_comp, zoom_comps))
    f2, island_breakdown = detect_floating_islands_and_slivers(
        records, zoom_list, z15_rec_to_comp, z15_comp_lengths, zoom_comps
    )
    findings.extend(f2)
    findings.extend(detect_collinear_corridor_gaps(records, zoom_list, zoom_ctxs, z15_seg_grid, z15_rec_to_comp))
    findings.extend(detect_cross_street_side_flips(records, zoom_list, zoom_ctxs, z15_seg_grid, z15_rec_to_comp))
    findings.extend(detect_parallel_overview_lines(records, zoom_list, zoom_ctxs))
    findings.extend(detect_category_color_flicker(records, zoom_list, zoom_ctxs))
    findings.extend(detect_dangling_spurs_and_undershoots(records, zoom_list, zoom_ctxs, z15_seg_grid))
    findings.extend(detect_jurisdiction_seam_anomalies(records, zoom_list, zoom_ctxs))
    findings.extend(detect_featured_continuity_and_labels(records, zoom_list))
    f10, pmtiles_summary = detect_pmtiles_sanity(records, pmtiles_path, zoom_list)
    findings.extend(f10)

    # Phase B Detectors 11..15 (optional)
    routing_summary = None
    if routing_graph is not None:
        f_routing, routing_summary = detect_routing_graph_defects(routing_graph, display_records=records)
        findings.extend(f_routing)

    # Deterministic IDs sorted by severity_score desc
    findings.sort(key=lambda f: (-f["severity_score"], f["detector"], f["zoom"] or 0, f["lat"], f["lon"]))
    for idx, f in enumerate(findings, start=1):
        f["id"] = f"f{idx:05d}"

    hotspots = cluster_hotspots(findings, radius_m=cluster_radius_m, top_n=top_hotspots)
    visibility_coverage = compute_visibility_coverage(records, zoom_list)
    scorecard = build_scorecard(
        findings,
        zoom_list,
        island_breakdown=island_breakdown,
        pmtiles_summary=pmtiles_summary,
        routing_summary=routing_summary,
        feature_count=len(records),
        visibility_coverage=visibility_coverage,
    )

    report = {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "elapsed_seconds": round(time.time() - t0, 2),
        "scorecard": scorecard,
        "hotspots": hotspots,
        "findings_count": len(findings),
        "findings": findings,
    }
    if baseline_report is not None:
        report["baseline_comparison"] = compare_against_baseline(
            report,
            baseline_report,
            tolerance=tolerance,
            max_coverage_drop_pct=max_coverage_drop_pct,
            max_featured_drop_pct=max_featured_drop_pct,
        )
    if diff_previous_report is not None:
        prev_findings = diff_previous_report.get("findings") or []
        report["findings_diff"] = diff_findings(findings, prev_findings, match_radius_m=diff_match_radius_m)
    return report


# ---------------------------------------------------------------------------
# Interactive MapLibre HTML Report Generator
# ---------------------------------------------------------------------------


def generate_qc_html_report(
    report: dict,
    *,
    api_base: str = DEFAULT_API_BASE,
    prod_base: str = PROD_APP_BASE,
) -> str:
    """Build a self-contained single-file interactive MapLibre HTML QC hotspot gallery."""
    sc = report.get("scorecard") or {}
    totals = sc.get("totals") or {}
    by_zoom = sc.get("by_zoom") or {}
    by_det = sc.get("by_detector") or {}
    by_det_z = sc.get("by_detector_zoom") or {}
    hotspots = report.get("hotspots") or []
    baseline_cmp = report.get("baseline_comparison")
    zooms = sc.get("zooms") or [12, 13, 14, 15]
    def _safe_http_origin(raw_url: str, fallback: str) -> str:
        from urllib.parse import urlparse

        candidate = str(raw_url or "").strip().rstrip("/")
        if candidate.endswith("/api"):
            candidate = candidate[:-4]
        parsed = urlparse(candidate)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return fallback.rstrip("/")

    origin = _safe_http_origin(api_base, DEFAULT_API_BASE)
    safe_prod = _safe_http_origin(prod_base, PROD_APP_BASE)

    payload = {
        "generatedAt": report.get("generated_at", ""),
        "elapsedSeconds": report.get("elapsed_seconds", 0),
        "localOrigin": origin,
        "prodOrigin": safe_prod,
        "darkStyleUrl": f"{origin}/map-styles/dark.json",
        "daylightStyleUrl": f"{origin}/map-styles/daylight.json",
        "zooms": zooms,
        "detectorLabels": DETECTOR_LABELS,
        "scorecard": sc,
        "hotspots": hotspots,
    }
    payload_json = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")

    # Build summary scorecard rows across zooms
    zoom_rows_html = []
    for z in zooms:
        zc = by_zoom.get(str(z), {})
        zoom_rows_html.append(
            f"<tr>"
            f"<td><strong>z{z}</strong></td>"
            f'<td class="num gen">{zc.get(ROOT_CAUSE_GEN, 0):,}</td>'
            f'<td class="num raw">{zc.get(ROOT_CAUSE_RAW, 0):,}</td>'
            f'<td class="num tile">{zc.get(ROOT_CAUSE_TILE, 0):,}</td>'
            f'<td class="num"><strong>{zc.get("total", 0):,}</strong></td>'
            f"</tr>"
        )

    # Build per-detector breakdown rows
    det_rows_html = []
    for det, counts in by_det.items():
        dz = by_det_z.get(det, {})
        z_cells = "".join(f'<td class="num">{dz.get(str(z), 0):,}</td>' for z in zooms)
        det_rows_html.append(
            f"<tr>"
            f"<td>{html_lib.escape(DETECTOR_LABELS.get(det, det))}</td>"
            f'<td class="num gen">{counts.get(ROOT_CAUSE_GEN, 0):,}</td>'
            f'<td class="num raw">{counts.get(ROOT_CAUSE_RAW, 0):,}</td>'
            f'<td class="num tile">{counts.get(ROOT_CAUSE_TILE, 0):,}</td>'
            f'<td class="num rtg">{counts.get(ROOT_CAUSE_ROUTING, 0):,}</td>'
            f"{z_cells}"
            f'<td class="num"><strong>{counts.get("total", 0):,}</strong></td>'
            f"</tr>"
        )

    zoom_headers_html = "".join(f'<th class="num">z{z}</th>' for z in zooms)

    # Floating islands breakdown chips
    island_chips = []
    for z_str, cats in (sc.get("floating_islands_breakdown") or {}).items():
        if cats:
            parts = ", ".join(f"{k}: {v}" for k, v in list(cats.items())[:6])
            island_chips.append(f'<span class="chip">z{html_lib.escape(z_str)} islands — {html_lib.escape(parts)}</span>')
    island_html = "".join(island_chips)

    # Baseline comparison banner
    baseline_html = ""
    if baseline_cmp is not None:
        b_cls = "badge-pass" if baseline_cmp.get("passed") else "badge-fail"
        b_txt = (
            f"RATCHET PASS ({len(baseline_cmp.get('improvements') or [])} improved)"
            if baseline_cmp.get("passed")
            else f"RATCHET REGRESSION ({len(baseline_cmp.get('regressions') or [])} regressed)"
        )
        baseline_html = f'<span class="badge {b_cls}">{html_lib.escape(b_txt)}</span>'

    # Detector filter dropdown options
    det_options = ['<option value="all">All Defect Classes</option>']
    for det in by_det:
        det_options.append(f'<option value="{html_lib.escape(det)}">{html_lib.escape(DETECTOR_LABELS.get(det, det))}</option>')

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Colorado Bike Map — Network QC Audit Report</title>
<link rel="stylesheet" href="{MAPLIBRE_CSS_CDN}" />
<style>
  :root {{
    color-scheme: dark light;
    --qc-bg: #0b0f17;
    --qc-card: var(--card, #141923);
    --qc-fg: var(--foreground, #eef2f7);
    --qc-muted: var(--muted-foreground, #94a3b8);
    --qc-border: var(--border, rgba(148, 163, 184, 0.22));
    --qc-secondary: var(--secondary, rgba(148, 163, 184, 0.14));
    --qc-gen: #f97316;
    --qc-raw: #eab308;
    --qc-tile: #ec4899;
    --qc-rtg: #38bdf8;
    --qc-pass: #22c55e;
    --qc-fail: #ef4444;
    --qc-radius: var(--radius, 12px);
    --qc-font: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
    --qc-mono: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace);
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --qc-bg: #f8fafc;
      --qc-card: var(--card, #ffffff);
      --qc-fg: var(--foreground, #0f172a);
      --qc-muted: var(--muted-foreground, #475569);
      --qc-border: var(--border, rgba(15, 23, 42, 0.12));
      --qc-secondary: var(--secondary, rgba(15, 23, 42, 0.06));
    }}
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background: var(--qc-bg);
    font-family: var(--qc-font);
    color: var(--qc-fg);
  }}
  .wrap {{
    max-width: 1480px;
    margin: 0 auto;
    padding: 14px 16px 28px;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }}
  .panel {{
    background: var(--qc-card);
    border: 1px solid var(--qc-border);
    border-radius: var(--qc-radius);
    padding: 14px 16px;
  }}
  .header-row {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
  }}
  .title {{
    margin: 0;
    font-size: 18px;
    font-weight: 700;
  }}
  .meta {{
    font-size: 12px;
    color: var(--qc-muted);
    font-family: var(--qc-mono);
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 10px;
    margin-top: 12px;
  }}
  .kpi {{
    background: var(--qc-secondary);
    border: 1px solid var(--qc-border);
    border-radius: 10px;
    padding: 10px 12px;
  }}
  .kpi-label {{
    font-size: 11px;
    color: var(--qc-muted);
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }}
  .kpi-val {{
    font-size: 22px;
    font-weight: 800;
    font-family: var(--qc-mono);
    margin-top: 2px;
  }}
  .gen {{ color: var(--qc-gen); }}
  .raw {{ color: var(--qc-raw); }}
  .tile {{ color: var(--qc-tile); }}
  .rtg {{ color: var(--qc-rtg); }}
  .tables-grid {{
    display: grid;
    grid-template-columns: minmax(260px, 1fr) minmax(420px, 2.2fr);
    gap: 14px;
    margin-top: 12px;
  }}
  @media (max-width: 960px) {{
    .tables-grid {{ grid-template-columns: 1fr; }}
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 12px;
  }}
  th, td {{
    padding: 6px 8px;
    border-bottom: 1px solid var(--qc-border);
    text-align: left;
  }}
  th {{
    color: var(--qc-muted);
    font-weight: 600;
    font-size: 11px;
    text-transform: uppercase;
  }}
  .num {{
    text-align: right;
    font-family: var(--qc-mono);
  }}
  .controls {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }}
  .btn, select {{
    appearance: none;
    border: 1px solid var(--qc-border);
    background: var(--qc-secondary);
    color: var(--qc-fg);
    border-radius: 999px;
    padding: 5px 11px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
  }}
  select {{
    padding-right: 22px;
    border-radius: 8px;
  }}
  .btn:hover {{ opacity: 0.88; }}
  .btn.active {{
    border-color: var(--qc-rtg);
    box-shadow: 0 0 0 1px var(--qc-rtg) inset;
  }}
  .badge {{
    display: inline-flex;
    align-items: center;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    font-family: var(--qc-mono);
    border: 1px solid var(--qc-border);
  }}
  .badge-gen {{ background: rgba(249,115,22,0.16); color: var(--qc-gen); border-color: rgba(249,115,22,0.4); }}
  .badge-raw {{ background: rgba(234,179,8,0.16); color: var(--qc-raw); border-color: rgba(234,179,8,0.4); }}
  .badge-tile {{ background: rgba(236,72,153,0.16); color: var(--qc-tile); border-color: rgba(236,72,153,0.4); }}
  .badge-rtg {{ background: rgba(56,189,248,0.16); color: var(--qc-rtg); border-color: rgba(56,189,248,0.4); }}
  .badge-pass {{ background: rgba(34,197,94,0.16); color: var(--qc-pass); border-color: rgba(34,197,94,0.4); }}
  .badge-fail {{ background: rgba(239,68,68,0.16); color: var(--qc-fail); border-color: rgba(239,68,68,0.4); }}
  .chip {{
    display: inline-block;
    font-size: 11px;
    color: var(--qc-muted);
    background: var(--qc-secondary);
    border: 1px solid var(--qc-border);
    border-radius: 6px;
    padding: 3px 8px;
    margin: 4px 6px 0 0;
    font-family: var(--qc-mono);
  }}
  .overview-panel {{ display: none; }}
  .overview-panel.open {{ display: block; }}
  .overview-map {{ width: 100%; height: 380px; border-radius: 8px; overflow: hidden; }}
  .grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
    gap: 14px;
  }}
  .card {{
    background: var(--qc-card);
    border: 1px solid var(--qc-border);
    border-radius: var(--qc-radius);
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }}
  .card-head {{
    padding: 12px 14px 10px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  .card-title-row {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px;
  }}
  .card-name {{
    margin: 0;
    font-size: 14px;
    font-weight: 700;
    line-height: 1.3;
  }}
  .rank-tag {{
    color: var(--qc-muted);
    font-family: var(--qc-mono);
    margin-right: 5px;
  }}
  .map-wrap {{
    position: relative;
    width: 100%;
    height: 250px;
    border-top: 1px solid var(--qc-border);
    border-bottom: 1px solid var(--qc-border);
  }}
  .hotspot-map {{ width: 100%; height: 100%; }}
  .map-actions {{
    position: absolute;
    top: 8px;
    left: 8px;
    right: 8px;
    z-index: 600;
    display: flex;
    justify-content: space-between;
    pointer-events: none;
  }}
  .map-btn-group {{
    display: flex;
    gap: 4px;
    pointer-events: auto;
  }}
  .map-btn {{
    appearance: none;
    border: 1px solid rgba(255,255,255,0.22);
    background: rgba(15,23,42,0.84);
    color: #f8fafc;
    border-radius: 6px;
    padding: 3px 7px;
    font-size: 11px;
    font-weight: 700;
    font-family: var(--qc-mono);
    cursor: pointer;
    backdrop-filter: blur(4px);
  }}
  .map-btn.active {{
    background: #0284c7;
    border-color: #7dd3fc;
  }}
  .card-foot {{
    padding: 10px 14px 12px;
    font-size: 11.5px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  .finding-list {{
    margin: 0;
    padding-left: 16px;
    color: var(--qc-muted);
    display: flex;
    flex-direction: column;
    gap: 3px;
  }}
  .finding-list li strong {{ color: var(--qc-fg); }}
  .deep-links {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    padding-top: 4px;
    border-top: 1px solid var(--qc-border);
    align-items: center;
    justify-content: space-between;
  }}
  .deep-links a {{
    color: var(--qc-rtg);
    text-decoration: none;
    font-weight: 600;
    font-size: 11.5px;
    font-family: var(--qc-mono);
  }}
  .deep-links a:hover {{ text-decoration: underline; }}
  .pin {{
    width: 12px;
    height: 12px;
    border-radius: 50%;
    border: 2px solid #fff;
    box-shadow: 0 1px 4px rgba(0,0,0,0.6);
  }}
  .modal-backdrop {{
    position: fixed;
    inset: 0;
    background: rgba(2,6,23,0.8);
    z-index: 2000;
    display: none;
    align-items: center;
    justify-content: center;
    padding: 16px;
  }}
  .modal-backdrop.open {{ display: flex; }}
  .modal-box {{
    width: min(1100px, 100%);
    background: var(--qc-card);
    border: 1px solid var(--qc-border);
    border-radius: var(--qc-radius);
    overflow: hidden;
  }}
  .modal-head {{
    padding: 12px 16px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    border-bottom: 1px solid var(--qc-border);
  }}
  .modal-map {{ width: 100%; height: 560px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="panel">
    <div class="header-row">
      <div>
        <h1 class="title">Colorado Bike Map — Whole-Network QC Audit</h1>
        <div class="meta">
          {html_lib.escape(report.get("generated_at", ""))} · {sc.get("feature_count", 0):,} tile features audited in {report.get("elapsed_seconds", 0)}s · top {len(hotspots)} ranked hotspots
        </div>
      </div>
      <div class="controls">
        {baseline_html}
        <button class="btn" id="btn-overview">Overview Map</button>
        <button class="btn" id="btn-theme">Daylight Map</button>
      </div>
    </div>

    <div class="kpi-grid">
      <div class="kpi"><div class="kpi-label">Total Findings</div><div class="kpi-val">{totals.get("all", 0):,}</div></div>
      <div class="kpi"><div class="kpi-label">Generalization Bugs</div><div class="kpi-val gen">{totals.get(ROOT_CAUSE_GEN, 0):,}</div></div>
      <div class="kpi"><div class="kpi-label">Raw GIS Gaps</div><div class="kpi-val raw">{totals.get(ROOT_CAUSE_RAW, 0):,}</div></div>
      <div class="kpi"><div class="kpi-label">Tile Compile Drops</div><div class="kpi-val tile">{totals.get(ROOT_CAUSE_TILE, 0):,}</div></div>
      <div class="kpi"><div class="kpi-label">Routing Graph Bugs</div><div class="kpi-val rtg">{totals.get(ROOT_CAUSE_ROUTING, 0):,}</div></div>
    </div>

    <div class="tables-grid">
      <div>
        <table>
          <thead><tr><th>Zoom</th><th class="num">Gen Bug</th><th class="num">Raw GIS</th><th class="num">Tile Drop</th><th class="num">Total</th></tr></thead>
          <tbody>{''.join(zoom_rows_html)}</tbody>
        </table>
        <div style="margin-top:8px">{island_html}</div>
      </div>
      <div style="overflow-x:auto">
        <table>
          <thead><tr><th>Detector</th><th class="num">Gen</th><th class="num">Raw</th><th class="num">Tile</th><th class="num">Rtg</th>{zoom_headers_html}<th class="num">Total</th></tr></thead>
          <tbody>{''.join(det_rows_html)}</tbody>
        </table>
      </div>
    </div>
  </div>

  <div class="panel">
    <div class="controls">
      <select id="filter-detector">{''.join(det_options)}</select>
      <select id="filter-root-cause">
        <option value="all">All Root Causes</option>
        <option value="generalization_bug">Generalization Bugs</option>
        <option value="raw_gis_gap">Raw GIS Gaps</option>
        <option value="tile_compile_drop">Tile Compile Drops</option>
        <option value="routing_graph_bug">Routing Graph Bugs</option>
      </select>
      <select id="filter-zoom">
        <option value="all">All Zooms</option>
        {''.join(f'<option value="{z}">z{z}</option>' for z in zooms)}
      </select>
      <select id="filter-region">
        <option value="all">All Regions</option>
        <option value="boulder">Boulder</option>
        <option value="broomfield">Broomfield</option>
        <option value="corridor">Corridor (Louisville/Lafayette/Superior/Erie/Westminster)</option>
      </select>
      <span class="meta" id="visible-count">Showing {len(hotspots)} hotspots</span>
    </div>
  </div>

  <div class="panel overview-panel" id="overview-panel">
    <div class="overview-map" id="overview-map"></div>
  </div>

  <div class="grid" id="hotspots-grid"></div>
</div>

<div class="modal-backdrop" id="modal">
  <div class="modal-box">
    <div class="modal-head">
      <strong id="modal-title"></strong>
      <div class="controls">
        <button class="btn" data-modal-zoom="12.2">z12</button>
        <button class="btn" data-modal-zoom="13.2">z13</button>
        <button class="btn" data-modal-zoom="14.2">z14</button>
        <button class="btn" data-modal-zoom="15.4">z15</button>
        <button class="btn" id="modal-close">Close</button>
      </div>
    </div>
    <div class="modal-map" id="modal-map"></div>
  </div>
</div>

<script src="{MAPLIBRE_JS_CDN}"></script>
<script>
const DATA = {payload_json};
let mapTheme = "dark";
const cardEntries = [];
let activeMaps = [];
const MAX_ACTIVE_MAPS = 8;
let overviewMap = null;
let modalMap = null;
let modalMarkers = [];
let activeModalHotspot = null;

const RC_COLOR = {{
  generalization_bug: "#f97316",
  raw_gis_gap: "#eab308",
  tile_compile_drop: "#ec4899",
  routing_graph_bug: "#38bdf8",
}};

function styleUrl() {{
  return mapTheme === "dark" ? DATA.darkStyleUrl : DATA.daylightStyleUrl;
}}

function escapeHtml(s) {{
  return String(s || "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}}

function rcBadge(rc, count) {{
  const cls = rc === "generalization_bug" ? "badge-gen" : (rc === "raw_gis_gap" ? "badge-raw" : (rc === "tile_compile_drop" ? "badge-tile" : "badge-rtg"));
  const label = rc === "generalization_bug" ? "gen" : (rc === "raw_gis_gap" ? "raw" : (rc === "tile_compile_drop" ? "tile" : "rtg"));
  return `<span class="badge ${{cls}}">${{label}} ${{count}}</span>`;
}}

function applyHotspotOverlay(map, h, markerSink) {{
  const features = (h.geometries || []).map(g => {{
    let color = RC_COLOR[g.root_cause] || "#f97316";
    let width = 4.5;
    let dash = [1, 0];
    if (g.role === "gap") {{ color = "#ef4444"; width = 3.5; dash = [2, 2]; }}
    else if (g.role === "hidden_z15") {{ color = "#a855f7"; width = 3.5; dash = [3, 2]; }}
    else if (g.role === "context") {{ color = "#94a3b8"; width = 2.5; }}
    return {{
      type: "Feature",
      geometry: {{ type: "LineString", coordinates: g.coordinates }},
      properties: {{ color, width, role: g.role || "offending" }},
    }};
  }});
  const fc = {{ type: "FeatureCollection", features }};
  const src = map.getSource("qc-overlay");
  if (src) src.setData(fc);
  else map.addSource("qc-overlay", {{ type: "geojson", data: fc }});
  if (!map.getLayer("qc-overlay-lines")) {{
    map.addLayer({{
      id: "qc-overlay-lines",
      type: "line",
      source: "qc-overlay",
      filter: ["!=", ["get", "role"], "gap"],
      layout: {{ "line-cap": "round", "line-join": "round" }},
      paint: {{
        "line-color": ["get", "color"],
        "line-width": ["get", "width"],
        "line-opacity": 0.92,
      }},
    }});
    map.addLayer({{
      id: "qc-overlay-gaps",
      type: "line",
      source: "qc-overlay",
      filter: ["==", ["get", "role"], "gap"],
      layout: {{ "line-cap": "round" }},
      paint: {{
        "line-color": "#ef4444",
        "line-width": 4,
        "line-dasharray": [1.5, 1.5],
        "line-opacity": 0.95,
      }},
    }});
  }}
  markerSink.forEach(m => m.remove());
  markerSink.length = 0;
  (h.markers || []).slice(0, 6).forEach(mk => {{
    const el = document.createElement("div");
    el.className = "pin";
    el.style.background = RC_COLOR[mk.root_cause] || "#f97316";
    el.title = mk.message;
    markerSink.push(new maplibregl.Marker({{ element: el, anchor: "center" }}).setLngLat([mk.lon, mk.lat]).addTo(map));
  }});
}}

function unmountCard(entry) {{
  if (!entry || !entry.map) return;
  entry.markers.forEach(m => m.remove());
  entry.markers = [];
  try {{ entry.map.remove(); }} catch (_) {{}}
  entry.map = null;
  activeMaps = activeMaps.filter(e => e !== entry);
}}

function mountCard(entry) {{
  if (!entry || entry.map) return;
  while (activeMaps.length >= MAX_ACTIVE_MAPS) {{
    const old = activeMaps.shift();
    if (old && old !== entry) unmountCard(old);
  }}
  const h = entry.hotspot;
  const initZoom = (h.primary_zoom || 13) + 0.25;
  const map = new maplibregl.Map({{
    container: entry.containerId,
    style: styleUrl(),
    center: [h.lon, h.lat],
    zoom: initZoom,
    scrollZoom: false,
    attributionControl: {{ compact: true }},
  }});
  entry.map = map;
  entry.markers = [];
  activeMaps.push(entry);
  map.on("style.load", () => applyHotspotOverlay(map, h, entry.markers));
}}

function buildCards() {{
  const grid = document.getElementById("hotspots-grid");
  DATA.hotspots.forEach((h, idx) => {{
    const card = document.createElement("div");
    card.className = "card";
    card.dataset.idx = String(idx);
    const rcBadges = Object.entries(h.root_cause_counts || {{}}).map(([k, v]) => rcBadge(k, v)).join(" ");
    const zoomBtns = [12, 13, 14, 15].map(z => {{
      const isAct = z === h.primary_zoom ? " active" : "";
      return `<button class="map-btn${{isAct}}" data-card-zoom="${{idx}}:${{z}}">${{"z" + z}}</button>`;
    }}).join("");
    const findingsHtml = (h.top_findings || []).slice(0, 4).map(f =>
      `<li><strong>[z${{f.zoom ?? "R"}} · ${{escapeHtml(f.subtype)}}]</strong> ${{escapeHtml(f.message)}}</li>`
    ).join("");
    const localUrl = `${{DATA.localOrigin}}/?lat=${{encodeURIComponent(h.lat)}}&lon=${{encodeURIComponent(h.lon)}}&zoom=${{encodeURIComponent(h.primary_zoom || 14)}}`;
    const prodUrl = `${{DATA.prodOrigin}}/?lat=${{encodeURIComponent(h.lat)}}&lon=${{encodeURIComponent(h.lon)}}&zoom=${{encodeURIComponent(h.primary_zoom || 14)}}`;

    card.innerHTML = `
      <div class="card-head">
        <div class="card-title-row">
          <h2 class="card-name"><span class="rank-tag">#${{h.rank}}</span>${{escapeHtml(h.title)}}</h2>
          <span class="badge">score ${{h.severity_score}}</span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:5px;align-items:center">
          ${{rcBadges}}
          <span class="meta">${{escapeHtml(h.subregion)}} · ${{h.finding_count}} defect(s)</span>
        </div>
      </div>
      <div class="map-wrap">
        <div class="hotspot-map" id="hmap-${{idx}}"></div>
        <div class="map-actions">
          <div class="map-btn-group">${{zoomBtns}}</div>
          <div class="map-btn-group">
            <button class="map-btn" data-reset="${{idx}}">Reset</button>
            <button class="map-btn" data-expand="${{idx}}">Expand</button>
          </div>
        </div>
      </div>
      <div class="card-foot">
        <ul class="finding-list">${{findingsHtml}}</ul>
        <div class="deep-links">
          <span class="meta">${{h.lat.toFixed(5)}}, ${{h.lon.toFixed(5)}}</span>
          <div style="display:flex;gap:10px">
            <a href="${{escapeHtml(localUrl)}}" target="_blank" rel="noopener">Open Local (:8081) ↗</a>
            <a href="${{escapeHtml(prodUrl)}}" target="_blank" rel="noopener">Open Prod ↗</a>
          </div>
        </div>
      </div>
    `;
    grid.appendChild(card);
    cardEntries.push({{ containerId: `hmap-${{idx}}`, cardEl: card, map: null, markers: [], hotspot: h }});
  }});

  if (typeof IntersectionObserver !== "undefined") {{
    const obs = new IntersectionObserver(entries => {{
      entries.forEach(io => {{
        const entry = cardEntries[Number(io.target.dataset.idx)];
        if (entry && io.isIntersecting && entry.cardEl.style.display !== "none") mountCard(entry);
      }});
    }}, {{ rootMargin: "160px 0px" }});
    cardEntries.forEach(e => obs.observe(e.cardEl));
  }} else {{
    cardEntries.slice(0, MAX_ACTIVE_MAPS).forEach(mountCard);
  }}

  grid.addEventListener("click", e => {{
    const cz = e.target.getAttribute("data-card-zoom");
    if (cz) {{
      const [iStr, zStr] = cz.split(":");
      const entry = cardEntries[Number(iStr)];
      const targetZ = Number(zStr) + 0.25;
      if (entry) {{
        if (!entry.map) mountCard(entry);
        entry.cardEl.querySelectorAll("[data-card-zoom]").forEach(b => b.classList.remove("active"));
        e.target.classList.add("active");
        entry.map?.easeTo({{ center: [entry.hotspot.lon, entry.hotspot.lat], zoom: targetZ, duration: 220 }});
      }}
      return;
    }}
    const rst = e.target.getAttribute("data-reset");
    if (rst !== null) {{
      const entry = cardEntries[Number(rst)];
      if (entry?.map) {{
        entry.map.easeTo({{ center: [entry.hotspot.lon, entry.hotspot.lat], zoom: (entry.hotspot.primary_zoom || 13) + 0.25, duration: 250 }});
      }}
      return;
    }}
    const exp = e.target.getAttribute("data-expand");
    if (exp !== null) {{
      openModal(DATA.hotspots[Number(exp)]);
    }}
  }});
}}

function applyFilters() {{
  const det = document.getElementById("filter-detector").value;
  const rc = document.getElementById("filter-root-cause").value;
  const z = document.getElementById("filter-zoom").value;
  const reg = document.getElementById("filter-region").value;
  let shown = 0;
  cardEntries.forEach(entry => {{
    const h = entry.hotspot;
    let ok = true;
    if (det !== "all" && !(h.detectors || []).includes(det)) ok = false;
    if (rc !== "all" && !((h.root_cause_counts || {{}})[rc] > 0)) ok = false;
    if (z !== "all" && !(h.zooms || []).includes(Number(z))) ok = false;
    if (reg !== "all" && h.region !== reg) ok = false;
    entry.cardEl.style.display = ok ? "" : "none";
    if (!ok && entry.map) unmountCard(entry);
    else if (ok) shown += 1;
  }});
  document.getElementById("visible-count").textContent = `Showing ${{shown}} / ${{cardEntries.length}} hotspots`;
}}

["filter-detector", "filter-root-cause", "filter-zoom", "filter-region"].forEach(id => {{
  document.getElementById(id).addEventListener("change", applyFilters);
}});

function openModal(h) {{
  activeModalHotspot = h;
  document.getElementById("modal-title").textContent = `#${{h.rank}} ${{h.title}} (score ${{h.severity_score}} · ${{h.finding_count}} defects)`;
  document.getElementById("modal").classList.add("open");
  if (!modalMap) {{
    modalMap = new maplibregl.Map({{
      container: "modal-map",
      style: styleUrl(),
      center: [h.lon, h.lat],
      zoom: (h.primary_zoom || 13) + 0.3,
      attributionControl: {{ compact: true }},
    }});
    modalMap.on("style.load", () => {{ if (activeModalHotspot) applyHotspotOverlay(modalMap, activeModalHotspot, modalMarkers); }});
  }} else {{
    setTimeout(() => {{
      modalMap.resize();
      modalMap.jumpTo({{ center: [h.lon, h.lat], zoom: (h.primary_zoom || 13) + 0.3 }});
      if (modalMap.isStyleLoaded()) applyHotspotOverlay(modalMap, h, modalMarkers);
    }}, 30);
  }}
}}

document.getElementById("modal-close").addEventListener("click", () => document.getElementById("modal").classList.remove("open"));
document.getElementById("modal").addEventListener("click", e => {{ if (e.target.id === "modal") document.getElementById("modal").classList.remove("open"); }});
document.querySelectorAll("[data-modal-zoom]").forEach(btn => {{
  btn.addEventListener("click", () => {{
    if (modalMap && activeModalHotspot) {{
      modalMap.easeTo({{ center: [activeModalHotspot.lon, activeModalHotspot.lat], zoom: Number(btn.getAttribute("data-modal-zoom")), duration: 220 }});
    }}
  }});
}});

document.getElementById("btn-theme").addEventListener("click", function() {{
  mapTheme = mapTheme === "dark" ? "daylight" : "dark";
  this.textContent = mapTheme === "dark" ? "Daylight Map" : "Dark Map";
  activeMaps.forEach(entry => entry.map?.setStyle(styleUrl()));
  if (overviewMap) overviewMap.setStyle(styleUrl());
  if (modalMap) modalMap.setStyle(styleUrl());
}});

document.getElementById("btn-overview").addEventListener("click", function() {{
  const panel = document.getElementById("overview-panel");
  const open = !panel.classList.contains("open");
  panel.classList.toggle("open", open);
  this.classList.toggle("active", open);
  if (open && !overviewMap) {{
    overviewMap = new maplibregl.Map({{
      container: "overview-map",
      style: styleUrl(),
      center: [-105.16, 39.98],
      zoom: 11,
      attributionControl: {{ compact: true }},
    }});
    overviewMap.on("style.load", () => {{
      DATA.hotspots.forEach((h, idx) => {{
        const el = document.createElement("div");
        el.className = "pin";
        el.style.width = "16px";
        el.style.height = "16px";
        el.style.background = RC_COLOR[h.primary_root_cause] || "#f97316";
        el.style.cursor = "pointer";
        el.title = `#${{h.rank}} ${{h.title}} (score ${{h.severity_score}})`;
        el.addEventListener("click", () => {{
          const card = cardEntries[idx]?.cardEl;
          if (card) card.scrollIntoView({{ behavior: "smooth", block: "center" }});
        }});
        new maplibregl.Marker({{ element: el, anchor: "center" }}).setLngLat([h.lon, h.lat]).addTo(overviewMap);
      }});
    }});
  }} else if (open && overviewMap) {{
    setTimeout(() => overviewMap.resize(), 40);
  }}
}});

buildCards();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# CLI & Live Data Loaders
# ---------------------------------------------------------------------------


def _load_or_export_geojson(args) -> dict:
    if args.geojson:
        with open(args.geojson, "r", encoding="utf-8") as handle:
            return json.load(handle)
    import build_tiles

    geojson = build_tiles.export_bike_routes_geojson(
        region_id=args.region,
        generalize_corridors=True,
    )
    if args.save_geojson:
        with open(args.save_geojson, "w", encoding="utf-8") as handle:
            json.dump(geojson, handle, separators=(",", ":"))
    return geojson


def _load_routing_graph(region_id: str | None = None):
    """Load the routing graph AND also inspect unpruned OSM data for pruned disconnected islands."""
    os.environ["USE_RUST_ROUTING"] = "0"
    import app as router
    import networkx as nx

    target = region_id or router.UNIFIED_GRAPH_ID
    router.build_graph(target)
    G = router.region_graphs.graph_for(target)
    if G is None:
        return None

    # Backend build_graph prunes to the largest weakly connected component; re-attach pruned
    # routable OSM islands (read-only on a shallow copy) so Detector 12 can observe them.
    try:
        config = router.get_region_config(target)
        osm_data = router.fetch_osm_data(target)
        nodes_map = {}
        for el in osm_data.get("elements") or []:
            if el.get("type") == "node":
                nodes_map[el["id"]] = (el["lat"], el["lon"])
        # Build undirected adjacency of routable ways not present in G
        existing_base = {_node_base_id(n) for n in G.nodes()}
        pruned_edges = []
        for el in osm_data.get("elements") or []:
            if el.get("type") != "way":
                continue
            tags = el.get("tags") or {}
            hw = str(tags.get("highway") or "").strip().lower()
            if not hw or hw in (
                "motorway",
                "motorway_link",
                "trunk",
                "trunk_link",
                "steps",
                "elevator",
                "proposed",
                "construction",
            ):
                continue
            if str(tags.get("bicycle") or "").strip().lower() in ("no", "prohibited"):
                continue
            if router._is_golf_path_way(tags):
                continue
            infra, mult = router.get_way_class_and_multiplier(tags, router.DEFAULT_WEIGHTS)
            if infra == "blocked" or mult >= 100000.0:
                continue
            if router._bike_edge_direction(tags, infra) != "both":
                continue
            wn = el.get("nodes") or []
            if len(wn) < 2:
                continue
            # Only inspect ways whose nodes were pruned out of the main connected graph
            if any(str(nid) in existing_base for nid in wn):
                continue
            for a, b in zip(wn, wn[1:]):
                if a in nodes_map and b in nodes_map:
                    lat1, lon1 = nodes_map[a]
                    lat2, lon2 = nodes_map[b]
                    pruned_edges.append((a, b, lat1, lon1, lat2, lon2, point_distance_m(lon1, lat1, lon2, lat2), tags.get("name", "Pruned Island")))
        if pruned_edges:
            G_aug = G.copy()
            for a, b, lat1, lon1, lat2, lon2, dist_m, nm in pruned_edges:
                ua, ub = f"pruned_{a}", f"pruned_{b}"
                if ua not in G_aug:
                    G_aug.add_node(ua, lat=lat1, lon=lon1)
                if ub not in G_aug:
                    G_aug.add_node(ub, lat=lat2, lon=lon2)
                G_aug.add_edge(ua, ub, length=dist_m, type="pruned_island", multiplier=1.0, name=nm, tags={})
                G_aug.add_edge(ub, ua, length=dist_m, type="pruned_island", multiplier=1.0, name=nm, tags={})
            return G_aug
    except Exception:
        pass
    return G


def print_console_summary(report: dict) -> None:
    sc = report["scorecard"]
    tot = sc["totals"]
    print("\n=== Colorado Bike Map — Network QC Scorecard ===")
    print(
        f"Features audited: {sc['feature_count']:,} | Elapsed: {report['elapsed_seconds']}s | "
        f"Total findings: {tot['all']:,}"
    )
    print(
        f"  generalization_bug={tot[ROOT_CAUSE_GEN]:,}  raw_gis_gap={tot[ROOT_CAUSE_RAW]:,}  "
        f"tile_compile_drop={tot[ROOT_CAUSE_TILE]:,}  routing_graph_bug={tot[ROOT_CAUSE_ROUTING]:,}"
    )
    print("\nBy Zoom (Display):")
    for z in sc["zooms"]:
        zc = sc["by_zoom"].get(str(z), {})
        print(
            f"  z{z}: total={zc.get('total', 0):5d}  "
            f"gen_bug={zc.get(ROOT_CAUSE_GEN, 0):5d}  "
            f"raw_gis={zc.get(ROOT_CAUSE_RAW, 0):5d}  "
            f"tile_drop={zc.get(ROOT_CAUSE_TILE, 0):4d}"
        )
    print("\nBy Detector:")
    for det, dc in sc["by_detector"].items():
        print(
            f"  {det:44s} total={dc['total']:5d}  "
            f"gen={dc[ROOT_CAUSE_GEN]:4d}  raw={dc[ROOT_CAUSE_RAW]:4d}  "
            f"tile={dc[ROOT_CAUSE_TILE]:3d}  rtg={dc[ROOT_CAUSE_ROUTING]:4d}"
        )
    if sc.get("floating_islands_breakdown"):
        print("\nFloating Short Islands (<400 m) Breakdown:")
        for z_str, cats in sc["floating_islands_breakdown"].items():
            top = ", ".join(f"{k}={v}" for k, v in list(cats.items())[:8])
            print(f"  z{z_str}: {top}")
    pm = sc.get("pmtiles_summary") or {}
    if pm.get("available"):
        print(
            f"\nPMTiles Sanity ({os.path.basename(pm['path'])}): "
            f"checked={pm['checked_tiles']} non_empty={pm['non_empty_tiles']} "
            f"max_tile={pm['max_tile_gzip_bytes']/1024:.1f} KiB ({pm['max_tile_zxy']}) "
            f"approaching_limit={pm['approaching_limit']} missing_backbone={pm['missing_backbone_drops']}"
        )
    print(f"\nTop {min(10, len(report['hotspots']))} Hotspots:")
    for h in report["hotspots"][:10]:
        print(
            f"  #{h['rank']:2d} [score {h['severity_score']:6.1f}] {h['title']} ({h['subregion']}) "
            f"— {h['finding_count']} defects {h['root_cause_counts']} @ ({h['lat']:.5f}, {h['lon']:.5f})"
        )
    cmp_res = report.get("baseline_comparison")
    if cmp_res is not None:
        status = "PASS" if cmp_res["passed"] else "FAIL (REGRESSION)"
        print(
            f"\nBaseline Ratchet: {status} | "
            f"regressions={len(cmp_res['regressions'])} improvements={len(cmp_res['improvements'])} "
            f"unchanged={cmp_res['unchanged_count']}"
        )
        for reg in cmp_res["regressions"][:15]:
            if "drop_pct" in reg:
                print(
                    f"  REGRESSION {reg['metric']}: {reg['baseline']} km -> {reg['current']} km "
                    f"(-{reg['drop_pct']}% > {reg['max_drop_pct']}% limit)"
                )
            else:
                print(f"  REGRESSION {reg['metric']}: {reg['baseline']} -> {reg['current']} (+{reg['delta']})")
        cov_d = cmp_res.get("coverage_deltas") or {}
        if cov_d:
            print("  Coverage deltas:")
            for k, v in sorted(cov_d.items()):
                sign = "+" if v["delta_km"] >= 0 else ""
                print(f"    {k:28s}: {v['baseline_km']:7.2f} -> {v['current_km']:7.2f} km ({sign}{v['delta_km']:.2f} km)")
        for w in cmp_res.get("warnings") or []:
            print(f"  WARNING: {w}")

    fdiff = report.get("findings_diff")
    if fdiff is not None:
        res_s = fdiff["resolved_summary"]
        int_s = fdiff["introduced_summary"]
        res_gen = (res_s.get("by_root_cause") or {}).get(ROOT_CAUSE_GEN, 0)
        int_gen = (int_s.get("by_root_cause") or {}).get(ROOT_CAUSE_GEN, 0)
        print(
            f"\nSpatial Churn Diff (r={fdiff['match_radius_m']} m): "
            f"persisted={fdiff['persisted_count']:,}  "
            f"resolved={res_s['total']:,} (gen={res_gen:,})  "
            f"introduced={int_s['total']:,} (gen={int_gen:,})"
        )
        for item in (fdiff.get("top_introduced_generalization_bugs") or [])[:10]:
            print(
                f"  NEW [z{item['zoom']} {item['detector']}/{item['subtype']}] "
                f"{item['corridor_name']} @ ({item['lat']:.5f}, {item['lon']:.5f}): {item['message']}"
            )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Whole-network QC audit tool for Colorado Bike Map.")
    parser.add_argument("--zooms", default="12,13,14,15", help="Comma-separated zoom levels to audit (default: 12,13,14,15)")
    parser.add_argument("--geojson", default=None, help="Optional pre-exported generalized GeoJSON path")
    parser.add_argument("--save-geojson", default=None, help="Optionally save exported generalized GeoJSON for reuse")
    parser.add_argument("--region", default=None, help="Region ID (default: unified front_range)")
    parser.add_argument("--pmtiles", default=DEFAULT_PMTILES_PATH, help="Compiled PMTiles path for Detector 10")
    parser.add_argument("--no-pmtiles", action="store_true", help="Skip compiled PMTiles sanity check")
    parser.add_argument("--include-routing", action="store_true", help="Enable Phase B routing graph & conflation detectors")
    parser.add_argument("--top-hotspots", type=int, default=30, help="Number of ranked hotspots to output (default: 30)")
    parser.add_argument("--cluster-radius-m", type=float, default=250.0, help="Spatial clustering radius in meters (default: 250)")
    parser.add_argument("--json", dest="json_path", default=None, help="Write JSON scorecard, hotspots & findings to path")
    parser.add_argument("--scorecard-only", action="store_true", help="Omit bulk findings list from --json output (compact baseline)")
    parser.add_argument("--html", dest="html_path", default=None, help="Write interactive MapLibre HTML gallery to path")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="Local map origin for HTML styles & deep links")
    parser.add_argument("--baseline", default=None, help="Baseline JSON report path for regression comparison")
    parser.add_argument("--fail-on-regression", action="store_true", help="Exit non-zero if any tracked count regresses above baseline")
    parser.add_argument("--tolerance", type=int, default=0, help="Allowed positive delta over baseline before failing (default: 0)")
    parser.add_argument("--max-coverage-drop-pct", type=float, default=2.0, help="Max allowed %% drop in overview visible km vs baseline (default: 2.0)")
    parser.add_argument("--max-featured-drop-pct", type=float, default=0.5, help="Max allowed %% drop in featured-route km vs baseline (default: 0.5)")
    parser.add_argument("--diff-findings", default=None, help="Previous full JSON report path for spatial resolved/introduced churn diff")
    parser.add_argument("--diff-radius-m", type=float, default=35.0, help="Spatial matching radius in meters for --diff-findings (default: 35)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    zooms = [int(z.strip()) for z in args.zooms.split(",") if z.strip()]
    geojson = _load_or_export_geojson(args)
    pmtiles_path = None if args.no_pmtiles else args.pmtiles

    routing_graph = None
    if args.include_routing:
        routing_graph = _load_routing_graph(args.region)

    baseline_report = None
    if args.baseline:
        with open(args.baseline, "r", encoding="utf-8") as handle:
            baseline_report = json.load(handle)

    diff_previous_report = None
    if args.diff_findings:
        with open(args.diff_findings, "r", encoding="utf-8") as handle:
            diff_previous_report = json.load(handle)

    report = run_network_qc_audit(
        geojson,
        zooms=zooms,
        pmtiles_path=pmtiles_path,
        routing_graph=routing_graph,
        top_hotspots=args.top_hotspots,
        cluster_radius_m=args.cluster_radius_m,
        baseline_report=baseline_report,
        tolerance=args.tolerance,
        max_coverage_drop_pct=args.max_coverage_drop_pct,
        max_featured_drop_pct=args.max_featured_drop_pct,
        diff_previous_report=diff_previous_report,
        diff_match_radius_m=args.diff_radius_m,
    )

    print_console_summary(report)

    if args.json_path:
        os.makedirs(os.path.dirname(os.path.abspath(args.json_path)), exist_ok=True)
        if args.scorecard_only:
            sc_clean = dict(report.get("scorecard") or {})
            pm_clean = dict(sc_clean.get("pmtiles_summary") or {})
            if pm_clean.get("path"):
                pm_clean["path"] = os.path.basename(str(pm_clean["path"]))
            sc_clean["pmtiles_summary"] = pm_clean
            out_payload = {
                "generated_at": report.get("generated_at"),
                "elapsed_seconds": report.get("elapsed_seconds"),
                "findings_count": report.get("findings_count"),
                "scorecard": sc_clean,
            }
            if "baseline_comparison" in report:
                out_payload["baseline_comparison"] = report["baseline_comparison"]
        else:
            out_payload = {k: v for k, v in report.items() if k != "findings"}
            # Keep full highlight geometries on ranked hotspots; keep bulk findings compact
            out_payload["findings"] = [
                {k: v for k, v in f.items() if k != "geometries"}
                for f in report.get("findings") or []
            ]
        with open(args.json_path, "w", encoding="utf-8") as handle:
            json.dump(out_payload, handle, indent=2)
        print(f"Wrote JSON scorecard report to {args.json_path}")

    if args.html_path:
        os.makedirs(os.path.dirname(os.path.abspath(args.html_path)), exist_ok=True)
        html_doc = generate_qc_html_report(report, api_base=args.api_base)
        with open(args.html_path, "w", encoding="utf-8") as handle:
            handle.write(html_doc)
        print(f"Wrote HTML hotspot gallery to {args.html_path}")

    if args.fail_on_regression:
        if baseline_report is None:
            print("ERROR: --fail-on-regression requires --baseline <path>", file=sys.stderr)
            return 2
        if args.include_routing and (baseline_report.get("scorecard") or {}).get("routing_summary") is None:
            print(
                "ERROR: --include-routing --fail-on-regression requires a baseline generated with --include-routing",
                file=sys.stderr,
            )
            return 2
        if not report["baseline_comparison"]["passed"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
