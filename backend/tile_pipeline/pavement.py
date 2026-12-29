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


def _is_sharrow_lane_candidate(feat: dict) -> bool:
    """True for z15+ two-way or single-side sharrows that should offset into their travel lane(s)."""
    props = feat.get("properties") or {}
    if props.get("divided_overview"):
        return False
    tip = feat.get("tippecanoe") or {}
    if tip.get("maxzoom") is not None and int(tip["maxzoom"]) < 15:
        return False
    if str(props.get("onroad_subtype") or "").strip().lower() != "sharrow":
        return False
    # One-way streets keep a single centered sharrow pointing along travel direction unless
    # explicitly constrained to one side.
    lane_side = str(props.get("lane_side") or "").strip().lower()
    if bool(props.get("is_oneway")) and lane_side not in ("left", "right"):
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
        if not (_is_curb_snap_candidate(feat) or _is_sharrow_lane_candidate(feat)):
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
    raw_wm = props.get("width_m")
    try:
        wm = float(raw_wm) if raw_wm is not None else 0.0
    except (TypeError, ValueError):
        wm = 0.0
    if subtype == "protected":
        inset_m = max(0.95, 0.5 * wm + 0.125) if wm > 0.0 else _PROTECTED_CURB_INSET_M
    else:
        inset_m = max(0.75, 0.5 * wm + 0.075) if wm > 0.0 else _LANE_CURB_INSET_M

    interior_off = float(props.get("interior_lane_offset_m") or 0.0)
    snapped: list[list[float]] = []
    for (px, py), (tx, ty), d_curb in zip(pts, tangents, curb_dists):
        nx = sign * ty
        ny = -sign * tx
        curb_off = max(_MIN_CENTERLINE_OFFSET_M, d_curb - inset_m)
        offset_m = min(max(_MIN_CENTERLINE_OFFSET_M, interior_off), curb_off) if interior_off > 0.0 else curb_off
        ox = px + nx * offset_m
        oy = py + ny * offset_m
        snapped.append([round(lon0 + ox / mx, 6), round(lat0 + oy / my, 6)])

    return snapped, used_pavement


