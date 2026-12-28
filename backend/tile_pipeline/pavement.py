"""High-zoom surveyed pavement polygons and curb-snapped on-road bike lanes.

Consumes DRCOG 2024 Regional Planimetrics Edge-of-Pavement polygons
(``backend/drcog_pavement_polygons.json``) to:

1. Prepare a compact ``road_pavement`` vector-tile layer (``z14-z15``) with
   real surveyed curb-to-curb road corridors, rounded intersections, turn-lane
   flares, and raised/landscaped medians.
2. Geometrically snap ``z15+`` dedicated/protected on-road bike lanes
   (``onroad_subtype in {"lane", "protected"}``) to ~0.85–1.05 m inside the
   real surveyed curb edge along the direction of travel, with intersection
   gap bridging and road-class fallback outside polygon coverage.

Pure Python stdlib (no Shapely dependency) so it runs identically on host,
Docker, and CI environments.
"""

from __future__ import annotations

from collections import defaultdict
import json
import math
import os
from statistics import median

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PAVEMENT_PATH = os.path.join(BACKEND_DIR, "drcog_pavement_polygons.json")
PAVEMENT_LAYER_NAME = "road_pavement"
PAVEMENT_MIN_ZOOM = 14
PAVEMENT_MAX_ZOOM = 15

# Grid resolution in degrees (~100 m coarse bike-lane filter, ~25 m curb lookup)
_COARSE_CELL_DEG = 0.0010
_FINE_CELL_DEG = 0.00025

# Curb ray-cast & smoothing constants (meters)
_RESAMPLE_STEP_M = 8.0
_MIN_CURB_HIT_M = 1.6
_MAX_CURB_HIT_M = 12.5
_PARALLEL_DOT_MIN = 0.45
_OUTLIER_ABOVE_MEDIAN_M = 3.0
_OUTLIER_BELOW_MEDIAN_M = 2.4
_MAX_TAPER_SLOPE = 0.28  # max lateral shift (m) per meter along road
_LANE_CURB_INSET_M = 0.85
_PROTECTED_CURB_INSET_M = 1.05
_MIN_CENTERLINE_OFFSET_M = 1.25


def _meters_per_deg(lat_deg: float) -> tuple[float, float]:
    return 111320.0 * math.cos(math.radians(lat_deg)), 110540.0


def _grid_cells_for_bbox(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    cell_deg: float,
    pad_cells: int = 0,
) -> list[tuple[int, int]]:
    gx0 = int(math.floor(min_lon / cell_deg)) - pad_cells
    gx1 = int(math.floor(max_lon / cell_deg)) + pad_cells
    gy0 = int(math.floor(min_lat / cell_deg)) - pad_cells
    gy1 = int(math.floor(max_lat / cell_deg)) + pad_cells
    return [(gx, gy) for gx in range(gx0, gx1 + 1) for gy in range(gy0, gy1 + 1)]


def _iter_polygon_rings(geom: dict):
    gtype = geom.get("type")
    coords = geom.get("coordinates") or []
    if gtype == "Polygon":
        for ring in coords:
            if isinstance(ring, list) and len(ring) >= 3:
                yield ring
    elif gtype == "MultiPolygon":
        for poly in coords:
            if not isinstance(poly, list):
                continue
            for ring in poly:
                if isinstance(ring, list) and len(ring) >= 3:
                    yield ring


def load_pavement_features(
    pavement_path: str | None = DEFAULT_PAVEMENT_PATH,
    *,
    min_zoom: int = PAVEMENT_MIN_ZOOM,
    max_zoom: int = PAVEMENT_MAX_ZOOM,
    layer_name: str = PAVEMENT_LAYER_NAME,
) -> list[dict]:
    """Load DRCOG pavement polygons and tag them for tippecanoe multi-layer output."""
    if not pavement_path or not os.path.isfile(pavement_path):
        return []
    with open(pavement_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    raw_features = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(raw_features, list):
        return []

    out: list[dict] = []
    for feat in raw_features:
        if not isinstance(feat, dict):
            continue
        geom = feat.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        props = feat.get("properties") or {}
        pave_kind = str(props.get("pave_kind") or "").strip().lower()
        if not pave_kind:
            raw_t = str(props.get("Type") or "").strip().lower()
            raw_s = str(props.get("Surface") or "").strip().lower()
            if raw_t == "median":
                pave_kind = "median" if raw_s == "paved" else "median_green"
            elif raw_t == "corridor":
                pave_kind = "corridor_unpaved" if raw_s == "unpaved" else "corridor"
            else:
                continue
        out.append({
            "type": "Feature",
            "properties": {"pave_kind": pave_kind},
            "geometry": geom,
            "tippecanoe": {
                "layer": layer_name,
                "minzoom": int(min_zoom),
                "maxzoom": int(max_zoom),
            },
        })
    return out


def _is_curb_snap_candidate(feat: dict) -> bool:
    props = feat.get("properties") or {}
    if props.get("divided_overview"):
        return False
    tip = feat.get("tippecanoe") or {}
    if tip.get("maxzoom") is not None and int(tip["maxzoom"]) < 15:
        return False
    subtype = str(props.get("onroad_subtype") or "").strip().lower()
    if subtype not in ("lane", "protected"):
        return False
    lane_side = str(props.get("lane_side") or "").strip().lower()
    if lane_side not in ("right", "left", "both"):
        return False
    geom = feat.get("geometry") or {}
    return geom.get("type") in ("LineString", "MultiLineString")


def _extract_linestrings(geom: dict) -> list[list[list[float]]]:
    gtype = geom.get("type")
    coords = geom.get("coordinates") or []
    if gtype == "LineString":
        return [coords] if len(coords) >= 2 else []
    if gtype == "MultiLineString":
        return [line for line in coords if isinstance(line, list) and len(line) >= 2]
    return []


def _build_curb_segment_index(
    pavement_features: list[dict],
    bike_features: list[dict],
) -> dict[tuple[int, int], list[tuple[float, float, float, float]]]:
    """Index only DRCOG Corridor curb segments near on-road bike-lane candidates."""
    if not pavement_features:
        return {}

    active_coarse: set[tuple[int, int]] = set()
    for feat in bike_features:
        if not _is_curb_snap_candidate(feat):
            continue
        for line in _extract_linestrings(feat["geometry"]):
            lons = [pt[0] for pt in line]
            lats = [pt[1] for pt in line]
            for cell in _grid_cells_for_bbox(
                min(lons), min(lats), max(lons), max(lats), _COARSE_CELL_DEG, pad_cells=1
            ):
                active_coarse.add(cell)

    if not active_coarse:
        return {}

    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    for feat in pavement_features:
        kind = (feat.get("properties") or {}).get("pave_kind")
        if kind not in ("corridor", "corridor_unpaved"):
            continue
        for ring in _iter_polygon_rings(feat["geometry"]):
            n = len(ring)
            for i in range(n - 1):
                p1 = ring[i]
                p2 = ring[i + 1]
                x1, y1 = float(p1[0]), float(p1[1])
                x2, y2 = float(p2[0]), float(p2[1])
                if x1 == x2 and y1 == y2:
                    continue
                min_x = x1 if x1 < x2 else x2
                max_x = x2 if x1 < x2 else x1
                min_y = y1 if y1 < y2 else y2
                max_y = y2 if y1 < y2 else y1
                # Coarse reject
                cx0 = int(math.floor(min_x / _COARSE_CELL_DEG))
                cx1 = int(math.floor(max_x / _COARSE_CELL_DEG))
                cy0 = int(math.floor(min_y / _COARSE_CELL_DEG))
                cy1 = int(math.floor(max_y / _COARSE_CELL_DEG))
                touches = False
                for cx in range(cx0, cx1 + 1):
                    for cy in range(cy0, cy1 + 1):
                        if (cx, cy) in active_coarse:
                            touches = True
                            break
                    if touches:
                        break
                if not touches:
                    continue
                seg = (x1, y1, x2, y2)
                for fcell in _grid_cells_for_bbox(min_x, min_y, max_x, max_y, _FINE_CELL_DEG):
                    curb_grid[fcell].append(seg)
    return curb_grid


def _resample_polyline_local(
    coords: list[list[float]],
    lon0: float,
    lat0: float,
    mx: float,
    my: float,
    step_m: float = _RESAMPLE_STEP_M,
) -> tuple[list[tuple[float, float]], list[float]]:
    """Convert (lon, lat) polyline to local meters (x, y) and subdivide long edges."""
    pts: list[tuple[float, float]] = []
    cum: list[float] = []
    total = 0.0
    prev = ((float(coords[0][0]) - lon0) * mx, (float(coords[0][1]) - lat0) * my)
    pts.append(prev)
    cum.append(0.0)
    for raw in coords[1:]:
        cur = ((float(raw[0]) - lon0) * mx, (float(raw[1]) - lat0) * my)
        dx = cur[0] - prev[0]
        dy = cur[1] - prev[1]
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-4:
            continue
        if seg_len > step_m * 1.25:
            steps = max(2, int(math.ceil(seg_len / step_m)))
            for k in range(1, steps):
                frac = k / steps
                pts.append((prev[0] + dx * frac, prev[1] + dy * frac))
                cum.append(total + seg_len * frac)
        total += seg_len
        pts.append(cur)
        cum.append(total)
        prev = cur
    return pts, cum


def _compute_vertex_tangents(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    n = len(pts)
    tangents: list[tuple[float, float]] = []
    for i in range(n):
        t_in = None
        t_out = None
        if i > 0:
            dx = pts[i][0] - pts[i - 1][0]
            dy = pts[i][1] - pts[i - 1][1]
            d = math.hypot(dx, dy)
            if d > 1e-6:
                t_in = (dx / d, dy / d)
        if i + 1 < n:
            dx = pts[i + 1][0] - pts[i][0]
            dy = pts[i + 1][1] - pts[i][1]
            d = math.hypot(dx, dy)
            if d > 1e-6:
                t_out = (dx / d, dy / d)
        if t_in and t_out:
            tx = t_in[0] + t_out[0]
            ty = t_in[1] + t_out[1]
            d = math.hypot(tx, ty)
            if d > 1e-6:
                tangents.append((tx / d, ty / d))
            else:
                tangents.append(t_out)
        elif t_out:
            tangents.append(t_out)
        elif t_in:
            tangents.append(t_in)
        else:
            tangents.append((1.0, 0.0))
    return tangents


def _raycast_curb_distance(
    px: float,
    py: float,
    tx: float,
    ty: float,
    nx: float,
    ny: float,
    lon0: float,
    lat0: float,
    mx: float,
    my: float,
    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]],
) -> float | None:
    """Cast ray P + t*N against nearby parallel curb segments and return nearest hit t (m)."""
    if not curb_grid:
        return None
    p_lon = lon0 + px / mx
    p_lat = lat0 + py / my
    e_lon = lon0 + (px + nx * _MAX_CURB_HIT_M) / mx
    e_lat = lat0 + (py + ny * _MAX_CURB_HIT_M) / my
    min_lon = min(p_lon, e_lon)
    max_lon = max(p_lon, e_lon)
    min_lat = min(p_lat, e_lat)
    max_lat = max(p_lat, e_lat)

    best_t: float | None = None
    seen_segs: set[tuple[float, float, float, float]] = set()
    for cell in _grid_cells_for_bbox(min_lon, min_lat, max_lon, max_lat, _FINE_CELL_DEG):
        bucket = curb_grid.get(cell)
        if not bucket:
            continue
        for seg in bucket:
            if seg in seen_segs:
                continue
            seen_segs.add(seg)
            ax = (seg[0] - lon0) * mx
            ay = (seg[1] - lat0) * my
            bx = (seg[2] - lon0) * mx
            by = (seg[3] - lat0) * my
            sx = bx - ax
            sy = by - ay
            slen = math.hypot(sx, sy)
            if slen < 1e-4:
                continue
            # Require curb roughly parallel to road tangent so cross-street edges don't snag
            if abs((sx * tx + sy * ty) / slen) < _PARALLEL_DOT_MIN:
                continue
            # Solve P + t*N = A + u*S
            denom = nx * sy - ny * sx
            if abs(denom) < 1e-6:
                continue
            rx = ax - px
            ry = ay - py
            t = (rx * sy - ry * sx) / denom
            if t < _MIN_CURB_HIT_M or t > _MAX_CURB_HIT_M:
                continue
            if best_t is not None and t >= best_t:
                continue
            u = (rx * ny - ry * nx) / denom
            if -0.02 <= u <= 1.02:
                best_t = t
    return best_t