def snap_polyline_to_travel_lane(
    coords: list[list[float]],
    props: dict,
    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]],
) -> tuple[list[list[float]], bool]:
    """Offset a directed sharrow polyline into the center of its right-hand travel lane."""
    if len(coords) < 2:
        return coords, False

    mid = coords[len(coords) // 2]
    lon0, lat0 = float(mid[0]), float(mid[1])
    mx, my = _meters_per_deg(lat0)

    pts, cum_lens = _resample_polyline_local(coords, lon0, lat0, mx, my)
    if len(pts) < 2:
        return coords, False
    tangents = _compute_vertex_tangents(pts)

    raw_hits: list[float | None] = []
    for (px, py), (tx, ty) in zip(pts, tangents):
        hit = _raycast_curb_distance(px, py, tx, ty, ty, -tx, lon0, lat0, mx, my, curb_grid)
        raw_hits.append(hit)

    fallback_m = _fallback_curb_distance_m(props)
    curb_dists, used_pavement = _smooth_curb_distances(raw_hits, cum_lens, fallback_m)

    snapped: list[list[float]] = []
    for (px, py), (tx, ty), d_curb in zip(pts, tangents, curb_dists):
        nx, ny = ty, -tx
        # Place sharrow near the middle of the travel lane (inside parking/curb, clear of centerline)
        offset_m = max(1.35, min(2.45, 0.45 * d_curb))
        ox = px + nx * offset_m
        oy = py + ny * offset_m
        snapped.append([round(lon0 + ox / mx, 6), round(lat0 + oy / my, 6)])

    return snapped, used_pavement


def _node_key(pt: list[float]) -> tuple[int, int]:
    """Quantize (lon, lat) to ~1 m grid key for matching shared OSM centerline endpoints."""
    return (int(round(float(pt[0]) * 1e5)), int(round(float(pt[1]) * 1e5)))


def _polyline_length_m(coords: list[list[float]]) -> float:
    if len(coords) < 2:
        return 0.0
    mx, my = _meters_per_deg(float(coords[len(coords) // 2][1]))
    total = 0.0
    for i in range(len(coords) - 1):
        total += math.hypot(
            (float(coords[i + 1][0]) - float(coords[i][0])) * mx,
            (float(coords[i + 1][1]) - float(coords[i][1])) * my,
        )
    return total


def _end_tangent_unit(coords: list[list[float]], at_start: bool) -> tuple[float, float] | None:
    if len(coords) < 2:
        return None
    mx, my = _meters_per_deg(float(coords[0 if at_start else -1][1]))
    if at_start:
        p0 = coords[0]
        for p1 in coords[1:]:
            dx = (float(p1[0]) - float(p0[0])) * mx
            dy = (float(p1[1]) - float(p0[1])) * my
            d = math.hypot(dx, dy)
            if d > 1e-3:
                return (dx / d, dy / d)
    else:
        p1 = coords[-1]
        for p0 in reversed(coords[:-1]):
            dx = (float(p1[0]) - float(p0[0])) * mx
            dy = (float(p1[1]) - float(p0[1])) * my
            d = math.hypot(dx, dy)
            if d > 1e-3:
                return (dx / d, dy / d)
    return None


def _chain_directed_curb_pieces(
    pieces: list[dict],
    *,
    min_cos: float = 0.65,
    max_chain_len_m: float = 1500.0,
) -> tuple[list[dict], int]:
    """Weld collinear head-to-tail directed curb pieces BEFORE ray-casting curbs.

    Eliminates stair-step curb offsets at mid-block intersections and at
    undivided <-> divided median splits where two segments share a centerline node.
    """
    n = len(pieces)
    if n <= 1:
        for pc in pieces:
            pc.setdefault("orig_start_key", _node_key(pc["coords"][0]))
            pc.setdefault("orig_end_key", _node_key(pc["coords"][-1]))
        return pieces, 0

    starts_at: dict[tuple[tuple, tuple[int, int]], list[int]] = defaultdict(list)
    ends_at: dict[tuple[tuple, tuple[int, int]], list[int]] = defaultdict(list)
    start_t: list[tuple[float, float] | None] = []
    end_t: list[tuple[float, float] | None] = []
    lengths: list[float] = []

    for idx, pc in enumerate(pieces):
        coords = pc["coords"]
        key = pc["chain_key"]
        starts_at[(key, _node_key(coords[0]))].append(idx)
        ends_at[(key, _node_key(coords[-1]))].append(idx)
        start_t.append(_end_tangent_unit(coords, at_start=True))
        end_t.append(_end_tangent_unit(coords, at_start=False))
        lengths.append(_polyline_length_m(coords))

    # Mutual best-alignment pairing at every shared node so 4-way intersections
    # chain straight-through without cross-linking perpendicular streets.
    best_next: dict[int, tuple[int, float]] = {}
    best_prev: dict[int, tuple[int, float]] = {}

    for (key, nkey), inc_list in ends_at.items():
        out_list = starts_at.get((key, nkey))
        if not out_list:
            continue
        for i in inc_list:
            ti = end_t[i]
            if ti is None:
                continue
            for j in out_list:
                if i == j:
                    continue
                # Avoid merging immediate U-turns back onto the exact same corridor
                if _node_key(pieces[i]["coords"][0]) == _node_key(pieces[j]["coords"][-1]):
                    continue
                tj = start_t[j]
                if tj is None:
                    continue
                dot = ti[0] * tj[0] + ti[1] * tj[1]
                if dot < min_cos:
                    continue
                if i not in best_next or dot > best_next[i][1]:
                    best_next[i] = (j, dot)
                if j not in best_prev or dot > best_prev[j][1]:
                    best_prev[j] = (i, dot)

    next_idx: dict[int, int] = {}
    has_prev: set[int] = set()
    for i, (j, _d) in best_next.items():
        if best_prev.get(j, (None, 0.0))[0] == i:
            next_idx[i] = j
            has_prev.add(j)

    used = [False] * n
    chained: list[dict] = []
    merges = 0

    for pass_cycles in (False, True):
        for i0 in range(n):
            if used[i0]:
                continue
            if not pass_cycles and i0 in has_prev:
                continue
            used[i0] = True
            group = [i0]
            total_len = lengths[i0]
            cur = i0
            while cur in next_idx:
                nxt = next_idx[cur]
                if used[nxt] or total_len + lengths[nxt] > max_chain_len_m:
                    break
                used[nxt] = True
                group.append(nxt)
                total_len += lengths[nxt]
                cur = nxt
                merges += 1

            merged_coords = list(pieces[group[0]]["coords"])
            for gi in group[1:]:
                merged_coords.extend(pieces[gi]["coords"][1:])

            # Keep metadata from the longest piece in the chain
            best_pc = max(group, key=lambda gi: lengths[gi])
            chained.append({
                "coords": merged_coords,
                "props": dict(pieces[best_pc]["props"]),
                "tip": dict(pieces[best_pc]["tip"]),
                "orig_minzoom": min(pieces[gi]["orig_minzoom"] for gi in group),
                "orig_start_key": _node_key(merged_coords[0]),
                "orig_end_key": _node_key(merged_coords[-1]),
                "chain_key": pieces[i0]["chain_key"],
            })

    return chained, merges


def _weld_shared_node_endpoints(snapped_records: list[dict], max_weld_m: float = 6.0) -> int:
    """Snap remaining curb-snapped endpoints that shared an original centerline node."""
    by_start: dict[tuple[str, str, tuple[int, int]], list[int]] = defaultdict(list)
    for idx, rec in enumerate(snapped_records):
        p = rec["feature"]["properties"]
        key = (str(p.get("route_category") or ""), str(p.get("onroad_subtype") or ""), rec["orig_start_key"])
        by_start[key].append(idx)

    welds = 0
    for idx, rec in enumerate(snapped_records):
        p = rec["feature"]["properties"]
        key = (str(p.get("route_category") or ""), str(p.get("onroad_subtype") or ""), rec["orig_end_key"])
        cands = by_start.get(key)
        if not cands:
            continue
        c_a = rec["feature"]["geometry"]["coordinates"]
        ta = _end_tangent_unit(c_a, at_start=False)
        if ta is None:
            continue
        mx, my = _meters_per_deg(float(c_a[-1][1]))
        best_j = None
        best_dist = max_weld_m + 1.0
        for j in cands:
            if j == idx:
                continue
            c_b = snapped_records[j]["feature"]["geometry"]["coordinates"]
            tb = _end_tangent_unit(c_b, at_start=True)
            if tb is None or (ta[0] * tb[0] + ta[1] * tb[1]) < 0.5:
                continue
            d = math.hypot(
                (float(c_b[0][0]) - float(c_a[-1][0])) * mx,
                (float(c_b[0][1]) - float(c_a[-1][1])) * my,
            )
            if 0.05 < d <= max_weld_m and d < best_dist:
                best_dist = d
                best_j = j
        if best_j is not None:
            c_b = snapped_records[best_j]["feature"]["geometry"]["coordinates"]
            mid = [
                round((float(c_a[-1][0]) + float(c_b[0][0])) * 0.5, 6),
                round((float(c_a[-1][1]) + float(c_b[0][1])) * 0.5, 6),
            ]
            c_a[-1] = mid
            c_b[0] = list(mid)
            welds += 1
    return welds


def _trim_t_intersection_overshoots(
    snapped_records: list[dict],
    *,
    max_overshoot_m: float = 20.0,
    min_remaining_m: float = 6.0,
    max_abs_dot: float = 0.75,
) -> int:
    """Trim dangling curb-snapped tips that overshoot past a transverse curb bike lane.

    For example, a side-street oneway carriageway ending at a divided arterial's
    centerline will otherwise poke ~8-12 m into the intersection past the arterial's
    near curb bike lane. Trimming at the exact crossing forms a crisp T-junction.
    """
    n = len(snapped_records)
    if n < 2:
        return 0

    # Index endpoints to identify which tips are dangling (no nearby continuation endpoint)
    ep_grid: dict[tuple[int, int], list[tuple[int, float, float]]] = defaultdict(list)
    seg_grid: dict[tuple[int, int], list[tuple[int, float, float, float, float]]] = defaultdict(list)

    for idx, rec in enumerate(snapped_records):
        coords = rec["feature"]["geometry"]["coordinates"]
        if len(coords) < 2:
            continue
        for ep in (coords[0], coords[-1]):
            ex, ey = float(ep[0]), float(ep[1])
            for cell in _grid_cells_for_bbox(ex, ey, ex, ey, _FINE_CELL_DEG):
                ep_grid[cell].append((idx, ex, ey))
        for k in range(len(coords) - 1):
            x1, y1 = float(coords[k][0]), float(coords[k][1])
            x2, y2 = float(coords[k + 1][0]), float(coords[k + 1][1])
            for cell in _grid_cells_for_bbox(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2), _FINE_CELL_DEG):
                seg_grid[cell].append((idx, x1, y1, x2, y2))

    def _is_dangling(idx: int, pt: list[float]) -> bool:
        ex, ey = float(pt[0]), float(pt[1])
        mx, my = _meters_per_deg(ey)
        for cell in _grid_cells_for_bbox(ex, ey, ex, ey, _FINE_CELL_DEG, pad_cells=1):
            for oidx, ox, oy in ep_grid.get(cell, ()):
                if oidx == idx:
                    continue
                if math.hypot((ox - ex) * mx, (oy - ey) * my) <= 3.5:
                    return False
        return True

    def _trim_tail(idx: int, coords: list[list[float]]) -> tuple[list[list[float]], bool]:
        total_len = _polyline_length_m(coords)
        if total_len < min_remaining_m + 2.0 or not _is_dangling(idx, coords[-1]):
            return coords, False

        lat0 = float(coords[-1][1])
        lon0 = float(coords[-1][0])
        mx, my = _meters_per_deg(lat0)

        # Walk backward from the dangling end up to max_overshoot_m
        walked = 0.0
        best_hit: tuple[float, int, list[float]] | None = None  # (dist_from_tip, seg_idx, hit_pt)

        for k in range(len(coords) - 2, -1, -1):
            p1 = coords[k]
            p2 = coords[k + 1]
            ax = (float(p1[0]) - lon0) * mx
            ay = (float(p1[1]) - lat0) * my
            bx = (float(p2[0]) - lon0) * mx
            by = (float(p2[1]) - lat0) * my
            sx, sy = bx - ax, by - ay
            slen = math.hypot(sx, sy)
            if slen < 1e-4:
                continue
            tx, ty = sx / slen, sy / slen

            min_lon = min(float(p1[0]), float(p2[0]))
            max_lon = max(float(p1[0]), float(p2[0]))
            min_lat = min(float(p1[1]), float(p2[1]))
            max_lat = max(float(p1[1]), float(p2[1]))
            seen = set()
            for cell in _grid_cells_for_bbox(min_lon, min_lat, max_lon, max_lat, _FINE_CELL_DEG):
                for item in seg_grid.get(cell, ()):
                    if item[0] == idx or item in seen:
                        continue
                    seen.add(item)
                    _oidx, ox1, oy1, ox2, oy2 = item
                    cx = (ox1 - lon0) * mx
                    cy = (oy1 - lat0) * my
                    dx = (ox2 - lon0) * mx
                    dy = (oy2 - lat0) * my
                    ux, uy = dx - cx, dy - cy
                    ulen = math.hypot(ux, uy)
                    if ulen < 1e-4:
                        continue
                    # Transverse crossing check
                    if abs((ux * tx + uy * ty) / ulen) > max_abs_dot:
                        continue
                    denom = sx * uy - sy * ux
                    if abs(denom) < 1e-6:
                        continue
                    rx, ry = cx - ax, cy - ay
                    t = (rx * uy - ry * ux) / denom
                    u = (rx * sy - ry * sx) / denom
                    if 0.0 <= t <= 1.0 and -0.02 <= u <= 1.02:
                        dist_from_tip = walked + (1.0 - t) * slen
                        if 0.4 <= dist_from_tip <= max_overshoot_m and (total_len - dist_from_tip) >= min_remaining_m:
                            hx = ax + t * sx
                            hy = ay + t * sy
                            hit_pt = [round(lon0 + hx / mx, 6), round(lat0 + hy / my, 6)]
                            # Prefer the crossing furthest back within max_overshoot_m?
                            # No: prefer the NEAREST crossing to the dangling tip so a road crossing
                            # both carriageways trims cleanly at the first curb it overshot past,
                            # wait — on a T-intersection, NB Spader starts south of EB Midway and
                            # crosses EB Midway once; nearest to tip IS EB Midway!
                            if best_hit is None or dist_from_tip < best_hit[0]:
                                best_hit = (dist_from_tip, k, hit_pt)

            walked += slen
            if walked > max_overshoot_m:
                break

        if best_hit is None:
            return coords, False
        _d, seg_k, hit_pt = best_hit
        trimmed = list(coords[: seg_k + 1])
        if trimmed[-1] != hit_pt:
            trimmed.append(hit_pt)
        return trimmed, True

    trims = 0
    for idx, rec in enumerate(snapped_records):
        coords = rec["feature"]["geometry"]["coordinates"]
        if len(coords) < 2:
            continue
        # Trim dangling tail
        coords, did_tail = _trim_tail(idx, coords)
        if did_tail:
            trims += 1
        # Trim dangling head by reversing, trimming tail, reversing back
        rev_coords, did_head = _trim_tail(idx, list(reversed(coords)))
        if did_head:
            coords = list(reversed(rev_coords))
            trims += 1
        rec["feature"]["geometry"]["coordinates"] = coords
    return trims


def _convex_hull_2d(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Andrew's monotone chain 2D convex hull returning CCW vertices."""
    uniq = sorted(set(pts))
    if len(uniq) <= 2:
        return uniq

    def _cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in uniq:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(uniq):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _build_aerial_intersection_throats(
    marking_features: list[dict] | None,
    *,
    expand_m: float = 1.4,
) -> list[dict]:
    """Build exact convex throat hulls (in local meters) from aerial crosswalk clusters."""
    if not marking_features:
        return []
    cw_pts_by_inter: dict[str, list[tuple[float, float]]] = defaultdict(list)
    cw_count_by_inter: dict[str, int] = defaultdict(int)
    has_bike_throat: set[str] = set()

    for feat in marking_features:
        props = feat.get("properties") or {}
        iid = str(props.get("intersection_id") or "").strip()
        if not iid or not props.get("aerial_source"):
            continue
        mk = str(props.get("mark_kind") or "").strip()
        if mk in ("bike_crosswalk", "bike_box", "protected_corner_bikeway"):
            has_bike_throat.add(iid)
        elif mk == "crosswalk":
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or []
            if geom.get("type") == "LineString" and len(coords) >= 2:
                cw_count_by_inter[iid] += 1
                cw_pts_by_inter[iid].append((float(coords[0][0]), float(coords[0][1])))
                cw_pts_by_inter[iid].append((float(coords[-1][0]), float(coords[-1][1])))

    throats: list[dict] = []
    for iid, raw_pts in cw_pts_by_inter.items():
        if cw_count_by_inter[iid] < 2 or len(raw_pts) < 4:
            continue
        lon0 = sum(p[0] for p in raw_pts) / len(raw_pts)
        lat0 = sum(p[1] for p in raw_pts) / len(raw_pts)
        mx, my = _meters_per_deg(lat0)
        local_pts = [((p[0] - lon0) * mx, (p[1] - lat0) * my) for p in raw_pts]
        hull = _convex_hull_2d(local_pts)
        if len(hull) < 3:
            continue
        # Precompute outward unit normals & half-plane constants (nx*x + ny*y <= d_out + expand_m)
        planes: list[tuple[float, float, float]] = []
        n_h = len(hull)
        max_r = 0.0
        for i in range(n_h):
            x0, y0 = hull[i]
            x1, y1 = hull[(i + 1) % n_h]
            max_r = max(max_r, math.hypot(x0, y0))
            ex, ey = x1 - x0, y1 - y0
            elen = math.hypot(ex, ey)
            if elen < 1e-6:
                continue
            # CCW hull -> outward normal is (ey, -ex) / elen
            nx, ny = ey / elen, -ex / elen
            d_out = nx * x0 + ny * y0 + expand_m
            planes.append((nx, ny, d_out))
        if len(planes) < 3:
            continue
        pad_lon = (max_r + expand_m + 3.0) / mx
        pad_lat = (max_r + expand_m + 3.0) / my
        throats.append({
            "id": iid,
            "lon0": lon0,
            "lat0": lat0,
            "mx": mx,
            "my": my,
            "planes": planes,
            "bbox": (lon0 - pad_lon, lat0 - pad_lat, lon0 + pad_lon, lat0 + pad_lat),
            "has_bike_throat": iid in has_bike_throat,
        })
    return throats


def _clip_line_outside_throat(coords: list[list[float]], throat: dict) -> list[list[list[float]]]:
    """Clip a WGS84 polyline outside one convex intersection throat hull (Cyrus-Beck)."""
    if len(coords) < 2:
        return [coords] if coords else []
    min_lon, min_lat, max_lon, max_lat = throat["bbox"]
    lons = [pt[0] for pt in coords]
    lats = [pt[1] for pt in coords]
    if max(lons) < min_lon or min(lons) > max_lon or max(lats) < min_lat or min(lats) > max_lat:
        return [coords]

    lon0, lat0, mx, my = throat["lon0"], throat["lat0"], throat["mx"], throat["my"]
    planes = throat["planes"]
    pieces: list[list[list[float]]] = []
    cur: list[list[float]] = []

    def _flush() -> None:
        nonlocal cur
        if len(cur) >= 2:
            # Drop tiny residual slivers (< 1.5 m)
            seg_len = sum(
                math.hypot((b[0] - a[0]) * mx, (b[1] - a[1]) * my)
                for a, b in zip(cur, cur[1:])
            )
            if seg_len >= 1.5:
                pieces.append(cur)
        cur = []

    def _append_pt(pt: list[float]) -> None:
        if not cur or abs(cur[-1][0] - pt[0]) > 1e-7 or abs(cur[-1][1] - pt[1]) > 1e-7:
            cur.append(pt)

    for p0, p1 in zip(coords, coords[1:]):
        ax, ay = (p0[0] - lon0) * mx, (p0[1] - lat0) * my
        bx, by = (p1[0] - lon0) * mx, (p1[1] - lat0) * my
        dx, dy = bx - ax, by - ay
        t0, t1 = 0.0, 1.0
        inside_any = True
        for nx, ny, d_out in planes:
            num = d_out - (nx * ax + ny * ay)
            den = nx * dx + ny * dy
            if abs(den) <= 1e-9:
                if num < 0.0:
                    inside_any = False
                    break
            else:
                t = num / den
                if den > 0.0:
                    t1 = min(t1, t)
                else:
                    t0 = max(t0, t)
                if t0 >= t1:
                    inside_any = False
                    break

        if not inside_any or t0 >= t1 - 1e-5:
            # Entire segment is outside the throat
            _append_pt(list(p0))
            _append_pt(list(p1))
            continue

        # Segment crosses or lies inside [t0, t1]
        if t0 > 1e-4:
            _append_pt(list(p0))
            mid_in = [round(p0[0] + (p1[0] - p0[0]) * t0, 6), round(p0[1] + (p1[1] - p0[1]) * t0, 6)]
            _append_pt(mid_in)
            _flush()
        else:
            _flush()

        if t1 < 1.0 - 1e-4:
            mid_out = [round(p0[0] + (p1[0] - p0[0]) * t1, 6), round(p0[1] + (p1[1] - p0[1]) * t1, 6)]
            _append_pt(mid_out)
            _append_pt(list(p1))

    _flush()
    return pieces


def _clip_line_outside_throats(
    coords: list[list[float]],
    throats: list[dict],
    *,
    require_bike_throat: bool = False,
) -> tuple[list[list[list[float]]], bool]:
    """Clip a WGS84 polyline outside all matching aerial intersection throats."""
    active: list[list[list[float]]] = [coords]
    did_clip = False
    for th in throats:
        if require_bike_throat and not th["has_bike_throat"]:
            continue
        next_active: list[list[list[float]]] = []
        for seg in active:
            clipped = _clip_line_outside_throat(seg, th)
            if len(clipped) != 1 or clipped[0] != seg:
                did_clip = True
            next_active.extend(clipped)
        active = next_active
        if not active:
            break
    return active, did_clip


def prepare_curb_snapped_bike_features(
    bike_features: list[dict],
    pavement_features: list[dict],
    *,
    marking_features: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    """Emit curb-snapped z15+ dedicated/protected bike lanes while keeping z8-z14 centerlines intact."""
    curb_grid = _build_curb_segment_index(pavement_features, bike_features)
    aerial_throats = _build_aerial_intersection_throats(marking_features)
    passthrough: list[dict] = []
    directed_pieces: list[dict] = []
    sharrow_pieces: list[dict] = []
    centered_sharrow_clips = 0

    for feat in bike_features:
        if _is_sharrow_lane_candidate(feat):
            props = feat.get("properties") or {}
            tip = dict(feat.get("tippecanoe") or {})
            orig_minzoom = int(tip.get("minzoom", 12))
            lane_side = str(props.get("lane_side") or "").strip().lower()
            lines = _extract_linestrings(feat["geometry"])
            if not lines:
                passthrough.append(feat)
                continue
            if orig_minzoom < 15:
                passthrough.append({
                    "type": "Feature",
                    "properties": dict(props),
                    "geometry": feat["geometry"],
                    "tippecanoe": {**tip, "minzoom": orig_minzoom, "maxzoom": 14},
                })
            s_chain_key = (
                "sharrow_lane",
                int(props.get("bike_tier") or 4),
            )
            emit_fwd = lane_side in ("right", "both", "center", "")
            emit_rev = lane_side in ("left", "both", "center", "")
            for line in lines:
                if emit_fwd:
                    sharrow_pieces.append({
                        "coords": [list(pt[:2]) for pt in line],
                        "props": dict(props),
                        "tip": dict(tip),
                        "orig_minzoom": orig_minzoom,
                        "chain_key": s_chain_key,
                    })
                if emit_rev:
                    sharrow_pieces.append({
                        "coords": [list(pt[:2]) for pt in reversed(line)],
                        "props": dict(props),
                        "tip": dict(tip),
                        "orig_minzoom": orig_minzoom,
                        "chain_key": s_chain_key,
                    })
            continue

        if not _is_curb_snap_candidate(feat):
            # Clip centered one-way z15+ sharrows outside aerial intersection throats AND clip
            # separate_cycleway protected lines cleanly outside aerial bike-crossing throats
            # (so contraflow lanes stop cleanly at the crosswalk edge and hand off to green crossrides).
            props = feat.get("properties") or {}
            tip = dict(feat.get("tippecanoe") or {})
            is_centered_sharrow = (
                str(props.get("onroad_subtype") or "").strip().lower() == "sharrow"
                and not props.get("divided_overview")
            )
            is_sep_cycleway = bool(props.get("separate_cycleway"))
            if (
                aerial_throats
                and (is_centered_sharrow or is_sep_cycleway)
                and (tip.get("maxzoom") is None or int(tip["maxzoom"]) >= 15)
            ):
                lines = _extract_linestrings(feat.get("geometry") or {})
                clipped_lines: list[list[list[float]]] = []
                any_clipped = False
                for ln in lines:
                    c_segs, did_c = _clip_line_outside_throats(
                        [list(pt[:2]) for pt in ln],
                        aerial_throats,
                        require_bike_throat=is_sep_cycleway,
                    )
                    if did_c:
                        any_clipped = True
                    clipped_lines.extend(c_segs)
                if any_clipped:
                    if is_centered_sharrow:
                        centered_sharrow_clips += 1
                    orig_minzoom = int(tip.get("minzoom", 12))
                    if orig_minzoom < 15:
                        passthrough.append({
                            "type": "Feature",
                            "properties": dict(props),
                            "geometry": feat["geometry"],
                            "tippecanoe": {**tip, "minzoom": orig_minzoom, "maxzoom": 14},
                        })
                    for c_seg in clipped_lines:
                        new_tip = {**tip, "minzoom": max(15, orig_minzoom)}
                        new_tip.pop("maxzoom", None)
                        passthrough.append({
                            "type": "Feature",
                            "properties": dict(props),
                            "geometry": {"type": "LineString", "coordinates": c_seg},
                            "tippecanoe": new_tip,
                        })
                    continue
            passthrough.append(feat)
            continue

        props = feat.get("properties") or {}
        tip = dict(feat.get("tippecanoe") or {})
        orig_minzoom = int(tip.get("minzoom", 10))
        lane_side = str(props.get("lane_side") or "").strip().lower()
        lines = _extract_linestrings(feat["geometry"])
        if not lines:
            passthrough.append(feat)
            continue

        # Keep z8-z14 overview centerline untouched when feature spans below z15
        if orig_minzoom < 15:
            passthrough.append({
                "type": "Feature",
                "properties": dict(props),
                "geometry": feat["geometry"],
                "tippecanoe": {**tip, "minzoom": orig_minzoom, "maxzoom": 14},
            })

        chain_key = (
            str(props.get("route_category") or ""),
            str(props.get("onroad_subtype") or ""),
            int(props.get("bike_tier") or 4),
            bool(props.get("interior_lane_offset_m")),
        )
        # Decompose into uniform right-hand directed curb edges so undivided ("both")
        # smoothly chains into divided oneway ("right") across median splits.
        for line in lines:
            if lane_side in ("right", "both"):
                directed_pieces.append({
                    "coords": [list(pt[:2]) for pt in line],
                    "props": dict(props),
                    "tip": dict(tip),
                    "orig_minzoom": orig_minzoom,
                    "chain_key": chain_key,
                })
            if lane_side in ("left", "both"):
                directed_pieces.append({
                    "coords": [list(pt[:2]) for pt in reversed(line)],
                    "props": dict(props),
                    "tip": dict(tip),
                    "orig_minzoom": orig_minzoom,
                    "chain_key": chain_key,
                })

    chained_pieces, pre_merges = _chain_directed_curb_pieces(directed_pieces)

    snapped_records: list[dict] = []
    from_pavement = 0
    from_fallback = 0
    for pc in chained_pieces:
        s_line, used_pave = snap_polyline_to_curb(pc["coords"], "right", pc["props"], curb_grid)
        if len(s_line) < 2:
            continue
        new_props = dict(pc["props"])
        new_props["lane_side"] = "right"
        new_props["curb_snapped"] = True
        new_tip = {**pc["tip"], "minzoom": max(15, int(pc["orig_minzoom"]))}
        new_tip.pop("maxzoom", None)
        snapped_records.append({
            "feature": {
                "type": "Feature",
                "properties": new_props,
                "geometry": {"type": "LineString", "coordinates": s_line},
                "tippecanoe": new_tip,
            },
            "orig_start_key": pc["orig_start_key"],
            "orig_end_key": pc["orig_end_key"],
        })
        if used_pave:
            from_pavement += 1
        else:
            from_fallback += 1

    post_welds = _weld_shared_node_endpoints(snapped_records)
    t_trims = _trim_t_intersection_overshoots(snapped_records)

    chained_sharrows, _sh_merges = _chain_directed_curb_pieces(sharrow_pieces)
    sharrow_records: list[dict] = []
    for pc in chained_sharrows:
        s_line, _used_pave = snap_polyline_to_travel_lane(pc["coords"], pc["props"], curb_grid)
        if len(s_line) < 2:
            continue
        new_props = dict(pc["props"])
        new_props["lane_side"] = "right"
        new_props["sharrow_lane"] = True
        new_tip = {**pc["tip"], "minzoom": max(15, int(pc["orig_minzoom"]))}
        new_tip.pop("maxzoom", None)
        sharrow_records.append({
            "feature": {
                "type": "Feature",
                "properties": new_props,
                "geometry": {"type": "LineString", "coordinates": s_line},
                "tippecanoe": new_tip,
            },
            "orig_start_key": pc["orig_start_key"],
            "orig_end_key": pc["orig_end_key"],
        })
    if sharrow_records:
        _weld_shared_node_endpoints(sharrow_records, max_weld_m=4.5)

    # Clip z15+ curb-snapped bike lanes cleanly outside aerial bike-crossing throats (so aerial
    # green bike crossrides carry cyclists cleanly through without floating cyan stubs) and clip
    # z15+ sharrow bands cleanly outside all aerial intersection throats.
    final_snapped: list[dict] = []
    throat_lane_clips = 0
    for rec in snapped_records:
        f = rec["feature"]
        if aerial_throats and str((f.get("properties") or {}).get("onroad_subtype") or "") in ("lane", "protected"):
            c_segs, did_c = _clip_line_outside_throats(
                f["geometry"]["coordinates"], aerial_throats, require_bike_throat=True
            )
            if did_c:
                throat_lane_clips += 1
                for c_seg in c_segs:
                    final_snapped.append({
                        **f,
                        "geometry": {"type": "LineString", "coordinates": c_seg},
                    })
                continue
        final_snapped.append(f)

    final_sharrows: list[dict] = []
    throat_sharrow_clips = centered_sharrow_clips
    for rec in sharrow_records:
        f = rec["feature"]
        if aerial_throats:
            c_segs, did_c = _clip_line_outside_throats(
                f["geometry"]["coordinates"], aerial_throats, require_bike_throat=False
            )
            if did_c:
                throat_sharrow_clips += 1
                for c_seg in c_segs:
                    final_sharrows.append({
                        **f,
                        "geometry": {"type": "LineString", "coordinates": c_seg},
                    })
                continue
        final_sharrows.append(f)

    out = passthrough + final_snapped + final_sharrows
    stats = {
        "curb_snapped_features": len(final_snapped),
        "curb_snapped_from_pavement": from_pavement,
        "curb_snapped_fallback": from_fallback,
        "curb_chains_merged": pre_merges,
        "curb_endpoints_welded": post_welds,
        "curb_t_overshoots_trimmed": t_trims,
        "sharrow_lane_features": len(final_sharrows),
        "aerial_throats_indexed": len(aerial_throats),
        "aerial_throat_lane_clips": throat_lane_clips,
        "aerial_throat_sharrow_clips": throat_sharrow_clips,
        "indexed_curb_cells": len(curb_grid),
    }
    return out, stats