def _fallback_curb_distance_m(props: dict) -> float:
    road_class = str(props.get("road_class") or "major").strip().lower()
    is_oneway = bool(props.get("is_oneway"))
    if road_class == "minor":
        return 3.3 if is_oneway else 4.0
    return 4.2 if is_oneway else 5.5


def _smooth_curb_distances(
    raw_hits: list[float | None],
    cum_lens: list[float],
    fallback_m: float,
) -> tuple[list[float], bool]:
    """Filter intersection spikes, fill gaps, and smooth curb distances smoothly."""
    valid = [d for d in raw_hits if d is not None]
    if not valid:
        return [fallback_m] * len(raw_hits), False

    med = float(median(valid))
    lo = max(_MIN_CURB_HIT_M, med - _OUTLIER_BELOW_MEDIAN_M)
    hi = min(_MAX_CURB_HIT_M, med + _OUTLIER_ABOVE_MEDIAN_M)
    cleaned: list[float | None] = [
        d if (d is not None and lo <= d <= hi) else None for d in raw_hits
    ]
    if not any(d is not None for d in cleaned):
        return [med] * len(raw_hits), True

    # Linear interpolation across intersection/driveway gaps
    n = len(cleaned)
    filled = [0.0] * n
    last_idx = -1
    for i in range(n):
        if cleaned[i] is not None:
            val = float(cleaned[i])
            if last_idx == -1:
                for k in range(0, i + 1):
                    filled[k] = val
            else:
                v0 = filled[last_idx]
                s0 = cum_lens[last_idx]
                s1 = cum_lens[i]
                span = max(1e-6, s1 - s0)
                for k in range(last_idx + 1, i + 1):
                    frac = (cum_lens[k] - s0) / span
                    filled[k] = v0 + (val - v0) * frac
            last_idx = i
    if last_idx < n - 1:
        tail = filled[last_idx]
        for k in range(last_idx + 1, n):
            filled[k] = tail

    # Rate-limit sudden lateral jumps (both forward and backward passes)
    for i in range(1, n):
        max_step = max(0.25, (cum_lens[i] - cum_lens[i - 1]) * _MAX_TAPER_SLOPE)
        delta = filled[i] - filled[i - 1]
        if delta > max_step:
            filled[i] = filled[i - 1] + max_step
        elif delta < -max_step:
            filled[i] = filled[i - 1] - max_step
    for i in range(n - 2, -1, -1):
        max_step = max(0.25, (cum_lens[i + 1] - cum_lens[i]) * _MAX_TAPER_SLOPE)
        delta = filled[i] - filled[i + 1]
        if delta > max_step:
            filled[i] = filled[i + 1] + max_step
        elif delta < -max_step:
            filled[i] = filled[i + 1] - max_step

    # Light 3-point smoothing
    if n >= 3:
        smoothed = list(filled)
        for i in range(1, n - 1):
            smoothed[i] = 0.25 * filled[i - 1] + 0.5 * filled[i] + 0.25 * filled[i + 1]
        filled = smoothed

    return filled, True


def snap_polyline_to_curb(
    coords: list[list[float]],
    side: str,
    props: dict,
    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]],
) -> tuple[list[list[float]], bool]:
    """Offset a directed polyline onto the right or left curb inside surveyed pavement."""
    if len(coords) < 2:
        return coords, False

    mid = coords[len(coords) // 2]
    lon0, lat0 = float(mid[0]), float(mid[1])
    mx, my = _meters_per_deg(lat0)

    pts, cum_lens = _resample_polyline_local(coords, lon0, lat0, mx, my)
    if len(pts) < 2:
        return coords, False
    tangents = _compute_vertex_tangents(pts)

    # Standard (East=+x, North=+y) outward normal:
    # Right of travel T=(tx,ty) is (ty, -tx); Left is (-ty, tx).
    sign = 1.0 if side == "right" else -1.0
    raw_hits: list[float | None] = []
    for (px, py), (tx, ty) in zip(pts, tangents):
        nx = sign * ty
        ny = -sign * tx
        hit = _raycast_curb_distance(px, py, tx, ty, nx, ny, lon0, lat0, mx, my, curb_grid)
        raw_hits.append(hit)

    fallback_m = _fallback_curb_distance_m(props)
    curb_dists, used_pavement = _smooth_curb_distances(raw_hits, cum_lens, fallback_m)

    subtype = str(props.get("onroad_subtype") or "").strip().lower()
    inset_m = _PROTECTED_CURB_INSET_M if subtype == "protected" else _LANE_CURB_INSET_M

    snapped: list[list[float]] = []
    for (px, py), (tx, ty), d_curb in zip(pts, tangents, curb_dists):
        nx = sign * ty
        ny = -sign * tx
        offset_m = max(_MIN_CENTERLINE_OFFSET_M, d_curb - inset_m)
        ox = px + nx * offset_m
        oy = py + ny * offset_m
        snapped.append([round(lon0 + ox / mx, 6), round(lat0 + oy / my, 6)])

    return snapped, used_pavement


def prepare_curb_snapped_bike_features(
    bike_features: list[dict],
    pavement_features: list[dict],
) -> tuple[list[dict], dict]:
    """Emit curb-snapped z15+ dedicated/protected bike lanes while keeping z8-z14 centerlines intact."""
    curb_grid = _build_curb_segment_index(pavement_features, bike_features)
    out: list[dict] = []
    stats = {
        "curb_snapped_features": 0,
        "curb_snapped_from_pavement": 0,
        "curb_snapped_fallback": 0,
        "indexed_curb_cells": len(curb_grid),
    }

    for feat in bike_features:
        if not _is_curb_snap_candidate(feat):
            out.append(feat)
            continue

        props = feat.get("properties") or {}
        tip = dict(feat.get("tippecanoe") or {})
        orig_minzoom = int(tip.get("minzoom", 10))
        lane_side = str(props.get("lane_side") or "").strip().lower()
        sides = ("right", "left") if lane_side == "both" else (lane_side,)
        lines = _extract_linestrings(feat["geometry"])
        if not lines:
            out.append(feat)
            continue

        # Keep z8-z14 overview centerline untouched when feature spans below z15
        if orig_minzoom < 15:
            ov_feat = {
                "type": "Feature",
                "properties": dict(props),
                "geometry": feat["geometry"],
                "tippecanoe": {**tip, "minzoom": orig_minzoom, "maxzoom": 14},
            }
            out.append(ov_feat)

        for side in sides:
            snapped_lines: list[list[list[float]]] = []
            any_pave = False
            for line in lines:
                s_line, used_pave = snap_polyline_to_curb(line, side, props, curb_grid)
                if len(s_line) >= 2:
                    snapped_lines.append(s_line)
                    any_pave = any_pave or used_pave
            if not snapped_lines:
                continue
            new_props = dict(props)
            new_props["lane_side"] = side
            new_props["curb_snapped"] = True
            new_tip = {**tip, "minzoom": max(15, orig_minzoom)}
            new_tip.pop("maxzoom", None)
            new_geom = (
                {"type": "LineString", "coordinates": snapped_lines[0]}
                if len(snapped_lines) == 1
                else {"type": "MultiLineString", "coordinates": snapped_lines}
            )
            out.append({
                "type": "Feature",
                "properties": new_props,
                "geometry": new_geom,
                "tippecanoe": new_tip,
            })
            stats["curb_snapped_features"] += 1
            if any_pave:
                stats["curb_snapped_from_pavement"] += 1
            else:
                stats["curb_snapped_fallback"] += 1

    return out, stats
