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
PAVEMENT_MIN_ZOOM = 15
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


def _is_centered_sharrow_candidate(feat: dict) -> bool:
    """True for z15+ centered one-way sharrows that keep centerline alignment with dynamic lane width."""
    props = feat.get("properties") or {}
    if props.get("divided_overview"):
        return False
    tip = feat.get("tippecanoe") or {}
    if tip.get("maxzoom") is not None and int(tip["maxzoom"]) < 15:
        return False
    if str(props.get("onroad_subtype") or "").strip().lower() != "sharrow":
        return False
    if _is_sharrow_lane_candidate(feat):
        return False
    geom = feat.get("geometry") or {}
    return geom.get("type") in ("LineString", "MultiLineString")


def _build_curb_segment_index(
    pavement_features: list[dict],
    bike_features: list[dict],
) -> dict[tuple[int, int], list[tuple]]:
    """Index only DRCOG Corridor curb segments near on-road bike-lane candidates.

    Strips exact shared internal seam edges between abutting corridor polygons and tags
    each segment with its source polygon index so ``_raycast_curb_distance`` also ignores
    vertex-subdivided internal polygon seams.
    """
    if not pavement_features:
        return {}

    active_coarse: set[tuple[int, int]] = set()
    for feat in bike_features:
        if not (
            _is_curb_snap_candidate(feat)
            or _is_sharrow_lane_candidate(feat)
            or _is_centered_sharrow_candidate(feat)
        ):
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

    raw_segs: list[tuple[float, float, float, float, int, tuple]] = []
    key_polys: dict[tuple, set[int]] = defaultdict(set)
    for poly_idx, feat in enumerate(pavement_features):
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
                k1 = (round(x1, 6), round(y1, 6))
                k2 = (round(x2, 6), round(y2, 6))
                canon = (k1, k2) if k1 <= k2 else (k2, k1)
                key_polys[canon].add(poly_idx)
                raw_segs.append((x1, y1, x2, y2, poly_idx, canon))

    curb_grid: dict[tuple[int, int], list[tuple]] = defaultdict(list)
    for x1, y1, x2, y2, poly_idx, canon in raw_segs:
        # Skip exact shared internal seam edges between 2+ abutting corridor polygons
        if len(key_polys[canon]) >= 2:
            continue
        min_x = x1 if x1 < x2 else x2
        max_x = x2 if x1 < x2 else x1
        min_y = y1 if y1 < y2 else y2
        max_y = y2 if y1 < y2 else y1
        seg = (x1, y1, x2, y2, poly_idx)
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
    curb_grid: dict[tuple[int, int], list[tuple]],
) -> float | None:
    """Cast ray P + t*N against nearby parallel curb segments and return nearest true curb hit t (m).

    Paired hits within 0.35 m originating from two different corridor polygons indicate an
    internal DRCOG tile-seam boundary (even when vertices are subdivided differently) and
    are cancelled so the ray continues to the real outer/median curb.
    """
    if not curb_grid:
        return None
    if hasattr(curb_grid, "raycast_curb_distance"):
        return curb_grid.raycast_curb_distance(px, py, tx, ty, nx, ny, lon0, lat0, mx, my)
    p_lon = lon0 + px / mx
    p_lat = lat0 + py / my
    e_lon = lon0 + (px + nx * _MAX_CURB_HIT_M) / mx
    e_lat = lat0 + (py + ny * _MAX_CURB_HIT_M) / my
    min_lon = min(p_lon, e_lon)
    max_lon = max(p_lon, e_lon)
    min_lat = min(p_lat, e_lat)
    max_lat = max(p_lat, e_lat)

    hits: list[tuple[float, int]] = []
    seen_segs: set[tuple] = set()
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
            poly_id = int(seg[4]) if len(seg) >= 5 else -1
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
            u = (rx * ny - ry * nx) / denom
            if -0.02 <= u <= 1.02:
                hits.append((t, poly_id))

    if not hits:
        return None
    hits.sort(key=lambda item: item[0])

    # Group hits within 0.35 m: a single polygon hit (even at a shared vertex) is a real curb,
    # whereas 2+ distinct polygons meeting at the same distance is an internal corridor seam.
    i = 0
    n_h = len(hits)
    while i < n_h:
        t0, pid0 = hits[i]
        pids = {pid0}
        j = i + 1
        while j < n_h and (hits[j][0] - t0) <= 0.35:
            pids.add(hits[j][1])
            j += 1
        # If multiple distinct known corridor polygons meet here, it's an internal seam -> skip!
        if len(pids) >= 2 and -1 not in pids:
            i = j
            continue
        return t0
    return None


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
    if hasattr(curb_grid, "raycast_side_batch"):
        raw_hits = curb_grid.raycast_side_batch(pts, tangents, sign, lon0, lat0, mx, my)
    else:
        raw_hits = []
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


_SHARROW_MIN_LANE_WIDTH_M = 2.15
_SHARROW_STD_LANE_WIDTH_M = 3.25
_SHARROW_MAX_LANE_WIDTH_M = 3.45
_SHARROW_CENTERLINE_INSET_M = 0.14
_SHARROW_DASH_INSET_M = 0.10
_SHARROW_CURB_GUTTER_M = 0.15
_SHARROW_PARKING_BAY_M = 2.35


def _build_lane_marking_index(
    marking_features: list[dict] | None,
) -> dict[tuple[int, int], list[tuple[float, float, float, float, str]]]:
    """Index parallel lane-line markings (center_yellow, lane_dash, lane_solid) in a fine grid."""
    grid: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] = defaultdict(list)
    if not marking_features:
        return grid
    for feat in marking_features:
        props = feat.get("properties") or {}
        mk = str(props.get("mark_kind") or "").strip()
        if mk not in ("center_yellow", "lane_dash", "lane_solid"):
            continue
        for ln in _extract_linestrings(feat.get("geometry") or {}):
            for a, b in zip(ln, ln[1:]):
                x1, y1 = float(a[0]), float(a[1])
                x2, y2 = float(b[0]), float(b[1])
                if x1 == x2 and y1 == y2:
                    continue
                seg = (x1, y1, x2, y2, mk)
                for cell in _grid_cells_for_bbox(
                    min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2), _FINE_CELL_DEG
                ):
                    grid[cell].append(seg)
    return grid


def _raycast_marking_offsets(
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
    marking_grid: dict[tuple[int, int], list[tuple[float, float, float, float, str]]],
    kinds: set[str],
    max_abs_m: float = 4.5,
) -> list[float]:
    """Return signed right-normal offsets ``s`` where parallel markings cross ``P + s*N``."""
    if not marking_grid:
        return []
    plon = lon0 + px / mx
    plat = lat0 + py / my
    hits: list[float] = []
    seen: set[tuple] = set()
    for cell in _grid_cells_for_bbox(plon, plat, plon, plat, _FINE_CELL_DEG, pad_cells=1):
        for seg in marking_grid.get(cell, ()):
            if seg[4] not in kinds or seg in seen:
                continue
            seen.add(seg)
            x1, y1, x2, y2, _mk = seg
            ax = (x1 - lon0) * mx
            ay = (y1 - lat0) * my
            bx = (x2 - lon0) * mx
            by = (y2 - lat0) * my
            sx = bx - ax
            sy = by - ay
            slen = math.hypot(sx, sy)
            if slen < 0.25:
                continue
            # Marking must run roughly parallel to travel tangent (within ~35 deg)
            if abs((sx * tx + sy * ty) / slen) < 0.80:
                continue
            # Intersect P + s*N = A + u*(B - A)
            denom = nx * sy - ny * sx
            if abs(denom) < 1e-6:
                continue
            rx = ax - px
            ry = ay - py
            s = (rx * sy - ry * sx) / denom
            u = (rx * ny - ry * nx) / denom
            if -0.02 <= u <= 1.02 and abs(s) <= max_abs_m:
                hits.append(s)
    return hits


def _smooth_optional_series(
    raw_vals: list[float | None],
    cum_lens: list[float],
    *,
    window_m: float = 20.0,
) -> list[float | None]:
    """Interpolate/carry-forward valid marking offsets across setback gaps and apply median smoothing."""
    n = len(raw_vals)
    valid_idx = [i for i, v in enumerate(raw_vals) if v is not None]
    if not valid_idx:
        return [None] * n
    filled: list[float] = [0.0] * n
    first_i = valid_idx[0]
    for i in range(first_i + 1):
        filled[i] = float(raw_vals[first_i])  # type: ignore[arg-type]
    for a, b in zip(valid_idx, valid_idx[1:]):
        va = float(raw_vals[a])  # type: ignore[arg-type]
        vb = float(raw_vals[b])  # type: ignore[arg-type]
        da = cum_lens[a]
        db = cum_lens[b]
        span = max(1e-6, db - da)
        for i in range(a, b + 1):
            frac = (cum_lens[i] - da) / span
            filled[i] = va + (vb - va) * frac
    last_i = valid_idx[-1]
    for i in range(last_i, n):
        filled[i] = float(raw_vals[last_i])  # type: ignore[arg-type]

    half_win = 0.5 * window_m
    smoothed: list[float | None] = []
    for i in range(n):
        ci = cum_lens[i]
        vals = [filled[j] for j in range(n) if abs(cum_lens[j] - ci) <= half_win]
        smoothed.append(float(median(vals)))
    return smoothed


def _lane_width_from_available_space(
    d_avail: float,
    *,
    has_parking: bool | None = None,
) -> float:
    """Compute active travel-lane width from available pavement width to curb (parking-aware)."""
    if has_parking is False:
        return max(_SHARROW_MIN_LANE_WIDTH_M, min(4.20, d_avail - _SHARROW_CURB_GUTTER_M))
    if d_avail <= 3.55:
        return max(_SHARROW_MIN_LANE_WIDTH_M, min(_SHARROW_MAX_LANE_WIDTH_M, d_avail - _SHARROW_CURB_GUTTER_M))
    if d_avail < 5.05:
        return max(_SHARROW_MIN_LANE_WIDTH_M, min(_SHARROW_STD_LANE_WIDTH_M, d_avail - _SHARROW_CURB_GUTTER_M))
    return max(2.75, min(_SHARROW_STD_LANE_WIDTH_M, d_avail - _SHARROW_PARKING_BAY_M))


def _travel_lane_width_and_offset(
    d_curb_r: float,
    *,
    inner_edge: float | None = None,
    outer_dash: float | None = None,
    has_parking: bool | None = None,
) -> tuple[float, float]:
    """Compute (lane_width_m, centerline_offset_m) honoring road markings & curb width."""
    inner = inner_edge if inner_edge is not None else _SHARROW_CENTERLINE_INSET_M
    max_w = 4.20 if has_parking is False else _SHARROW_MAX_LANE_WIDTH_M
    if outer_dash is not None and (outer_dash - inner) >= _SHARROW_MIN_LANE_WIDTH_M:
        outer = min(outer_dash, inner + max_w)
    else:
        d_avail = max(_SHARROW_MIN_LANE_WIDTH_M + _SHARROW_CURB_GUTTER_M, d_curb_r - inner)
        outer = inner + _lane_width_from_available_space(d_avail, has_parking=has_parking)
    lane_w = max(_SHARROW_MIN_LANE_WIDTH_M, min(max_w, outer - inner))
    center_off = inner + 0.5 * lane_w
    return lane_w, center_off


def snap_polyline_to_travel_lane(
    coords: list[list[float]],
    props: dict,
    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]],
    *,
    marking_grid: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] | None = None,
) -> tuple[list[list[float]], list[float], bool]:
    """Offset a directed sharrow polyline into the center of its right-hand travel lane
    while strictly honoring center_yellow centerlines and lane_dash/lane_solid dividers."""
    if len(coords) < 2:
        return coords, [0.5 * _SHARROW_STD_LANE_WIDTH_M] * len(coords), False

    mid = coords[len(coords) // 2]
    lon0, lat0 = float(mid[0]), float(mid[1])
    mx, my = _meters_per_deg(lat0)

    pts, cum_lens = _resample_polyline_local(coords, lon0, lat0, mx, my)
    if len(pts) < 2:
        return coords, [0.5 * _SHARROW_STD_LANE_WIDTH_M] * len(coords), False
    tangents = _compute_vertex_tangents(pts)

    if hasattr(curb_grid, "measure_curb_half_widths"):
        raw_r, raw_l = curb_grid.measure_curb_half_widths(pts, tangents, lon0, lat0, mx, my)
    else:
        raw_r = []
        raw_l = []
        for (px, py), (tx, ty) in zip(pts, tangents):
            raw_r.append(_raycast_curb_distance(px, py, tx, ty, ty, -tx, lon0, lat0, mx, my, curb_grid))
            raw_l.append(_raycast_curb_distance(px, py, tx, ty, -ty, tx, lon0, lat0, mx, my, curb_grid))

    fallback_m = _fallback_curb_distance_m(props)
    curb_r, used_pavement = _smooth_curb_distances(raw_r, cum_lens, fallback_m)
    curb_l, used_l = _smooth_curb_distances(raw_l, cum_lens, fallback_m)

    raw_inner: list[float | None] = []
    raw_outer_dash: list[float | None] = []
    if marking_grid:
        for (px, py), (tx, ty), d_r in zip(pts, tangents, curb_r):
            nx, ny = ty, -tx
            y_hits = [
                s for s in _raycast_marking_offsets(
                    px, py, tx, ty, nx, ny, lon0, lat0, mx, my, marking_grid, {"center_yellow"}, max_abs_m=4.2
                )
                if s <= d_r - 2.0
            ]
            inner_v: float | None = (max(y_hits) + _SHARROW_CENTERLINE_INSET_M) if y_hits else None
            raw_inner.append(inner_v)

            ref_inner = inner_v if inner_v is not None else _SHARROW_CENTERLINE_INSET_M
            d_hits = [
                s for s in _raycast_marking_offsets(
                    px, py, tx, ty, nx, ny, lon0, lat0, mx, my, marking_grid, {"lane_dash", "lane_solid"}, max_abs_m=6.5
                )
                if (ref_inner + 2.0) <= s <= min(d_r - 0.15, ref_inner + 4.2)
            ]
            raw_outer_dash.append((min(d_hits) - _SHARROW_DASH_INSET_M) if d_hits else None)

    smooth_inner = _smooth_optional_series(raw_inner, cum_lens, window_m=12.0) if marking_grid else [None] * len(pts)
    smooth_outer = _smooth_optional_series(raw_outer_dash, cum_lens, window_m=16.0) if marking_grid else [None] * len(pts)

    snapped: list[list[float]] = []
    half_widths: list[float] = []
    has_parking_r = props.get("has_parking_right")
    if not isinstance(has_parking_r, bool):
        has_parking_r = None
    for (px, py), (tx, ty), d_r, d_l, in_m, out_d in zip(pts, tangents, curb_r, curb_l, smooth_inner, smooth_outer):
        nx, ny = ty, -tx
        # On unmarked two-way streets where DRCOG pavement is asymmetric around the OSM way,
        # use the pavement midpoint as virtual centerline so opposing sharrows stay centered.
        if in_m is None and used_pavement and used_l:
            virt_center = max(-1.8, min(1.8, 0.5 * (d_r - d_l)))
            in_m = virt_center + _SHARROW_CENTERLINE_INSET_M
        lane_w, offset_m = _travel_lane_width_and_offset(
            d_r, inner_edge=in_m, outer_dash=out_d, has_parking=has_parking_r
        )
        ox = px + nx * offset_m
        oy = py + ny * offset_m
        snapped.append([round(lon0 + ox / mx, 6), round(lat0 + oy / my, 6)])
        half_widths.append(0.5 * lane_w)

    return snapped, half_widths, used_pavement


def _measure_centered_sharrow_ribbon(
    coords: list[list[float]],
    props: dict,
    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]],
    *,
    marking_grid: dict[tuple[int, int], list[tuple[float, float, float, float, str]]] | None = None,
) -> tuple[list[list[float]], list[float]]:
    """Position a one-way sharrow inside its exact travel lane, honoring lane_dash/lane_solid dividers."""
    if len(coords) < 2:
        return list(coords), [0.5 * _SHARROW_STD_LANE_WIDTH_M] * len(coords)

    mid = coords[len(coords) // 2]
    lon0, lat0 = float(mid[0]), float(mid[1])
    mx, my = _meters_per_deg(lat0)

    pts, cum_lens = _resample_polyline_local(coords, lon0, lat0, mx, my)
    if len(pts) < 2:
        return list(coords), [0.5 * _SHARROW_STD_LANE_WIDTH_M] * len(coords)
    tangents = _compute_vertex_tangents(pts)

    if hasattr(curb_grid, "measure_curb_half_widths"):
        raw_r, raw_l = curb_grid.measure_curb_half_widths(pts, tangents, lon0, lat0, mx, my)
    else:
        raw_r = []
        raw_l = []
        for (px, py), (tx, ty) in zip(pts, tangents):
            raw_r.append(_raycast_curb_distance(px, py, tx, ty, ty, -tx, lon0, lat0, mx, my, curb_grid))
            raw_l.append(_raycast_curb_distance(px, py, tx, ty, -ty, tx, lon0, lat0, mx, my, curb_grid))

    fallback_m = _fallback_curb_distance_m(props)
    curb_r, used_r = _smooth_curb_distances(raw_r, cum_lens, fallback_m)
    curb_l, used_l = _smooth_curb_distances(raw_l, cum_lens, fallback_m)

    # Check for parallel lane_dash / lane_solid dividers on multi-lane one-way streets (e.g. Spruce St).
    # Place sharrow cleanly inside the rightmost travel lane bounded on the left by the divider.
    raw_left_div: list[float | None] = []
    raw_right_div: list[float | None] = []
    if marking_grid:
        for (px, py), (tx, ty), d_r in zip(pts, tangents, curb_r):
            nx, ny = ty, -tx
            d_hits = sorted(
                s for s in _raycast_marking_offsets(
                    px, py, tx, ty, nx, ny, lon0, lat0, mx, my, marking_grid, {"lane_dash", "lane_solid"}, max_abs_m=4.5
                )
                if s <= d_r - 2.1
            )
            if d_hits:
                left_div = d_hits[-1]
                raw_left_div.append(left_div + _SHARROW_DASH_INSET_M)
                # Check if there is another divider even further right (rare on 3+ lane with parking divider)
                raw_right_div.append(None)
            else:
                raw_left_div.append(None)
                raw_right_div.append(None)

    smooth_left_div = _smooth_optional_series(raw_left_div, cum_lens, window_m=18.0) if marking_grid else [None] * len(pts)

    out_coords: list[list[float]] = []
    half_widths: list[float] = []
    has_parking_r = props.get("has_parking_right")
    if not isinstance(has_parking_r, bool):
        has_parking_r = None
    for (px, py), (tx, ty), d_l, d_r, left_edge in zip(pts, tangents, curb_l, curb_r, smooth_left_div):
        nx, ny = ty, -tx
        if left_edge is not None:
            lane_w, center_off = _travel_lane_width_and_offset(
                d_r, inner_edge=left_edge, has_parking=has_parking_r
            )
            ox = px + nx * center_off
            oy = py + ny * center_off
            out_coords.append([round(lon0 + ox / mx, 6), round(lat0 + oy / my, 6)])
            half_widths.append(0.5 * lane_w)
        else:
            total_w = d_l + d_r
            no_park_cap = 4.65 if has_parking_r is False else 4.30
            max_single_w = 4.20 if has_parking_r is False else _SHARROW_MAX_LANE_WIDTH_M
            if total_w <= no_park_cap:
                lane_w = max(_SHARROW_MIN_LANE_WIDTH_M, min(max_single_w, total_w - 2.0 * _SHARROW_CURB_GUTTER_M))
                shift = max(-1.2, min(1.2, 0.5 * (d_r - d_l))) if (used_r and used_l) else 0.0
            else:
                clear_half = min(max(1.05, d_l - _SHARROW_CURB_GUTTER_M), max(1.05, d_r - _SHARROW_CURB_GUTTER_M))
                lane_w = max(_SHARROW_MIN_LANE_WIDTH_M, min(_SHARROW_STD_LANE_WIDTH_M, 2.0 * clear_half))
                shift = 0.0
            ox = px + nx * shift
            oy = py + ny * shift
            out_coords.append([round(lon0 + ox / mx, 6), round(lat0 + oy / my, 6)])
            half_widths.append(0.5 * lane_w)

    return out_coords, half_widths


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


def _weld_group_for_record(rec: dict) -> tuple[str, str]:
    p = rec["feature"]["properties"]
    sub = str(p.get("onroad_subtype") or "").strip().lower()
    if sub in ("lane", "protected"):
        return ("bike_lane", "bike_lane")
    return (str(p.get("route_category") or ""), sub)


def _slice_trim_end(
    coords: list[list[float]],
    trim_m: float,
    from_end: bool = True,
) -> list[list[float]]:
    """Trim ``trim_m`` meters off the end (or start) of a WGS84 polyline."""
    if len(coords) < 2 or trim_m <= 0.0:
        return list(coords)
    pts = list(reversed(coords)) if from_end else list(coords)
    mx, my = _meters_per_deg(float(pts[0][1]))
    acc = 0.0
    out_pts: list[list[float]] = []
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        seg_len = math.hypot((b[0] - a[0]) * mx, (b[1] - a[1]) * my)
        if acc + seg_len >= trim_m:
            rem = max(0.0, trim_m - acc)
            frac = rem / seg_len if seg_len > 1e-6 else 0.0
            cut = [round(a[0] + (b[0] - a[0]) * frac, 6), round(a[1] + (b[1] - a[1]) * frac, 6)]
            out_pts = [cut] + pts[i + 1 :]
            break
        acc += seg_len
    if not out_pts:
        return list(coords)
    return list(reversed(out_pts)) if from_end else out_pts


def _weld_shared_node_endpoints(
    snapped_records: list[dict],
    max_weld_m: float = 6.5,
    *,
    smooth_taper: bool = True,
) -> int:
    """Snap/taper remaining curb-snapped endpoints that shared an original centerline node.

    Unifies ``lane`` and ``protected`` subtypes so blue↔purple transitions at a shared node
    connect seamlessly with a smooth cubic Hermite S-curve instead of leaving lateral gaps.
    """
    by_start: dict[tuple[str, str, tuple[int, int]], list[int]] = defaultdict(list)
    for idx, rec in enumerate(snapped_records):
        g0, g1 = _weld_group_for_record(rec)
        key = (g0, g1, rec["orig_start_key"])
        by_start[key].append(idx)

    welds = 0
    for idx, rec in enumerate(snapped_records):
        g0, g1 = _weld_group_for_record(rec)
        key = (g0, g1, rec["orig_end_key"])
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
            rec_b = snapped_records[best_j]
            c_b = rec_b["feature"]["geometry"]["coordinates"]
            mid = [
                round((float(c_a[-1][0]) + float(c_b[0][0])) * 0.5, 6),
                round((float(c_a[-1][1]) + float(c_b[0][1])) * 0.5, 6),
            ]
            can_taper = (
                smooth_taper
                and best_dist >= 0.35
                and "half_widths" not in rec
                and "half_widths" not in rec_b
            )
            if can_taper:
                tb = _end_tangent_unit(c_b, at_start=True) or ta
                la = _polyline_length_m(c_a)
                lb = _polyline_length_m(c_b)
                if la >= 4.0:
                    trim_a = min(max(6.0, best_dist * 1.8), la * 0.42)
                    tr_a = _slice_trim_end(c_a, trim_a, from_end=True)
                    if len(tr_a) >= 2:
                        curve_a = _hermite_s_curve(tr_a[-1], mid, ta, steps=8)
                        rec["feature"]["geometry"]["coordinates"] = tr_a[:-1] + curve_a
                    else:
                        c_a[-1] = mid
                else:
                    c_a[-1] = mid
                if lb >= 4.0:
                    trim_b = min(max(6.0, best_dist * 1.8), lb * 0.42)
                    tr_b = _slice_trim_end(c_b, trim_b, from_end=False)
                    if len(tr_b) >= 2:
                        curve_b = _hermite_s_curve(mid, tr_b[0], tb, steps=8)
                        rec_b["feature"]["geometry"]["coordinates"] = curve_b + tr_b[1:]
                    else:
                        c_b[0] = list(mid)
                else:
                    c_b[0] = list(mid)
            else:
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


def _build_convex_planes(
    raw_pts: list[tuple[float, float]],
    lon0: float,
    lat0: float,
    mx: float,
    my: float,
    expand_m: float,
) -> tuple[list[tuple[float, float, float]], float]:
    local_pts = [((p[0] - lon0) * mx, (p[1] - lat0) * my) for p in raw_pts]
    hull = _convex_hull_2d(local_pts)
    if len(hull) < 3:
        return [], 0.0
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
        nx, ny = ey / elen, -ex / elen
        d_out = nx * x0 + ny * y0 + expand_m
        planes.append((nx, ny, d_out))
    return planes, max_r


def _complete_l_intersection_corner(
    cw_segs: list[tuple[tuple[float, float], tuple[float, float]]],
) -> tuple[float, float] | None:
    """For an L-shaped 2-crosswalk T-intersection, return the missing opposite corner of the box.

    Without the 4th corner, the convex hull of two perpendicular crosswalks is a triangle whose
    diagonal cuts across the intersection, leaving the far-side bike lane unclipped inside the box.
    """
    if len(cw_segs) != 2:
        return None
    (a0, a1), (b0, b1) = cw_segs
    lon0 = 0.25 * (a0[0] + a1[0] + b0[0] + b1[0])
    lat0 = 0.25 * (a0[1] + a1[1] + b0[1] + b1[1])
    mx, my = _meters_per_deg(lat0)

    def _to_m(pt: tuple[float, float]) -> tuple[float, float]:
        return ((pt[0] - lon0) * mx, (pt[1] - lat0) * my)

    ax0, ay0 = _to_m(a0)
    ax1, ay1 = _to_m(a1)
    bx0, by0 = _to_m(b0)
    bx1, by1 = _to_m(b1)
    la = math.hypot(ax1 - ax0, ay1 - ay0)
    lb = math.hypot(bx1 - bx0, by1 - by0)
    if la < 4.0 or lb < 4.0:
        return None
    uax, uay = (ax1 - ax0) / la, (ay1 - ay0) / la
    ubx, uby = (bx1 - bx0) / lb, (by1 - by0) / lb
    if abs(uax * ubx + uay * uby) > 0.45:
        return None

    # Find nearest corner pair (shared corner of the L) and opposite far endpoints
    a_pts = ((ax0, ay0), (ax1, ay1))
    b_pts = ((bx0, by0), (bx1, by1))
    best_d = float("inf")
    best_ij = (0, 0)
    for i in (0, 1):
        for j in (0, 1):
            d = math.hypot(a_pts[i][0] - b_pts[j][0], a_pts[i][1] - b_pts[j][1])
            if d < best_d:
                best_d = d
                best_ij = (i, j)
    if best_d > 18.0:
        return None

    a_far = a_pts[1 - best_ij[0]]
    b_far = b_pts[1 - best_ij[1]]
    det = uax * uby - uay * ubx
    if abs(det) < 0.5:
        return None
    dx = b_far[0] - a_far[0]
    dy = b_far[1] - a_far[1]
    t = (uax * dy - uay * dx) / det
    cx = a_far[0] + t * ubx
    cy = a_far[1] + t * uby
    if math.hypot(cx, cy) > 45.0:
        return None
    return (lon0 + cx / mx, lat0 + cy / my)


def _build_aerial_intersection_throats(
    marking_features: list[dict] | None,
    *,
    expand_m: float = 1.9,
    sharrow_stop_bar_expand_m: float = 0.85,
) -> list[dict]:
    """Build exact convex throat hulls (in local meters) from aerial crosswalk & stop-bar clusters."""
    if not marking_features:
        return []
    cw_pts_by_inter: dict[str, list[tuple[float, float]]] = defaultdict(list)
    cw_segs_by_inter: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = defaultdict(list)
    cw_max_width_by_inter: dict[str, float] = defaultdict(lambda: 2.8)
    sb_pts_by_inter: dict[str, list[tuple[float, float]]] = defaultdict(list)
    cw_count_by_inter: dict[str, int] = defaultdict(int)
    has_bike_throat: set[str] = set()

    raw_osm_cws: list[dict] = []

    for feat in marking_features:
        props = feat.get("properties") or {}
        mk = str(props.get("mark_kind") or "").strip()
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        iid = str(props.get("intersection_id") or "").strip()
        if not iid or not props.get("aerial_source"):
            if mk == "crosswalk" and geom.get("type") == "LineString" and len(coords) >= 2:
                p0 = (float(coords[0][0]), float(coords[0][1]))
                p1 = (float(coords[-1][0]), float(coords[-1][1]))
                mx, my = _meters_per_deg(0.5 * (p0[1] + p1[1]))
                dx_m = (p1[0] - p0[0]) * mx
                dy_m = (p1[1] - p0[1]) * my
                length_m = math.hypot(dx_m, dy_m)
                if length_m >= 2.0:
                    try:
                        cw_w = float(props.get("width_m") or 2.5)
                    except (TypeError, ValueError):
                        cw_w = 2.5
                    raw_osm_cws.append({
                        "p0": p0,
                        "p1": p1,
                        "mid": [0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])],
                        "ux": dx_m / length_m,
                        "uy": dy_m / length_m,
                        "len_m": length_m,
                        "width_m": cw_w,
                    })
            continue
        if mk in ("bike_crosswalk", "bike_box", "protected_corner_bikeway"):
            has_bike_throat.add(iid)
        elif mk == "crosswalk" and geom.get("type") == "LineString" and len(coords) >= 2:
            cw_count_by_inter[iid] += 1
            c0 = (float(coords[0][0]), float(coords[0][1]))
            c1 = (float(coords[-1][0]), float(coords[-1][1]))
            cw_pts_by_inter[iid].append(c0)
            cw_pts_by_inter[iid].append(c1)
            cw_segs_by_inter[iid].append((c0, c1))
            try:
                cw_w = float(props.get("width_m") or 2.8)
                if cw_w > cw_max_width_by_inter[iid]:
                    cw_max_width_by_inter[iid] = cw_w
            except (TypeError, ValueError):
                pass
        elif mk == "stop_bar" and geom.get("type") == "LineString" and len(coords) >= 2:
            sb_pts_by_inter[iid].append((float(coords[0][0]), float(coords[0][1])))
            sb_pts_by_inter[iid].append((float(coords[-1][0]), float(coords[-1][1])))

    throats: list[dict] = []
    for iid, raw_pts in cw_pts_by_inter.items():
        if cw_count_by_inter[iid] < 2 or len(raw_pts) < 4:
            continue
        hull_pts = list(raw_pts)
        if cw_count_by_inter[iid] == 2:
            l_corner = _complete_l_intersection_corner(cw_segs_by_inter[iid])
            if l_corner is not None:
                hull_pts.append(l_corner)
        lon0 = sum(p[0] for p in hull_pts) / len(hull_pts)
        lat0 = sum(p[1] for p in hull_pts) / len(hull_pts)
        mx, my = _meters_per_deg(lat0)
        # Expand past the full half-width of the widest zebra crosswalk (+0.35 m gap)
        # so dedicated bike lanes & contraflows stop cleanly BEFORE the white crosswalk bars.
        eff_expand = max(expand_m, 0.5 * cw_max_width_by_inter[iid] + 0.35)
        planes, max_r = _build_convex_planes(hull_pts, lon0, lat0, mx, my, eff_expand)
        if len(planes) < 3:
            continue
        # Sharrow throat hull includes aerial stop_bar endpoints so incoming sharrows stop cleanly
        # behind white stop bars while outgoing legs still stop cleanly outside crosswalk bars.
        sb_pts = sb_pts_by_inter.get(iid) or []
        if sb_pts:
            # Build union-style outer hull: stop bars get +0.85m clearance; crosswalks get full eff_expand
            sh_planes, sh_r = _build_convex_planes(hull_pts + sb_pts, lon0, lat0, mx, my, max(sharrow_stop_bar_expand_m, 0.5 * cw_max_width_by_inter[iid] + 0.20))
            if len(sh_planes) < 3:
                sh_planes, sh_r = planes, max_r
        else:
            sh_planes, sh_r = planes, max_r
        max_any_r = max(max_r, sh_r)
        pad_lon = (max_any_r + eff_expand + 3.0) / mx
        pad_lat = (max_any_r + eff_expand + 3.0) / my
        throats.append({
            "id": iid,
            "lon0": lon0,
            "lat0": lat0,
            "mx": mx,
            "my": my,
            "planes": planes,
            "sharrow_planes": sh_planes,
            "bbox": (lon0 - pad_lon, lat0 - pad_lat, lon0 + pad_lon, lat0 + pad_lat),
            "has_bike_throat": iid in has_bike_throat,
        })

    # Merge collinear split OSM crosswalk halves (e.g. crosswalks split at a road centerline
    # node into two 5-7.9 m ways) so their full span enters throat clustering, while also
    # preserving short slip-lane crosswalks (4.5-8 m) to attach onto adjacent major clusters.
    osm_cws: list[dict] = []
    short_osm_cws: list[dict] = []
    if raw_osm_cws:
        merged_cws = [dict(cw) for cw in raw_osm_cws]
        ep_cell_deg = 0.00015  # ~16 m
        changed = True
        while changed:
            changed = False
            ep_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
            for idx, cw in enumerate(merged_cws):
                if cw is None:
                    continue
                for pt in (cw["p0"], cw["p1"]):
                    ep_grid[(int(math.floor(pt[0] / ep_cell_deg)), int(math.floor(pt[1] / ep_cell_deg)))].append(idx)
            for i in range(len(merged_cws)):
                ca = merged_cws[i]
                if ca is None:
                    continue
                mx_a, my_a = _meters_per_deg(ca["mid"][1])
                cands_j: set[int] = set()
                for pt in (ca["p0"], ca["p1"]):
                    cx = int(math.floor(pt[0] / ep_cell_deg))
                    cy = int(math.floor(pt[1] / ep_cell_deg))
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            for nb in ep_grid.get((cx + dx, cy + dy), ()):
                                if nb > i and merged_cws[nb] is not None:
                                    cands_j.add(nb)
                best_merge = None
                for j in cands_j:
                    cb = merged_cws[j]
                    if cb is None:
                        continue
                    if abs(ca["ux"] * cb["ux"] + ca["uy"] * cb["uy"]) < 0.85:
                        continue
                    # Check all 4 endpoint-pairings to find a shared vertex within 1.5 m
                    # where the outer endpoints extend head-to-tail (combined span > max individual)
                    for pa_shared, pa_far in ((ca["p0"], ca["p1"]), (ca["p1"], ca["p0"])):
                        for pb_shared, pb_far in ((cb["p0"], cb["p1"]), (cb["p1"], cb["p0"])):
                            d_sh = math.hypot((pa_shared[0] - pb_shared[0]) * mx_a, (pa_shared[1] - pb_shared[1]) * my_a)
                            if d_sh > 1.5:
                                continue
                            ndx = (pb_far[0] - pa_far[0]) * mx_a
                            ndy = (pb_far[1] - pa_far[1]) * my_a
                            nlen = math.hypot(ndx, ndy)
                            if nlen >= max(ca["len_m"], cb["len_m"]) + 1.0 and nlen <= 48.0:
                                if best_merge is None or d_sh < best_merge[0]:
                                    best_merge = (d_sh, j, pa_far, pb_far, ndx / nlen, ndy / nlen, nlen)
                if best_merge is not None:
                    _dsh, j, np0, np1, nux, nuy, nlen = best_merge
                    cb = merged_cws[j]
                    merged_cws[i] = {
                        "p0": np0,
                        "p1": np1,
                        "mid": [0.5 * (np0[0] + np1[0]), 0.5 * (np0[1] + np1[1])],
                        "ux": nux,
                        "uy": nuy,
                        "len_m": nlen,
                        "width_m": max(ca["width_m"], cb["width_m"]),
                    }
                    merged_cws[j] = None
                    changed = True

        for cw in merged_cws:
            if cw is None:
                continue
            if cw["len_m"] >= 8.0:
                osm_cws.append(cw)
            elif cw["len_m"] >= 4.5:
                short_osm_cws.append(cw)

    # Also cluster major non-aerial (OSM) crosswalks into intersection throat hulls
    # (e.g. SH 7 & Sheridan Pkwy, N Broadway & Blake St) when >=2 angled crosswalks (>=8 m,
    # with >=1 leg >=12 m) meet within 18 m endpoint-to-endpoint outside existing aerial throats.
    if osm_cws:
        cand_osm = [cw for cw in osm_cws if not _point_in_any_throat(cw["mid"], throats)]
        cand_short = [cw for cw in short_osm_cws if not _point_in_any_throat(cw["mid"], throats)]
        short_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        if cand_short:
            scell = 0.0005
            for s_idx, scw in enumerate(cand_short):
                for pt in (scw["p0"], scw["p1"]):
                    short_grid[(int(math.floor(pt[0] / scell)), int(math.floor(pt[1] / scell)))].append(s_idx)
        if len(cand_osm) >= 2:
            cell_deg = 0.0005  # ~55 m
            grid: dict[tuple[int, int], list[int]] = defaultdict(list)
            for idx, cw in enumerate(cand_osm):
                for pt in (cw["p0"], cw["p1"]):
                    grid[(int(math.floor(pt[0] / cell_deg)), int(math.floor(pt[1] / cell_deg)))].append(idx)

            visited = [False] * len(cand_osm)
            osm_cluster_idx = 0
            for start_i in range(len(cand_osm)):
                if visited[start_i]:
                    continue
                visited[start_i] = True
                cluster = [start_i]
                queue = [start_i]
                seed_mid = cand_osm[start_i]["mid"]
                mx_seed, my_seed = _meters_per_deg(seed_mid[1])
                while queue:
                    cur_i = queue.pop()
                    cw_a = cand_osm[cur_i]
                    mx_a, my_a = _meters_per_deg(cw_a["mid"][1])
                    seen_cands: set[int] = set()
                    for pt in (cw_a["p0"], cw_a["p1"]):
                        cx = int(math.floor(pt[0] / cell_deg))
                        cy = int(math.floor(pt[1] / cell_deg))
                        for dx in (-1, 0, 1):
                            for dy in (-1, 0, 1):
                                for nb in grid.get((cx + dx, cy + dy), ()):
                                    if not visited[nb]:
                                        seen_cands.add(nb)
                    for nb in seen_cands:
                        cw_b = cand_osm[nb]
                        # Bound cluster radius around seed so adjacent intersections cannot chain-merge
                        if math.hypot(
                            (cw_b["mid"][0] - seed_mid[0]) * mx_seed,
                            (cw_b["mid"][1] - seed_mid[1]) * my_seed,
                        ) > 42.0:
                            continue
                        min_ep_d = min(
                            math.hypot((pa[0] - pb[0]) * mx_a, (pa[1] - pb[1]) * my_a)
                            for pa in (cw_a["p0"], cw_a["p1"])
                            for pb in (cw_b["p0"], cw_b["p1"])
                        )
                        if min_ep_d <= 18.0:
                            visited[nb] = True
                            cluster.append(nb)
                            queue.append(nb)

                if len(cluster) < 2:
                    continue
                if max(cand_osm[k]["len_m"] for k in cluster) < 12.0:
                    continue
                has_angled_pair = False
                for a_pos in range(len(cluster)):
                    ca = cand_osm[cluster[a_pos]]
                    for b_pos in range(a_pos + 1, len(cluster)):
                        cb = cand_osm[cluster[b_pos]]
                        if abs(ca["ux"] * cb["ux"] + ca["uy"] * cb["uy"]) <= 0.70:
                            has_angled_pair = True
                            break
                    if has_angled_pair:
                        break
                if not has_angled_pair:
                    continue
                raw_pts = []
                max_cw_w = 2.5
                for k in cluster:
                    cw = cand_osm[k]
                    raw_pts.append(cw["p0"])
                    raw_pts.append(cw["p1"])
                    if cw["width_m"] > max_cw_w:
                        max_cw_w = cw["width_m"]
                # Attach adjacent channelized slip-lane crosswalks (4.5-8 m) within 12 m
                # of any cluster crosswalk endpoint so porkchop-island approaches clip cleanly.
                if cand_short:
                    cluster_eps = [pt for k in cluster for pt in (cand_osm[k]["p0"], cand_osm[k]["p1"])]
                    seen_s: set[int] = set()
                    for pt in cluster_eps:
                        cx_s = int(math.floor(pt[0] / 0.0005))
                        cy_s = int(math.floor(pt[1] / 0.0005))
                        for dx in (-1, 0, 1):
                            for dy in (-1, 0, 1):
                                for s_idx in short_grid.get((cx_s + dx, cy_s + dy), ()):
                                    if s_idx in seen_s:
                                        continue
                                    seen_s.add(s_idx)
                                    scw = cand_short[s_idx]
                                    if math.hypot(
                                        (scw["mid"][0] - seed_mid[0]) * mx_seed,
                                        (scw["mid"][1] - seed_mid[1]) * my_seed,
                                    ) > 42.0:
                                        continue
                                    min_sd = min(
                                        math.hypot((pa[0] - pb[0]) * mx_seed, (pa[1] - pb[1]) * my_seed)
                                        for pa in cluster_eps
                                        for pb in (scw["p0"], scw["p1"])
                                    )
                                    if min_sd <= 12.0:
                                        raw_pts.append(scw["p0"])
                                        raw_pts.append(scw["p1"])
                                        if scw["width_m"] > max_cw_w:
                                            max_cw_w = scw["width_m"]
                if len(cluster) == 2:
                    l_corner = _complete_l_intersection_corner(
                        [(cand_osm[cluster[0]]["p0"], cand_osm[cluster[0]]["p1"]),
                         (cand_osm[cluster[1]]["p0"], cand_osm[cluster[1]]["p1"])]
                    )
                    if l_corner is not None:
                        raw_pts.append(l_corner)
                lon0 = sum(p[0] for p in raw_pts) / len(raw_pts)
                lat0 = sum(p[1] for p in raw_pts) / len(raw_pts)
                mx, my = _meters_per_deg(lat0)
                eff_expand = max(expand_m, 0.5 * max_cw_w + 0.35)
                planes, max_r = _build_convex_planes(raw_pts, lon0, lat0, mx, my, eff_expand)
                if len(planes) < 3 or max_r > 55.0:
                    continue
                pad_lon = (max_r + eff_expand + 3.0) / mx
                pad_lat = (max_r + eff_expand + 3.0) / my
                osm_cluster_idx += 1
                throats.append({
                    "id": f"osm_crosswalk_throat_{osm_cluster_idx}",
                    "lon0": lon0,
                    "lat0": lat0,
                    "mx": mx,
                    "my": my,
                    "planes": planes,
                    "sharrow_planes": planes,
                    "bbox": (lon0 - pad_lon, lat0 - pad_lat, lon0 + pad_lon, lat0 + pad_lat),
                    "has_bike_throat": False,
                })

    return _ThroatIndex(throats)


def _clip_line_outside_throat(
    coords: list[list[float]],
    throat: dict,
    *,
    planes_key: str = "planes",
) -> list[list[list[float]]]:
    """Clip a WGS84 polyline outside one convex intersection throat hull (Cyrus-Beck)."""
    if len(coords) < 2:
        return [coords] if coords else []
    min_lon, min_lat, max_lon, max_lat = throat["bbox"]
    lons = [pt[0] for pt in coords]
    lats = [pt[1] for pt in coords]
    if max(lons) < min_lon or min(lons) > max_lon or max(lats) < min_lat or min(lats) > max_lat:
        return [coords]

    lon0, lat0, mx, my = throat["lon0"], throat["lat0"], throat["mx"], throat["my"]
    planes = throat[planes_key]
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


def _point_in_throat(
    pt: list[float],
    throat: dict,
    *,
    planes_key: str = "planes",
) -> bool:
    """Return True if a WGS84 point lies inside a convex aerial intersection throat hull."""
    min_lon, min_lat, max_lon, max_lat = throat["bbox"]
    lon, lat = float(pt[0]), float(pt[1])
    if lon < min_lon or lon > max_lon or lat < min_lat or lat > max_lat:
        return False
    x = (lon - throat["lon0"]) * throat["mx"]
    y = (lat - throat["lat0"]) * throat["my"]
    for nx, ny, d_out in throat[planes_key]:
        if nx * x + ny * y > d_out:
            return False
    return True


class _ThroatIndex(list):
    """List of throat dicts with an O(1) spatial grid index for fast bbox/point queries."""

    def __init__(self, items: list[dict], cell_deg: float = 0.002):
        super().__init__(items)
        self._cell_deg = cell_deg
        grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        for idx, th in enumerate(items):
            min_lon, min_lat, max_lon, max_lat = th["bbox"]
            for cell in _grid_cells_for_bbox(min_lon, min_lat, max_lon, max_lat, cell_deg):
                grid[cell].append(idx)
        self._grid = grid

    def query_point(self, lon: float, lat: float) -> list[dict]:
        gx = int(math.floor(lon / self._cell_deg))
        gy = int(math.floor(lat / self._cell_deg))
        idxs = self._grid.get((gx, gy))
        if not idxs:
            return []
        return [self[i] for i in idxs]

    def query_bbox(self, min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> list[dict]:
        gx0 = int(math.floor(min_lon / self._cell_deg))
        gx1 = int(math.floor(max_lon / self._cell_deg))
        gy0 = int(math.floor(min_lat / self._cell_deg))
        gy1 = int(math.floor(max_lat / self._cell_deg))
        if gx0 == gx1 and gy0 == gy1:
            idxs = self._grid.get((gx0, gy0))
            if not idxs:
                return []
            return [self[i] for i in idxs]
        seen: set[int] = set()
        out_idxs: list[int] = []
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for i in self._grid.get((gx, gy), ()):
                    if i not in seen:
                        seen.add(i)
                        out_idxs.append(i)
        if not out_idxs:
            return []
        out_idxs.sort()
        return [self[i] for i in out_idxs]


def _point_in_any_throat(
    pt: list[float],
    throats: list[dict] | None,
    *,
    require_bike_throat: bool = False,
    planes_key: str = "planes",
) -> bool:
    if not throats:
        return False
    cands = (
        throats.query_point(float(pt[0]), float(pt[1]))
        if isinstance(throats, _ThroatIndex)
        else throats
    )
    for th in cands:
        if require_bike_throat and not th["has_bike_throat"]:
            continue
        if _point_in_throat(pt, th, planes_key=planes_key):
            return True
    return False


def _clip_line_outside_throats(
    coords: list[list[float]],
    throats: list[dict],
    *,
    require_bike_throat: bool = False,
    clip_terminating: bool = False,
    planes_key: str = "planes",
) -> tuple[list[list[list[float]]], bool]:
    """Clip a WGS84 polyline outside all matching aerial intersection throats.

    When ``require_bike_throat=True`` and ``clip_terminating=True``, also clips against
    non-bike-throat aerial crosswalk hulls whenever an endpoint of the polyline terminates
    strictly inside that throat (e.g. a bike lane ending at a cross-street or transitioning
    to a sharrow across the intersection, while continuous through-lanes pass uninterrupted).
    """
    if not throats or len(coords) < 2:
        return [coords], False
    if isinstance(throats, _ThroatIndex):
        min_lon = min(float(p[0]) for p in coords)
        max_lon = max(float(p[0]) for p in coords)
        min_lat = min(float(p[1]) for p in coords)
        max_lat = max(float(p[1]) for p in coords)
        cands = throats.query_bbox(min_lon, min_lat, max_lon, max_lat)
        if not cands:
            return [coords], False
    else:
        cands = throats
    active: list[list[list[float]]] = [coords]
    did_clip = False
    for th in cands:
        bike_th = bool(th["has_bike_throat"])
        if require_bike_throat and not bike_th and not clip_terminating:
            continue
        next_active: list[list[list[float]]] = []
        for seg in active:
            if require_bike_throat and not bike_th:
                if not (
                    _point_in_throat(seg[0], th, planes_key=planes_key)
                    or _point_in_throat(seg[-1], th, planes_key=planes_key)
                ):
                    next_active.append(seg)
                    continue
            clipped = _clip_line_outside_throat(seg, th, planes_key=planes_key)
            if len(clipped) != 1 or clipped[0] != seg:
                did_clip = True
            next_active.extend(clipped)
        active = next_active
        if not active:
            break
    return active, did_clip


def _clip_line_and_widths_outside_throat(
    coords: list[list[float]],
    half_widths: list[float],
    throat: dict,
    *,
    planes_key: str = "planes",
) -> list[tuple[list[list[float]], list[float]]]:
    """Clip a WGS84 polyline + per-vertex half-widths outside one convex throat hull (Cyrus-Beck)."""
    if len(coords) < 2:
        return [(coords, half_widths)] if coords else []
    min_lon, min_lat, max_lon, max_lat = throat["bbox"]
    lons = [pt[0] for pt in coords]
    lats = [pt[1] for pt in coords]
    if max(lons) < min_lon or min(lons) > max_lon or max(lats) < min_lat or min(lats) > max_lat:
        return [(coords, half_widths)]

    lon0, lat0, mx, my = throat["lon0"], throat["lat0"], throat["mx"], throat["my"]
    planes = throat[planes_key]
    pieces: list[tuple[list[list[float]], list[float]]] = []
    cur_pts: list[list[float]] = []
    cur_hws: list[float] = []

    def _flush() -> None:
        nonlocal cur_pts, cur_hws
        if len(cur_pts) >= 2:
            seg_len = sum(
                math.hypot((b[0] - a[0]) * mx, (b[1] - a[1]) * my)
                for a, b in zip(cur_pts, cur_pts[1:])
            )
            if seg_len >= 1.5:
                pieces.append((cur_pts, cur_hws))
        cur_pts = []
        cur_hws = []

    def _append_pt(pt: list[float], hw: float) -> None:
        if not cur_pts or abs(cur_pts[-1][0] - pt[0]) > 1e-7 or abs(cur_pts[-1][1] - pt[1]) > 1e-7:
            cur_pts.append(pt)
            cur_hws.append(hw)

    for (p0, p1), (hw0, hw1) in zip(zip(coords, coords[1:]), zip(half_widths, half_widths[1:])):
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
            _append_pt(list(p0), hw0)
            _append_pt(list(p1), hw1)
            continue

        if t0 > 1e-4:
            _append_pt(list(p0), hw0)
            mid_in = [round(p0[0] + (p1[0] - p0[0]) * t0, 6), round(p0[1] + (p1[1] - p0[1]) * t0, 6)]
            _append_pt(mid_in, hw0 + (hw1 - hw0) * t0)
            _flush()
        else:
            _flush()

        if t1 < 1.0 - 1e-4:
            mid_out = [round(p0[0] + (p1[0] - p0[0]) * t1, 6), round(p0[1] + (p1[1] - p0[1]) * t1, 6)]
            _append_pt(mid_out, hw0 + (hw1 - hw0) * t1)
            _append_pt(list(p1), hw1)

    _flush()
    return pieces


def _clip_line_and_widths_outside_throats(
    coords: list[list[float]],
    half_widths: list[float],
    throats: list[dict],
    *,
    require_bike_throat: bool = False,
    planes_key: str = "planes",
) -> tuple[list[tuple[list[list[float]], list[float]]], bool]:
    """Clip a WGS84 polyline + per-vertex half-widths outside all matching aerial throats."""
    active: list[tuple[list[list[float]], list[float]]] = [(coords, half_widths)]
    did_clip = False
    for th in throats:
        if require_bike_throat and not th["has_bike_throat"]:
            continue
        next_active: list[tuple[list[list[float]], list[float]]] = []
        for seg, hws in active:
            clipped = _clip_line_and_widths_outside_throat(seg, hws, th, planes_key=planes_key)
            if len(clipped) != 1 or clipped[0][0] != seg:
                did_clip = True
            next_active.extend(clipped)
        active = next_active
        if not active:
            break
    return active, did_clip


def _hermite_s_curve(
    p0: list[float],
    p1: list[float],
    t_dir: tuple[float, float],
    steps: int = 8,
) -> list[list[float]]:
    """Build a smooth cubic Hermite S-curve from p0 to p1 aligned along travel tangent t_dir."""
    lon0, lat0 = float(p0[0]), float(p0[1])
    mx, my = _meters_per_deg(lat0)
    dx = (float(p1[0]) - lon0) * mx
    dy = (float(p1[1]) - lat0) * my
    tx, ty = t_dir
    nx, ny = ty, -tx
    along = dx * tx + dy * ty
    across = dx * nx + dy * ny
    pts: list[list[float]] = []
    for i in range(steps + 1):
        u = i / float(steps)
        s_lat = u * u * (3.0 - 2.0 * u)
        x = tx * (along * u) + nx * (across * s_lat)
        y = ty * (along * u) + ny * (across * s_lat)
        pts.append([round(lon0 + x / mx, 6), round(lat0 + y / my, 6)])
    return pts


def _hermite_s_curve_with_widths(
    p0: list[float],
    p1: list[float],
    hw0: float,
    hw1: float,
    t_dir: tuple[float, float],
    steps: int = 10,
) -> tuple[list[list[float]], list[float]]:
    """Build a cubic Hermite S-curve with matching cubic smoothstep half-width taper."""
    pts = _hermite_s_curve(p0, p1, t_dir, steps=steps)
    hws: list[float] = []
    for i in range(steps + 1):
        u = i / float(steps)
        s = u * u * (3.0 - 2.0 * u)
        hws.append(hw0 + (hw1 - hw0) * s)
    return pts, hws


def _slice_trim_end_with_widths(
    coords: list[list[float]],
    half_widths: list[float],
    trim_m: float,
    from_end: bool = True,
) -> tuple[list[list[float]], list[float]]:
    """Trim ``trim_m`` meters off the end (or start) of a polyline + matching half_widths."""
    if len(coords) < 2 or trim_m <= 0.0:
        return list(coords), list(half_widths)
    pts = list(reversed(coords)) if from_end else list(coords)
    hws = list(reversed(half_widths)) if from_end else list(half_widths)
    mx, my = _meters_per_deg(float(pts[0][1]))
    acc = 0.0
    out_pts: list[list[float]] = []
    out_hws: list[float] = []
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        seg_len = math.hypot((b[0] - a[0]) * mx, (b[1] - a[1]) * my)
        if acc + seg_len >= trim_m:
            rem = max(0.0, trim_m - acc)
            frac = rem / seg_len if seg_len > 1e-6 else 0.0
            cut = [round(a[0] + (b[0] - a[0]) * frac, 6), round(a[1] + (b[1] - a[1]) * frac, 6)]
            cut_hw = hws[i] + (hws[i + 1] - hws[i]) * frac
            out_pts = [cut] + pts[i + 1 :]
            out_hws = [cut_hw] + hws[i + 1 :]
            break
        acc += seg_len
    if not out_pts:
        return list(coords), list(half_widths)
    if from_end:
        return list(reversed(out_pts)), list(reversed(out_hws))
    return out_pts, out_hws


def _target_lane_half_width_m(lrec: dict) -> float:
    props = (lrec.get("feature") or {}).get("properties") or {}
    sub = str(props.get("onroad_subtype") or "").strip().lower()
    default_w = 1.85 if sub == "protected" else 1.55
    try:
        wm = float(props.get("width_m") or default_w)
        if wm > 0.0:
            return 0.5 * wm
    except (TypeError, ValueError):
        pass
    return 0.5 * default_w


def _taper_sharrows_into_lanes(
    sharrow_records: list[dict],
    snapped_records: list[dict],
    *,
    aerial_throats: list[dict] | None = None,
    taper_len_m: float = 7.0,
    max_step_m: float = 4.5,
    max_curbward_step_m: float = 8.0,
) -> int:
    """Smoothly taper z15+ sharrow centerlines AND widths into collinear bike lanes at shared OSM nodes."""
    if not sharrow_records or not snapped_records:
        return 0
    lane_starts: dict[tuple[int, int], list[dict]] = defaultdict(list)
    lane_ends: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for rec in snapped_records:
        lane_starts[rec["orig_start_key"]].append(rec)
        lane_ends[rec["orig_end_key"]].append(rec)

    tapers = 0
    for srec in sharrow_records:
        sc = srec["feature"]["geometry"]["coordinates"]
        shws = srec.get("half_widths")
        if len(sc) < 2:
            continue
        if not shws or len(shws) != len(sc):
            shws = [0.5 * _SHARROW_STD_LANE_WIDTH_M] * len(sc)
            srec["half_widths"] = shws
        slen = _polyline_length_m(sc)

        # 1. Sharrow end -> bike lane start (e.g. SB 13th St full-lane sharrow -> interior cyan bike lane,
        #    or EB University Ave travel-lane sharrow -> curb-snapped bike lane across a parking bay).
        #    Skip transitions sitting inside an aerial crosswalk throat because throat clipping will
        #    trim the sharrow cleanly behind the stop bar/crosswalk anyway (avoiding a bent stub).
        end_candidates = lane_starts.get(srec["orig_end_key"])
        if (
            end_candidates
            and slen >= 4.0
            and not _point_in_any_throat(sc[-1], aerial_throats, planes_key="sharrow_planes")
        ):
            ts = _end_tangent_unit(sc, at_start=False)
            if ts is not None:
                mx, my = _meters_per_deg(float(sc[-1][1]))
                best_target = None
                best_target_hw = None
                best_gap = 0.0
                best_dot = 0.70
                for lrec in end_candidates:
                    lc = lrec["feature"]["geometry"]["coordinates"]
                    if len(lc) < 2:
                        continue
                    if _point_in_any_throat(lc[0], aerial_throats, planes_key="sharrow_planes"):
                        continue
                    tl = _end_tangent_unit(lc, at_start=True)
                    if tl is None:
                        continue
                    dot = ts[0] * tl[0] + ts[1] * tl[1]
                    if dot < best_dot:
                        continue
                    dx_m = (lc[0][0] - sc[-1][0]) * mx
                    dy_m = (lc[0][1] - sc[-1][1]) * my
                    gap = math.hypot(dx_m, dy_m)
                    # Right-hand outward normal of ts=(tx, ty) is (ty, -tx).
                    rightward_m = dx_m * ts[1] - dy_m * ts[0]
                    eff_max_step = (
                        max_curbward_step_m
                        if (dot >= 0.85 and rightward_m >= -0.25)
                        else max_step_m
                    )
                    thw = _target_lane_half_width_m(lrec)
                    if gap <= eff_max_step and (gap >= 0.12 or abs(shws[-1] - thw) >= 0.10):
                        best_dot = dot
                        best_target = lc[0]
                        best_target_hw = thw
                        best_gap = gap
                if best_target is not None and best_target_hw is not None:
                    use_taper = min(max(taper_len_m, best_gap * 2.2), slen * 0.45)
                    trimmed, trim_hws = _slice_trim_end_with_widths(sc, shws, use_taper, from_end=True)
                    if len(trimmed) >= 2:
                        curve, curve_hws = _hermite_s_curve_with_widths(
                            trimmed[-1], best_target, trim_hws[-1], best_target_hw, ts, steps=10
                        )
                        sc = trimmed[:-1] + curve
                        shws = trim_hws[:-1] + curve_hws
                        srec["feature"]["geometry"]["coordinates"] = sc
                        srec["half_widths"] = shws
                        slen = _polyline_length_m(sc)
                        tapers += 1

        # 2. Bike lane end -> sharrow start (flare smoothly from bike-lane width into full travel-lane width)
        start_candidates = lane_ends.get(srec["orig_start_key"])
        if (
            start_candidates
            and slen >= 4.0
            and not _point_in_any_throat(sc[0], aerial_throats, planes_key="sharrow_planes")
        ):
            ts = _end_tangent_unit(sc, at_start=True)
            if ts is not None:
                mx, my = _meters_per_deg(float(sc[0][1]))
                best_target = None
                best_target_hw = None
                best_gap = 0.0
                best_dot = 0.70
                for lrec in start_candidates:
                    lc = lrec["feature"]["geometry"]["coordinates"]
                    if len(lc) < 2:
                        continue
                    if _point_in_any_throat(lc[-1], aerial_throats, planes_key="sharrow_planes"):
                        continue
                    tl = _end_tangent_unit(lc, at_start=False)
                    if tl is None:
                        continue
                    dot = ts[0] * tl[0] + ts[1] * tl[1]
                    if dot < best_dot:
                        continue
                    dx_m = (lc[-1][0] - sc[0][0]) * mx
                    dy_m = (lc[-1][1] - sc[0][1]) * my
                    gap = math.hypot(dx_m, dy_m)
                    rightward_m = dx_m * ts[1] - dy_m * ts[0]
                    eff_max_step = (
                        max_curbward_step_m
                        if (dot >= 0.85 and rightward_m >= -0.25)
                        else max_step_m
                    )
                    thw = _target_lane_half_width_m(lrec)
                    if gap <= eff_max_step and (gap >= 0.12 or abs(shws[0] - thw) >= 0.10):
                        best_dot = dot
                        best_target = lc[-1]
                        best_target_hw = thw
                        best_gap = gap
                if best_target is not None and best_target_hw is not None:
                    use_taper = min(max(taper_len_m, best_gap * 2.2), slen * 0.45)
                    trimmed, trim_hws = _slice_trim_end_with_widths(sc, shws, use_taper, from_end=False)
                    if len(trimmed) >= 2:
                        curve, curve_hws = _hermite_s_curve_with_widths(
                            best_target, trimmed[0], best_target_hw, trim_hws[0], ts, steps=10
                        )
                        sc = curve + trimmed[1:]
                        shws = curve_hws + trim_hws[1:]
                        srec["feature"]["geometry"]["coordinates"] = sc
                        srec["half_widths"] = shws
                        tapers += 1
    return tapers


def _connect_lanes_to_separate_cycleways(
    snapped_records: list[dict],
    passthrough: list[dict],
    *,
    aerial_throats: list[dict] | None = None,
    max_gap_m: float = 7.5,
    taper_len_m: float = 8.0,
) -> int:
    """Smoothly S-curve curb-snapped bike lanes into collinear separate_cycleway endpoints."""
    if not snapped_records or not passthrough:
        return 0
    # Collect separate_cycleway z15+ endpoints with their direction vectors
    sep_eps: list[tuple[list[float], tuple[float, float], bool]] = []
    for f in passthrough:
        p = f.get("properties") or {}
        if not p.get("separate_cycleway"):
            continue
        tip = f.get("tippecanoe") or {}
        if tip.get("maxzoom") is not None and int(tip["maxzoom"]) < 15:
            continue
        for ln in _extract_linestrings(f.get("geometry") or {}):
            if len(ln) < 2:
                continue
            t0 = _end_tangent_unit(ln, at_start=True)
            t1 = _end_tangent_unit(ln, at_start=False)
            if t0 is not None:
                sep_eps.append(([float(ln[0][0]), float(ln[0][1])], t0, True))
            if t1 is not None:
                sep_eps.append(([float(ln[-1][0]), float(ln[-1][1])], t1, False))
    if not sep_eps:
        return 0

    connected = 0
    for rec in snapped_records:
        coords = rec["feature"]["geometry"]["coordinates"]
        if len(coords) < 2:
            continue
        slen = _polyline_length_m(coords)
        if slen < 4.0:
            continue

        # 1. Curb-snapped lane END -> separate_cycleway START (or reversed two-way END)
        if not _point_in_any_throat(coords[-1], aerial_throats, require_bike_throat=False):
            ta = _end_tangent_unit(coords, at_start=False)
            if ta is not None:
                mx, my = _meters_per_deg(float(coords[-1][1]))
                best_pt = None
                best_gap = max_gap_m + 1.0
                for spt, st, is_start in sep_eps:
                    if abs(spt[0] - coords[-1][0]) > 0.00025 or abs(spt[1] - coords[-1][1]) > 0.0002:
                        continue
                    dot = ta[0] * st[0] + ta[1] * st[1]
                    if is_start:
                        if dot < 0.70:
                            continue
                    else:
                        if abs(dot) < 0.80:
                            continue
                    dx_m = (spt[0] - coords[-1][0]) * mx
                    dy_m = (spt[1] - coords[-1][1]) * my
                    gap = math.hypot(dx_m, dy_m)
                    along = dx_m * ta[0] + dy_m * ta[1]
                    if 0.15 <= gap <= max_gap_m and -3.0 <= along <= max_gap_m and gap < best_gap:
                        best_gap = gap
                        best_pt = spt
                if best_pt is not None:
                    use_taper = min(max(taper_len_m, best_gap * 2.0), slen * 0.45)
                    trimmed = _slice_trim_end(coords, use_taper, from_end=True)
                    if len(trimmed) >= 2:
                        curve = _hermite_s_curve(trimmed[-1], best_pt, ta, steps=8)
                        coords = trimmed[:-1] + curve
                        rec["feature"]["geometry"]["coordinates"] = coords
                        slen = _polyline_length_m(coords)
                        connected += 1

        # 2. Separate_cycleway END -> curb-snapped lane START
        if slen >= 4.0 and not _point_in_any_throat(coords[0], aerial_throats, require_bike_throat=False):
            ta = _end_tangent_unit(coords, at_start=True)
            if ta is not None:
                mx, my = _meters_per_deg(float(coords[0][1]))
                best_pt = None
                best_gap = max_gap_m + 1.0
                for spt, st, is_start in sep_eps:
                    if abs(spt[0] - coords[0][0]) > 0.00025 or abs(spt[1] - coords[0][1]) > 0.0002:
                        continue
                    dot = ta[0] * st[0] + ta[1] * st[1]
                    if not is_start:
                        if dot < 0.70:
                            continue
                    else:
                        if abs(dot) < 0.80:
                            continue
                    dx_m = (spt[0] - coords[0][0]) * mx
                    dy_m = (spt[1] - coords[0][1]) * my
                    gap = math.hypot(dx_m, dy_m)
                    along = dx_m * ta[0] + dy_m * ta[1]
                    if 0.15 <= gap <= max_gap_m and -max_gap_m <= along <= 3.0 and gap < best_gap:
                        best_gap = gap
                        best_pt = spt
                if best_pt is not None:
                    use_taper = min(max(taper_len_m, best_gap * 2.0), slen * 0.45)
                    trimmed = _slice_trim_end(coords, use_taper, from_end=False)
                    if len(trimmed) >= 2:
                        curve = _hermite_s_curve(best_pt, trimmed[0], ta, steps=8)
                        coords = curve + trimmed[1:]
                        rec["feature"]["geometry"]["coordinates"] = coords
                        connected += 1
    return connected


def _project_pt_to_polyline(
    pt: list[float],
    coords: list[list[float]],
    cum_s: list[float],
    mx: float,
    my: float,
) -> tuple[float, float, tuple[float, float]]:
    """Return (arc_s_m, perp_dist_m, unit_tangent) for the closest point on ``coords`` to ``pt``."""
    px, py = float(pt[0]), float(pt[1])
    best_s = 0.0
    best_d = float("inf")
    best_t = (1.0, 0.0)
    for i in range(len(coords) - 1):
        a, b = coords[i], coords[i + 1]
        ax = (float(a[0]) - px) * mx
        ay = (float(a[1]) - py) * my
        dx = (float(b[0]) - float(a[0])) * mx
        dy = (float(b[1]) - float(a[1])) * my
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-6:
            continue
        t = max(0.0, min(1.0, -(ax * dx + ay * dy) / (seg_len * seg_len)))
        d = math.hypot(ax + t * dx, ay + t * dy)
        if d < best_d:
            best_d = d
            best_s = cum_s[i] + t * seg_len
            best_t = (dx / seg_len, dy / seg_len)
    return best_s, best_d, best_t


def _slice_polyline_range(
    coords: list[list[float]],
    cum_s: list[float],
    s_start: float,
    s_end: float,
) -> list[list[float]]:
    """Extract sub-polyline along cumulative arc-length range [s_start, s_end]."""
    if len(coords) < 2 or s_end <= s_start + 1e-3:
        return []
    total = cum_s[-1]
    s_a = max(0.0, min(total, s_start))
    s_b = max(0.0, min(total, s_end))
    if s_b <= s_a + 1e-3:
        return []

    def _interp_at(target_s: float) -> list[float]:
        for i in range(len(coords) - 1):
            if cum_s[i + 1] >= target_s - 1e-6:
                span = cum_s[i + 1] - cum_s[i]
                frac = 0.0 if span <= 1e-6 else max(0.0, min(1.0, (target_s - cum_s[i]) / span))
                return [
                    round(float(coords[i][0]) + (float(coords[i + 1][0]) - float(coords[i][0])) * frac, 6),
                    round(float(coords[i][1]) + (float(coords[i + 1][1]) - float(coords[i][1])) * frac, 6),
                ]
        return [float(coords[-1][0]), float(coords[-1][1])]

    out: list[list[float]] = [_interp_at(s_a)]
    for i in range(1, len(coords) - 1):
        if s_a + 1e-3 < cum_s[i] < s_b - 1e-3:
            out.append([float(coords[i][0]), float(coords[i][1])])
    end_pt = _interp_at(s_b)
    if abs(out[-1][0] - end_pt[0]) > 1e-7 or abs(out[-1][1] - end_pt[1]) > 1e-7:
        out.append(end_pt)
    return out if len(out) >= 2 else []


def _taper_lanes_into_bike_merge_zones(
    final_snapped: list[dict],
    marking_features: list[dict] | None,
    *,
    max_lat_m: float = 3.2,
    taper_len_m: float = 8.0,
    drop_tail_stub_m: float = 6.5,
) -> int:
    """Trim z15+ bike lanes off aerial bike_merge_zones and smoothly S-curve into the entry.

    Prevents blue/purple bike lanes from drawing directly on top of green-striped aerial
    ``bike_merge_zone`` mixing zones, instead feeding flush and tangent into the upstream end.
    """
    if not final_snapped or not marking_features:
        return 0
    zones: list[dict] = []
    for mf in marking_features:
        mp = mf.get("properties") or {}
        if mp.get("mark_kind") != "bike_merge_zone" or not mp.get("aerial_source"):
            continue
        g = mf.get("geometry") or {}
        c = g.get("coordinates") or []
        if g.get("type") != "LineString" or len(c) < 2:
            continue
        p0 = [float(c[0][0]), float(c[0][1])]
        p1 = [float(c[-1][0]), float(c[-1][1])]
        mx, my = _meters_per_deg(0.5 * (p0[1] + p1[1]))
        dx = (p1[0] - p0[0]) * mx
        dy = (p1[1] - p0[1]) * my
        zlen = math.hypot(dx, dy)
        if zlen < 2.5:
            continue
        pad_lon = 8.0 / mx
        pad_lat = 8.0 / my
        zones.append({
            "p0": p0,
            "p1": p1,
            "ux": dx / zlen,
            "uy": dy / zlen,
            "len": zlen,
            "bbox": (
                min(p0[0], p1[0]) - pad_lon,
                min(p0[1], p1[1]) - pad_lat,
                max(p0[0], p1[0]) + pad_lon,
                max(p0[1], p1[1]) + pad_lat,
            ),
        })
    if not zones:
        return 0

    tapered_count = 0
    updated: list[dict] = []
    for feat in final_snapped:
        props = feat.get("properties") or {}
        if str(props.get("onroad_subtype") or "").strip().lower() not in ("lane", "protected"):
            updated.append(feat)
            continue
        geom = feat.get("geometry") or {}
        if geom.get("type") != "LineString":
            updated.append(feat)
            continue
        active_segs: list[list[list[float]]] = [[list(pt[:2]) for pt in geom.get("coordinates") or []]]
        for z in zones:
            zmin_x, zmin_y, zmax_x, zmax_y = z["bbox"]
            next_segs: list[list[list[float]]] = []
            for seg in active_segs:
                if len(seg) < 2:
                    continue
                lons = [p[0] for p in seg]
                lats = [p[1] for p in seg]
                if max(lons) < zmin_x or min(lons) > zmax_x or max(lats) < zmin_y or min(lats) > zmax_y:
                    next_segs.append(seg)
                    continue
                mx, my = _meters_per_deg(0.5 * (z["p0"][1] + z["p1"][1]))
                cum_s = [0.0]
                for a, b in zip(seg, seg[1:]):
                    cum_s.append(cum_s[-1] + math.hypot((b[0] - a[0]) * mx, (b[1] - a[1]) * my))
                total_len = cum_s[-1]
                if total_len < 3.0:
                    next_segs.append(seg)
                    continue
                s0, d0, t0 = _project_pt_to_polyline(z["p0"], seg, cum_s, mx, my)
                s1, d1, t1 = _project_pt_to_polyline(z["p1"], seg, cum_s, mx, my)
                if d0 > max_lat_m or d1 > max_lat_m:
                    next_segs.append(seg)
                    continue
                if s0 <= s1:
                    s_entry, s_exit = s0, s1
                    bmz_entry = z["p0"]
                    u_dir = (z["ux"], z["uy"])
                    t_lane = t0
                else:
                    s_entry, s_exit = s1, s0
                    bmz_entry = z["p1"]
                    u_dir = (-z["ux"], -z["uy"])
                    t_lane = t1
                if (u_dir[0] * t_lane[0] + u_dir[1] * t_lane[1]) < 0.80:
                    next_segs.append(seg)
                    continue
                overlap = min(total_len, s_exit) - max(0.0, s_entry)
                if overlap < min(3.0, z["len"] * 0.45):
                    next_segs.append(seg)
                    continue

                # Upstream piece: trim off overlap and smoothly S-curve into bmz_entry
                if s_entry >= 2.0:
                    up = _slice_polyline_range(seg, cum_s, 0.0, s_entry)
                    if len(up) >= 2:
                        lat_gap = math.hypot((bmz_entry[0] - up[-1][0]) * mx, (bmz_entry[1] - up[-1][1]) * my)
                        up_len = _polyline_length_m(up)
                        if up_len >= 4.0 and lat_gap >= 0.08:
                            use_taper = min(max(taper_len_m, lat_gap * 2.5), up_len * 0.45)
                            tr = _slice_trim_end(up, use_taper, from_end=True)
                            if len(tr) >= 2:
                                curve = _hermite_s_curve(tr[-1], bmz_entry, u_dir, steps=10)
                                up = tr[:-1] + curve
                        elif lat_gap >= 0.05:
                            up[-1] = list(bmz_entry)
                        next_segs.append(up)

                # Downstream piece: drop tiny stub right behind stop bar/crosswalk; keep genuine continuations
                if total_len - s_exit > drop_tail_stub_m:
                    down = _slice_polyline_range(seg, cum_s, s_exit, total_len)
                    if len(down) >= 2:
                        next_segs.append(down)
                tapered_count += 1
            active_segs = next_segs
            if not active_segs:
                break
        for seg in active_segs:
            updated.append({
                **feat,
                "geometry": {"type": "LineString", "coordinates": seg},
            })
    final_snapped[:] = updated
    return tapered_count


def _blend_adjacent_sharrow_widths(sharrow_records: list[dict], *, blend_len_m: float = 4.5) -> int:
    """Smoothly blend differing lane widths where two collinear sharrow segments share a node."""
    if len(sharrow_records) < 2:
        return 0
    starts_at: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for rec in sharrow_records:
        starts_at[rec["orig_start_key"]].append(rec)

    blends = 0
    for rec_a in sharrow_records:
        ca = rec_a["feature"]["geometry"]["coordinates"]
        hwa = rec_a.get("half_widths")
        if len(ca) < 2 or not hwa or len(hwa) != len(ca):
            continue
        ta = _end_tangent_unit(ca, at_start=False)
        if ta is None:
            continue
        for rec_b in starts_at.get(rec_a["orig_end_key"], ()):
            if rec_b is rec_a:
                continue
            cb = rec_b["feature"]["geometry"]["coordinates"]
            hwb = rec_b.get("half_widths")
            if len(cb) < 2 or not hwb or len(hwb) != len(cb):
                continue
            tb = _end_tangent_unit(cb, at_start=True)
            if tb is None or (ta[0] * tb[0] + ta[1] * tb[1]) < 0.75:
                continue
            if abs(hwa[-1] - hwb[0]) < 0.14:
                continue
            mid_hw = 0.5 * (hwa[-1] + hwb[0])
            la = _polyline_length_m(ca)
            lb = _polyline_length_m(cb)
            if la >= 4.0:
                ta_len = min(blend_len_m, la * 0.4)
                tr_a, tr_hwa = _slice_trim_end_with_widths(ca, hwa, ta_len, from_end=True)
                if len(tr_a) >= 2:
                    c_a, hw_a = _hermite_s_curve_with_widths(tr_a[-1], ca[-1], tr_hwa[-1], mid_hw, ta, steps=6)
                    rec_a["feature"]["geometry"]["coordinates"] = tr_a[:-1] + c_a
                    rec_a["half_widths"] = tr_hwa[:-1] + hw_a
            if lb >= 4.0:
                tb_len = min(blend_len_m, lb * 0.4)
                tr_b, tr_hwb = _slice_trim_end_with_widths(cb, hwb, tb_len, from_end=False)
                if len(tr_b) >= 2:
                    c_b, hw_b = _hermite_s_curve_with_widths(cb[0], tr_b[0], mid_hw, tr_hwb[0], tb, steps=6)
                    rec_b["feature"]["geometry"]["coordinates"] = c_b + tr_b[1:]
                    rec_b["half_widths"] = hw_b + tr_hwb[1:]
            blends += 1
            break
    return blends


def _build_sharrow_ribbon_polygon(
    coords: list[list[float]],
    half_widths: list[float],
) -> list[list[list[float]]] | None:
    """Construct a miter-clamped, butt-capped variable-width GeoJSON Polygon ring from (coords, half_widths)."""
    if len(coords) < 2 or len(coords) != len(half_widths):
        return None
    mid = coords[len(coords) // 2]
    lon0, lat0 = float(mid[0]), float(mid[1])
    mx, my = _meters_per_deg(lat0)

    # Deduplicate consecutive coincident vertices while preserving matching half_widths
    pts_m: list[tuple[float, float]] = []
    hws: list[float] = []
    for pt, hw in zip(coords, half_widths):
        x = (float(pt[0]) - lon0) * mx
        y = (float(pt[1]) - lat0) * my
        if pts_m and math.hypot(x - pts_m[-1][0], y - pts_m[-1][1]) < 0.05:
            hws[-1] = hw
            continue
        pts_m.append((x, y))
        hws.append(max(0.55, float(hw)))

    n = len(pts_m)
    if n < 2:
        return None
    seg_normals: list[tuple[float, float]] = []
    total_len = 0.0
    for i in range(n - 1):
        dx = pts_m[i + 1][0] - pts_m[i][0]
        dy = pts_m[i + 1][1] - pts_m[i][1]
        d = math.hypot(dx, dy)
        total_len += d
        if d < 1e-6:
            seg_normals.append(seg_normals[-1] if seg_normals else (0.0, 1.0))
        else:
            seg_normals.append((dy / d, -dx / d))
    if total_len < 0.8:
        return None

    right_ring: list[list[float]] = []
    left_ring: list[list[float]] = []
    for i in range(n):
        px, py = pts_m[i]
        hw = hws[i]
        if i == 0:
            nx, ny = seg_normals[0]
            scale = 1.0
        elif i == n - 1:
            nx, ny = seg_normals[-1]
            scale = 1.0
        else:
            n0x, n0y = seg_normals[i - 1]
            n1x, n1y = seg_normals[i]
            bx, by = n0x + n1x, n0y + n1y
            blen = math.hypot(bx, by)
            if blen < 1e-6:
                nx, ny = n1x, n1y
                scale = 1.0
            else:
                nx, ny = bx / blen, by / blen
                cos_half = max(0.55, nx * n1x + ny * n1y)
                scale = min(1.30, 1.0 / cos_half)
        off = hw * scale
        rx, ry = px + nx * off, py + ny * off
        lx, ly = px - nx * off, py - ny * off
        right_ring.append([round(lon0 + rx / mx, 6), round(lat0 + ry / my, 6)])
        left_ring.append([round(lon0 + lx / mx, 6), round(lat0 + ly / my, 6)])

    ring = right_ring + list(reversed(left_ring)) + [right_ring[0]]
    if len(ring) < 4:
        return None
    return [ring]


def align_aerial_bike_crosswalks(
    marking_features: list[dict],
    bike_features: list[dict],
    *,
    max_along_m: float = 8.0,
    max_lat_m: float = 3.2,
    s_curve_min_offset_m: float = 0.60,
    s_curve_max_offset_m: float = 5.5,
    crosswalk_clearance_m: float = 0.35,
) -> int:
    """Align aerial bike_crosswalk endpoints to approaching z15+ bike lanes, merge zones & sharrows.

    Projects matched endpoints onto the approaching lane centerline at a clean margin inside
    the adjacent zebra crosswalk, and upgrades laterally-offset parallel crossings (like
    southbound 13th & Spruce or 13th & Balsam) into smooth cubic Hermite S-curves across
    the intersection.
    """
    if not marking_features or not bike_features:
        return 0

    # Collect z15+ dedicated/protected bikeway, sharrow centerline, and bike_merge_zone endpoints
    # with outward-pointing approach tangents.
    endpoints: list[tuple[float, float, float, float]] = []
    for f in bike_features:
        p = f.get("properties") or {}
        sub = str(p.get("onroad_subtype") or "").strip().lower()
        if sub not in ("lane", "protected", "sharrow") and not p.get("separate_cycleway"):
            continue
        if p.get("sharrow_polygon"):
            continue
        tip = f.get("tippecanoe") or {}
        if tip.get("maxzoom") is not None and int(tip["maxzoom"]) < 15:
            continue
        for ln in _extract_linestrings(f.get("geometry") or {}):
            if len(ln) < 2:
                continue
            t0 = _end_tangent_unit(ln, at_start=True)
            t1 = _end_tangent_unit(ln, at_start=False)
            if t0 is not None:
                endpoints.append((float(ln[0][0]), float(ln[0][1]), -t0[0], -t0[1]))
            if t1 is not None:
                endpoints.append((float(ln[-1][0]), float(ln[-1][1]), t1[0], t1[1]))

    for mf in marking_features:
        mp = mf.get("properties") or {}
        if mp.get("mark_kind") != "bike_merge_zone" or not mp.get("aerial_source"):
            continue
        g = mf.get("geometry") or {}
        if g.get("type") != "LineString":
            continue
        ln = g.get("coordinates") or []
        if len(ln) < 2:
            continue
        t0 = _end_tangent_unit(ln, at_start=True)
        t1 = _end_tangent_unit(ln, at_start=False)
        if t0 is not None:
            endpoints.append((float(ln[0][0]), float(ln[0][1]), -t0[0], -t0[1]))
        if t1 is not None:
            endpoints.append((float(ln[-1][0]), float(ln[-1][1]), t1[0], t1[1]))

    if not endpoints:
        return 0

    # Index aerial pedestrian crosswalks by intersection_id so aligned bike_crosswalk endpoints
    # stay cleanly inside the white zebra crosswalk bars even on skewed intersections.
    crosswalks_by_inter: dict[str, list[tuple[list[float], list[float], float]]] = defaultdict(list)
    for mf in marking_features:
        mp = mf.get("properties") or {}
        if mp.get("mark_kind") != "crosswalk" or not mp.get("aerial_source"):
            continue
        iid = str(mp.get("intersection_id") or "").strip()
        g = mf.get("geometry") or {}
        coords = g.get("coordinates") or []
        if not iid or g.get("type") != "LineString" or len(coords) < 2:
            continue
        try:
            cw_w = float(mp.get("width_m") or 2.8)
        except (TypeError, ValueError):
            cw_w = 2.8
        crosswalks_by_inter[iid].append(
            ([float(coords[0][0]), float(coords[0][1])], [float(coords[-1][0]), float(coords[-1][1])], cw_w)
        )

    aligned_count = 0
    for mf in marking_features:
        mp = mf.get("properties") or {}
        if mp.get("mark_kind") != "bike_crosswalk" or not mp.get("aerial_source"):
            continue
        g = mf.get("geometry") or {}
        coords = g.get("coordinates") or []
        if g.get("type") != "LineString" or len(coords) < 2:
            continue
        p0 = [float(coords[0][0]), float(coords[0][1])]
        p1 = [float(coords[-1][0]), float(coords[-1][1])]
        mid_lon = 0.5 * (p0[0] + p1[0])
        mid_lat = 0.5 * (p0[1] + p1[1])
        mx, my = _meters_per_deg(mid_lat)
        dx = (p1[0] - p0[0]) * mx
        dy = (p1[1] - p0[1]) * my
        clen = math.hypot(dx, dy)
        if clen < 4.0:
            continue
        ux, uy = dx / clen, dy / clen
        nx, ny = uy, -ux

        iid = str(mp.get("intersection_id") or "").strip()
        inter_cws = crosswalks_by_inter.get(iid) or []

        new_pts = [p0, p1]
        matched_lanes: list[tuple[float, float, float, float] | None] = [None, None]
        changed = False
        for end_i, (pt, out_ux, out_uy) in enumerate(((p0, -ux, -uy), (p1, ux, uy))):
            best_lat_shift = None
            best_lane = None
            best_score = float("inf")
            for elon, elat, etx, ety in endpoints:
                if abs(elon - pt[0]) > 0.0002 or abs(elat - pt[1]) > 0.00018:
                    continue
                # Endpoint must face roughly toward the crossing (within ~35 deg)
                if abs(etx * ux + ety * uy) < 0.80:
                    continue
                vx = (elon - pt[0]) * mx
                vy = (elat - pt[1]) * my
                along = vx * out_ux + vy * out_uy
                if along < -1.0 or along > max_along_m:
                    continue
                lat = vx * nx + vy * ny
                if abs(lat) > max_lat_m:
                    continue
                score = abs(lat) + 0.35 * max(0.0, along)
                if score < best_score:
                    best_score = score
                    best_lat_shift = lat
                    best_lane = (elon, elat, etx, ety)
            if best_lane is None:
                continue
            matched_lanes[end_i] = best_lane
            elon, elat, etx, ety = best_lane
            # Orient lane ray INTO the intersection (from endpoint toward crossing midpoint)
            in_ux, in_uy = -out_ux, -out_uy
            rx, ry = (etx, ety) if (etx * in_ux + ety * in_uy) >= 0.0 else (-etx, -ety)

            # Find the adjacent crosswalk perpendicular to this end so the shifted point sits
            # dead-center on the approaching lane ray AND cleanly inside the crosswalk edge.
            placed: list[float] | None = None
            best_cw_dist = float("inf")
            px_m = (pt[0] - mid_lon) * mx
            py_m = (pt[1] - mid_lat) * my
            ex_m = (elon - mid_lon) * mx
            ey_m = (elat - mid_lat) * my
            for ca, cb, cw_w in inter_cws:
                cax, cay = (ca[0] - mid_lon) * mx, (ca[1] - mid_lat) * my
                cbx, cby = (cb[0] - mid_lon) * mx, (cb[1] - mid_lat) * my
                cdx, cdy = cbx - cax, cby - cay
                cw_len = math.hypot(cdx, cdy)
                if cw_len < 2.0:
                    continue
                cux, cuy = cdx / cw_len, cdy / cw_len
                # Crosswalk must run roughly transverse to the bike crossing
                if abs(cux * ux + cuy * uy) > 0.55:
                    continue
                # Normal pointing from crosswalk toward intersection midpoint (0, 0)
                cnx, cny = -cuy, cux
                if cnx * (-0.5 * (cax + cbx)) + cny * (-0.5 * (cay + cby)) < 0.0:
                    cnx, cny = -cnx, -cny
                dist_pt = abs((px_m - cax) * cnx + (py_m - cay) * cny)
                if dist_pt < best_cw_dist and dist_pt <= 4.5:
                    # Intersect lane ray E + s*R with crosswalk inner clearance line:
                    # ((E + s*R) - Ca) . Cn = 0.5 * cw_w + crosswalk_clearance_m
                    denom = rx * cnx + ry * cny
                    if denom > 0.45:
                        target_d = 0.5 * cw_w + crosswalk_clearance_m
                        cur_d = (ex_m - cax) * cnx + (ey_m - cay) * cny
                        s = (target_d - cur_d) / denom
                        if 0.5 <= s <= max_along_m + 3.5:
                            ix = ex_m + s * rx
                            iy = ey_m + s * ry
                            # Confirm projection lands near the crosswalk span
                            along_cw = (ix - cax) * cux + (iy - cay) * cuy
                            if -2.5 <= along_cw <= cw_len + 2.5:
                                best_cw_dist = dist_pt
                                placed = [round(mid_lon + ix / mx, 6), round(mid_lat + iy / my, 6)]

            if placed is not None:
                if math.hypot((placed[0] - pt[0]) * mx, (placed[1] - pt[1]) * my) >= 0.12:
                    new_pts[end_i] = placed
                    changed = True
            elif best_lat_shift is not None and abs(best_lat_shift) >= 0.15:
                new_pts[end_i] = [
                    round(pt[0] + (nx * best_lat_shift) / mx, 6),
                    round(pt[1] + (ny * best_lat_shift) / my, 6),
                ]
                changed = True

        # Upgrade laterally-offset parallel bike crossings into a smooth cubic Hermite S-curve
        # so the green crossing leaves & enters both bike lanes flush and tangent (zero kink).
        a0, a1 = new_pts[0], new_pts[1]
        l0, l1 = matched_lanes[0], matched_lanes[1]
        if l0 is not None and l1 is not None:
            d0 = (l0[2], l0[3]) if (l0[2] * ux + l0[3] * uy) >= 0.0 else (-l0[2], -l0[3])
            d1 = (l1[2], l1[3]) if (l1[2] * ux + l1[3] * uy) >= 0.0 else (-l1[2], -l1[3])
            if (d0[0] * d1[0] + d0[1] * d1[1]) >= 0.90:
                tx = d0[0] + d1[0]
                ty = d0[1] + d1[1]
                tlen = math.hypot(tx, ty)
                if tlen > 1e-6:
                    tx, ty = tx / tlen, ty / tlen
                    tnx, tny = ty, -tx
                    adx = (a1[0] - a0[0]) * mx
                    ady = (a1[1] - a0[1]) * my
                    along_t = adx * tx + ady * ty
                    across_t = abs(adx * tnx + ady * tny)
                    if along_t >= 6.0 and s_curve_min_offset_m <= across_t <= s_curve_max_offset_m:
                        new_pts = _hermite_s_curve(a0, a1, (tx, ty), steps=14)
                        changed = True

        if changed:
            mf["geometry"] = {"type": "LineString", "coordinates": new_pts}
            aligned_count += 1
    return aligned_count


def prune_turn_arrows_on_bike_lanes(
    marking_features: list[dict],
    bike_features: list[dict],
    *,
    clearance_m: float = 1.15,
) -> int:
    """Remove OSM motor-vehicle turn arrows that land directly on top of z15+ dedicated bike lanes."""
    if not marking_features or not bike_features:
        return 0
    bike_segs: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    for f in bike_features:
        p = f.get("properties") or {}
        sub = str(p.get("onroad_subtype") or "").strip().lower()
        if sub not in ("lane", "protected") and not p.get("separate_cycleway"):
            continue
        tip = f.get("tippecanoe") or {}
        if tip.get("maxzoom") is not None and int(tip["maxzoom"]) < 15:
            continue
        for ln in _extract_linestrings(f.get("geometry") or {}):
            for a, b in zip(ln, ln[1:]):
                x0, y0, x1, y1 = float(a[0]), float(a[1]), float(b[0]), float(b[1])
                for cell in _grid_cells_for_bbox(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1), _FINE_CELL_DEG):
                    bike_segs[cell].append((x0, y0, x1, y1))
    if not bike_segs:
        return 0

    kept: list[dict] = []
    pruned = 0
    for mf in marking_features:
        mp = mf.get("properties") or {}
        g = mf.get("geometry") or {}
        if mp.get("mark_kind") == "turn_arrow" and g.get("type") == "Point":
            pt = g.get("coordinates") or []
            if len(pt) >= 2:
                lon, lat = float(pt[0]), float(pt[1])
                mx, my = _meters_per_deg(lat)
                hit = False
                for cell in _grid_cells_for_bbox(lon, lat, lon, lat, _FINE_CELL_DEG, pad_cells=1):
                    for x0, y0, x1, y1 in bike_segs.get(cell, ()):
                        ax, ay = (x0 - lon) * mx, (y0 - lat) * my
                        bx, by = (x1 - lon) * mx, (y1 - lat) * my
                        dx, dy = bx - ax, by - ay
                        l2 = dx * dx + dy * dy
                        t = 0.0 if l2 <= 1e-6 else max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
                        if math.hypot(ax + t * dx, ay + t * dy) <= clearance_m:
                            hit = True
                            break
                    if hit:
                        break
                if hit:
                    pruned += 1
                    continue
        kept.append(mf)
    if pruned:
        marking_features[:] = kept
    return pruned


def _seg_seg_intersect_t(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
) -> float | None:
    """Return parameter t in [0, 1] along segment A->B where it intersects C->D, or None."""
    rx = bx - ax
    ry = by - ay
    sx = dx - cx
    sy = dy - cy
    denom = rx * sy - ry * sx
    if abs(denom) <= 1e-18:
        return None
    qpx = cx - ax
    qpy = cy - ay
    t = (qpx * sy - qpy * sx) / denom
    u = (qpx * ry - qpy * rx) / denom
    if -1e-9 <= t <= 1.0 + 1e-9 and -1e-9 <= u <= 1.0 + 1e-9:
        return max(0.0, min(1.0, t))
    return None


def _trim_terminating_paths_at_curb_cut(
    passthrough: list[dict],
    pavement_features: list[dict],
    snapped_records: list[dict],
    *,
    curb_index=None,
    max_trim_m: float = 22.0,
    min_remaining_m: float = 1.5,
    endpoint_snap_m: float = 2.5,
) -> int:
    """Trim dead-end off-street path terminals that poke into surveyed road pavement back to the curb cut.

    In OSM, off-street trails that terminate at a street are connected to a shared node on the
    road centerline for routing topology. At z15+ where surveyed ``road_pavement`` polygons render
    the actual curb-to-curb asphalt, those dead-end stubs visually protrude to the middle of the
    road. This pass identifies degree-1 terminal endpoints of ``paths``/``featured`` features that
    lie inside a road pavement polygon (``corridor``, ``corridor_unpaved``, ``median``,
    ``median_green``) and trims only the interior road stub back to the outer curb boundary,
    leaving road crossings (degree >= 2 or continuous through-lines) and bike-lane welds intact.
    """
    use_rust_index = (
        not pavement_features
        and curb_index is not None
        and hasattr(curb_index, "points_inside_road_pavement")
        and hasattr(curb_index, "road_outer_curbs_in_bbox")
    )
    if not passthrough or (not pavement_features and not use_rust_index):
        return 0

    _ROAD_PAVE_KINDS = ("corridor", "corridor_unpaved", "median", "median_green")
    _EP_CELL_DEG = 0.00025  # ~28 m

    # 1. Index all off-street endpoints (paths, featured, connectors) and curb-snapped lane endpoints
    #    so only true dead-end terminals (degree == 1, not welded to an on-road lane) are candidates.
    offstreet_ep_grid: dict[tuple[int, int], list[tuple[float, float, int, int]]] = defaultdict(list)
    offstreet_feats: list[tuple[int, list[list[float]]]] = []
    for f_idx, feat in enumerate(passthrough):
        props = feat.get("properties") or {}
        cat = str(props.get("route_category") or "")
        if cat not in ("paths", "featured", "connectors"):
            continue
        geom = feat.get("geometry") or {}
        if geom.get("type") != "LineString":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        for end_i, pt in ((0, coords[0]), (1, coords[-1])):
            lon, lat = float(pt[0]), float(pt[1])
            cx = int(math.floor(lon / _EP_CELL_DEG))
            cy = int(math.floor(lat / _EP_CELL_DEG))
            offstreet_ep_grid[(cx, cy)].append((lon, lat, f_idx, end_i))
        if cat in ("paths", "featured") and str(props.get("source_region") or "").strip().lower() != "official_loop":
            offstreet_feats.append((f_idx, coords))

    if not offstreet_feats:
        return 0

    snapped_ep_grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
    for rec in snapped_records:
        geom = (rec.get("feature") or {}).get("geometry") or {}
        if geom.get("type") != "LineString":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        for pt in (coords[0], coords[-1]):
            lon, lat = float(pt[0]), float(pt[1])
            snapped_ep_grid[(int(math.floor(lon / _EP_CELL_DEG)), int(math.floor(lat / _EP_CELL_DEG)))].append((lon, lat))

    def _has_neighbor(lon: float, lat: float, self_f_idx: int, self_end_i: int) -> bool:
        mx, my = _meters_per_deg(lat)
        cx = int(math.floor(lon / _EP_CELL_DEG))
        cy = int(math.floor(lat / _EP_CELL_DEG))
        snap2 = endpoint_snap_m * endpoint_snap_m
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for olon, olat, of_idx, oend_i in offstreet_ep_grid.get((cx + dx, cy + dy), ()):
                    if of_idx == self_f_idx and oend_i == self_end_i:
                        continue
                    if ((olon - lon) * mx) ** 2 + ((olat - lat) * my) ** 2 <= snap2:
                        return True
                for slon, slat in snapped_ep_grid.get((cx + dx, cy + dy), ()):
                    if ((slon - lon) * mx) ** 2 + ((slat - lat) * my) ** 2 <= 4.0:
                        return True
        return False

    # Collect degree-1 candidate endpoints: (f_idx, end_i, lon, lat)
    cand_eps: list[tuple[int, int, float, float]] = []
    for f_idx, coords in offstreet_feats:
        for end_i, pt in ((0, coords[0]), (1, coords[-1])):
            lon, lat = float(pt[0]), float(pt[1])
            if not _has_neighbor(lon, lat, f_idx, end_i):
                cand_eps.append((f_idx, end_i, lon, lat))

    if not cand_eps:
        return 0

    # 2-3. Determine which candidate endpoints lie inside road pavement and prepare outer curb lookup.
    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    if use_rust_index:
        inside_flags = curb_index.points_inside_road_pavement(
            [(lon, lat) for _f_idx, _end_i, lon, lat in cand_eps]
        )
        inside_cands = [cand_i for cand_i, flag in enumerate(inside_flags) if flag]
        if not inside_cands:
            return 0
    else:
        _Y_BAND = 0.00025
        ep_by_y: dict[int, list[tuple[int, float, float]]] = defaultdict(list)
        active_coarse: set[tuple[int, int]] = set()
        for cand_i, (_f_idx, _end_i, lon, lat) in enumerate(cand_eps):
            ep_by_y[int(math.floor(lat / _Y_BAND))].append((cand_i, lon, lat))
            for cell in _grid_cells_for_bbox(lon, lat, lon, lat, _COARSE_CELL_DEG, pad_cells=1):
                active_coarse.add(cell)

        ep_inside_polys: list[set[int]] = [set() for _ in range(len(cand_eps))]
        raw_segs: list[tuple[float, float, float, float, int, tuple]] = []
        key_polys: dict[tuple, set[int]] = defaultdict(set)

        for poly_idx, pfeat in enumerate(pavement_features):
            kind = (pfeat.get("properties") or {}).get("pave_kind")
            if kind not in _ROAD_PAVE_KINDS:
                continue
            for ring in _iter_polygon_rings(pfeat.get("geometry") or {}):
                n = len(ring)
                for i in range(n - 1):
                    p1 = ring[i]
                    p2 = ring[i + 1]
                    x1, y1 = float(p1[0]), float(p1[1])
                    x2, y2 = float(p2[0]), float(p2[1])
                    if x1 == x2 and y1 == y2:
                        continue
                    if y1 < y2:
                        min_y, max_y = y1, y2
                    else:
                        min_y, max_y = y2, y1
                    max_x = x2 if x1 < x2 else x1
                    min_x = x1 if x1 < x2 else x2

                    # Even-odd horizontal ray-cast for candidate endpoints in matching y-bands
                    if y1 != y2:
                        yb0 = int(math.floor(min_y / _Y_BAND))
                        yb1 = int(math.floor(max_y / _Y_BAND))
                        inv_dy = (x2 - x1) / (y2 - y1)
                        for yb in range(yb0, yb1 + 1):
                            bucket = ep_by_y.get(yb)
                            if not bucket:
                                continue
                            for cand_i, px, py in bucket:
                                if px <= max_x and ((y1 > py) != (y2 > py)):
                                    if px < inv_dy * (py - y1) + x1:
                                        s = ep_inside_polys[cand_i]
                                        if poly_idx in s:
                                            s.remove(poly_idx)
                                        else:
                                            s.add(poly_idx)

                    # Index boundary segments near candidate endpoints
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
                    if touches:
                        k1 = (round(x1, 6), round(y1, 6))
                        k2 = (round(x2, 6), round(y2, 6))
                        canon = (k1, k2) if k1 <= k2 else (k2, k1)
                        key_polys[canon].add(poly_idx)
                        raw_segs.append((x1, y1, x2, y2, poly_idx, canon))

        inside_cands = [cand_i for cand_i in range(len(cand_eps)) if ep_inside_polys[cand_i]]
        if not inside_cands:
            return 0

        # 3. Build fine spatial grid of outer curb segments (shared internal seams between abutting
        #    corridors or between a corridor and its enclosed median cancel cleanly).
        for x1, y1, x2, y2, _poly_idx, canon in raw_segs:
            if len(key_polys[canon]) >= 2:
                continue
            min_x = x1 if x1 < x2 else x2
            max_x = x2 if x1 < x2 else x1
            min_y = y1 if y1 < y2 else y2
            max_y = y2 if y1 < y2 else y1
            seg = (x1, y1, x2, y2)
            for fcell in _grid_cells_for_bbox(min_x, min_y, max_x, max_y, _FINE_CELL_DEG):
                curb_grid[fcell].append(seg)

        if not curb_grid:
            return 0

    # 4. Walk backward from each inside terminal endpoint up to max_trim_m and collect candidate
    #    curb-boundary crossings along with a probe point 0.45 m past the crossing to verify exit.
    #    cand_hits[cand_i] = [(dist_from_end, walk_seg_idx, qx, qy, out_x, out_y), ...]
    cand_hits: dict[int, list[tuple[float, int, float, float, float, float]]] = {}
    probe_pts: list[tuple[int, int, float, float]] = []  # (cand_i, hit_idx, out_x, out_y)

    for cand_i in inside_cands:
        f_idx, end_i, _lon, _lat = cand_eps[cand_i]
        orig_coords = passthrough[f_idx]["geometry"]["coordinates"]
        walk_coords = orig_coords if end_i == 0 else list(reversed(orig_coords))
        walked_m = 0.0
        hits: list[tuple[float, int, float, float, float, float]] = []

        for seg_idx in range(len(walk_coords) - 1):
            ax, ay = float(walk_coords[seg_idx][0]), float(walk_coords[seg_idx][1])
            bx, by = float(walk_coords[seg_idx + 1][0]), float(walk_coords[seg_idx + 1][1])
            mx, my = _meters_per_deg(0.5 * (ay + by))
            seg_len = math.hypot((bx - ax) * mx, (by - ay) * my)
            if seg_len <= 1e-6:
                continue
            rem_budget = max_trim_m - walked_m
            if rem_budget <= 0.0:
                break
            max_t = 1.0 if seg_len <= rem_budget else (rem_budget / seg_len)
            ex = ax + (bx - ax) * max_t
            ey = ay + (by - ay) * max_t
            min_x = ax if ax < ex else ex
            max_x = ex if ax < ex else ax
            min_y = ay if ay < ey else ey
            max_y = ey if ay < ey else ay

            if use_rust_index:
                cand_curbs = curb_index.road_outer_curbs_in_bbox(min_x, min_y, max_x, max_y)
            else:
                seen_segs: set[tuple[float, float, float, float]] = set()
                cand_curbs = []
                for fcell in _grid_cells_for_bbox(min_x, min_y, max_x, max_y, _FINE_CELL_DEG):
                    for cseg in curb_grid.get(fcell, ()):
                        if cseg not in seen_segs:
                            seen_segs.add(cseg)
                            cand_curbs.append(cseg)

            for cseg in cand_curbs:
                t = _seg_seg_intersect_t(ax, ay, ex, ey, cseg[0], cseg[1], cseg[2], cseg[3])
                if t is None:
                    continue
                t_full = t * max_t
                dist_from_end = walked_m + t_full * seg_len
                if dist_from_end < 0.25 or dist_from_end > max_trim_m:
                    continue
                qx = ax + (bx - ax) * t_full
                qy = ay + (by - ay) * t_full
                # Step 0.45 m further along the backward walk to verify we truly exited pavement
                # (filters out any vertex-subdivided internal seams between abutting corridors).
                step_t = min(1.0, t_full + 0.45 / seg_len)
                out_x = ax + (bx - ax) * step_t
                out_y = ay + (by - ay) * step_t
                hits.append((dist_from_end, seg_idx, qx, qy, out_x, out_y))

            walked_m += seg_len
            if walked_m >= max_trim_m:
                break

        if hits:
            hits.sort(key=lambda item: item[0])
            cand_hits[cand_i] = hits
            for h_idx, h in enumerate(hits):
                probe_pts.append((cand_i, h_idx, h[4], h[5]))

    if not probe_pts:
        return 0

    # 5. Pass 2: verify which probe points actually exited all road pavement polygons.
    if use_rust_index:
        probe_inside_flags = curb_index.points_inside_road_pavement(
            [(ox, oy) for _cand_i, _h_idx, ox, oy in probe_pts]
        )
        valid_hit_for_cand: dict[int, tuple[float, int, float, float]] = {}
        for p_i, (cand_i, h_idx, _ox, _oy) in enumerate(probe_pts):
            if not probe_inside_flags[p_i] and cand_i not in valid_hit_for_cand:
                h = cand_hits[cand_i][h_idx]
                valid_hit_for_cand[cand_i] = (h[0], h[1], h[2], h[3])
    else:
        probe_by_y: dict[int, list[tuple[int, float, float]]] = defaultdict(list)
        for p_i, (_cand_i, _h_idx, ox, oy) in enumerate(probe_pts):
            probe_by_y[int(math.floor(oy / _Y_BAND))].append((p_i, ox, oy))
        probe_inside_polys: list[set[int]] = [set() for _ in range(len(probe_pts))]

        for poly_idx, pfeat in enumerate(pavement_features):
            kind = (pfeat.get("properties") or {}).get("pave_kind")
            if kind not in _ROAD_PAVE_KINDS:
                continue
            for ring in _iter_polygon_rings(pfeat.get("geometry") or {}):
                n = len(ring)
                for i in range(n - 1):
                    p1 = ring[i]
                    p2 = ring[i + 1]
                    x1, y1 = float(p1[0]), float(p1[1])
                    x2, y2 = float(p2[0]), float(p2[1])
                    if y1 == y2:
                        continue
                    if y1 < y2:
                        min_y, max_y = y1, y2
                    else:
                        min_y, max_y = y2, y1
                    max_x = x2 if x1 < x2 else x1
                    yb0 = int(math.floor(min_y / _Y_BAND))
                    yb1 = int(math.floor(max_y / _Y_BAND))
                    inv_dy = (x2 - x1) / (y2 - y1)
                    for yb in range(yb0, yb1 + 1):
                        bucket = probe_by_y.get(yb)
                        if not bucket:
                            continue
                        for p_i, px, py in bucket:
                            if px <= max_x and ((y1 > py) != (y2 > py)):
                                if px < inv_dy * (py - y1) + x1:
                                    s = probe_inside_polys[p_i]
                                    if poly_idx in s:
                                        s.remove(poly_idx)
                                    else:
                                        s.add(poly_idx)

        # Pick the nearest exiting curb hit per (f_idx, end_i)
        valid_hit_for_cand = {}
        for p_i, (cand_i, h_idx, _ox, _oy) in enumerate(probe_pts):
            if not probe_inside_polys[p_i] and cand_i not in valid_hit_for_cand:
                h = cand_hits[cand_i][h_idx]
                valid_hit_for_cand[cand_i] = (h[0], h[1], h[2], h[3])

    if not valid_hit_for_cand:
        return 0

    # Group trims by feature index so dual-ended trims apply cleanly
    trims_by_feat: dict[int, dict[int, tuple[float, int, float, float]]] = defaultdict(dict)
    for cand_i, hit_info in valid_hit_for_cand.items():
        f_idx, end_i, _lon, _lat = cand_eps[cand_i]
        trims_by_feat[f_idx][end_i] = hit_info

    def _line_len_m(pts: list[list[float]]) -> float:
        tot = 0.0
        for a, b in zip(pts, pts[1:]):
            mx, my = _meters_per_deg(0.5 * (float(a[1]) + float(b[1])))
            tot += math.hypot((float(b[0]) - float(a[0])) * mx, (float(b[1]) - float(a[1])) * my)
        return tot

    trimmed_count = 0
    for f_idx, end_map in trims_by_feat.items():
        feat = passthrough[f_idx]
        coords = [list(p) for p in feat["geometry"]["coordinates"]]
        total_len = _line_len_m(coords)
        start_trim = end_map.get(0)
        end_trim = end_map.get(1)
        trim_sum = (start_trim[0] if start_trim else 0.0) + (end_trim[0] if end_trim else 0.0)
        if total_len - trim_sum < min_remaining_m:
            continue

        new_coords = coords
        # Apply end_i == 1 first (does not shift prefix indices for end_i == 0)
        if end_trim is not None:
            _dist, rev_seg_idx, qx, qy = end_trim
            # In reversed coordinates, rev_seg_idx goes from (n-1-rev_seg_idx) -> (n-2-rev_seg_idx)
            keep_until = len(new_coords) - 1 - rev_seg_idx
            new_coords = new_coords[:keep_until] + [[round(qx, 6), round(qy, 6)]]
        if start_trim is not None:
            _dist, seg_idx, qx, qy = start_trim
            # seg_idx goes from seg_idx -> seg_idx+1; keep from seg_idx+1 onward
            if seg_idx + 1 < len(new_coords):
                new_coords = [[round(qx, 6), round(qy, 6)]] + new_coords[seg_idx + 1 :]

        if len(new_coords) >= 2 and _line_len_m(new_coords) >= min_remaining_m:
            passthrough[f_idx] = {
                **feat,
                "geometry": {"type": "LineString", "coordinates": new_coords},
            }
            trimmed_count += 1

    return trimmed_count


def prepare_curb_snapped_bike_features(
    bike_features: list[dict],
    pavement_features: list[dict],
    *,
    marking_features: list[dict] | None = None,
    curb_index: object | None = None,
) -> tuple[list[dict], dict]:
    """Emit curb-snapped z15+ dedicated/protected bike lanes while keeping z8-z14 centerlines intact."""
    curb_grid = curb_index if curb_index is not None else _build_curb_segment_index(pavement_features, bike_features)
    marking_grid = _build_lane_marking_index(marking_features)
    aerial_throats = _build_aerial_intersection_throats(marking_features)
    passthrough: list[dict] = []
    directed_pieces: list[dict] = []
    sharrow_pieces: list[dict] = []
    centered_sharrow_pieces: list[dict] = []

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
                    rev_props = dict(props)
                    p_r = rev_props.get("has_parking_right")
                    p_l = rev_props.get("has_parking_left")
                    if p_l is not None:
                        rev_props["has_parking_right"] = p_l
                    else:
                        rev_props.pop("has_parking_right", None)
                    if p_r is not None:
                        rev_props["has_parking_left"] = p_r
                    else:
                        rev_props.pop("has_parking_left", None)
                    sharrow_pieces.append({
                        "coords": [list(pt[:2]) for pt in reversed(line)],
                        "props": rev_props,
                        "tip": dict(tip),
                        "orig_minzoom": orig_minzoom,
                        "chain_key": s_chain_key,
                    })
            continue

        if _is_centered_sharrow_candidate(feat):
            props = feat.get("properties") or {}
            tip = dict(feat.get("tippecanoe") or {})
            orig_minzoom = int(tip.get("minzoom", 12))
            lines = _extract_linestrings(feat.get("geometry") or {})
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
            c_chain_key = ("sharrow_centered", int(props.get("bike_tier") or 4))
            for line in lines:
                centered_sharrow_pieces.append({
                    "coords": [list(pt[:2]) for pt in line],
                    "props": dict(props),
                    "tip": dict(tip),
                    "orig_minzoom": orig_minzoom,
                    "chain_key": c_chain_key,
                })
            continue

        if not _is_curb_snap_candidate(feat):
            # Clip separate_cycleway protected lines AND any non-curb-snapped z15+ bike lanes
            # (e.g. unconflated GIS intersection stubs) cleanly outside aerial bike-crossing throats.
            props = feat.get("properties") or {}
            tip = dict(feat.get("tippecanoe") or {})
            is_sep_cycleway = bool(props.get("separate_cycleway"))
            sub_low = str(props.get("onroad_subtype") or "").strip().lower()
            cat_low = str(props.get("route_category") or "").strip().lower()
            is_onroad_lane = (
                sub_low in ("lane", "protected", "quiet_route")
                or cat_low in ("protected", "lanes")
                or (cat_low == "designated" and sub_low != "sharrow")
            )
            if (
                aerial_throats
                and (is_sep_cycleway or is_onroad_lane)
                and not props.get("divided_overview")
                and (tip.get("maxzoom") is None or int(tip["maxzoom"]) >= 15)
            ):
                lines = _extract_linestrings(feat.get("geometry") or {})
                clipped_lines: list[list[list[float]]] = []
                any_clipped = False
                for ln in lines:
                    c_segs, did_c = _clip_line_outside_throats(
                        [list(pt[:2]) for pt in ln],
                        aerial_throats,
                        require_bike_throat=False,
                        planes_key="planes",
                    )
                    if did_c:
                        any_clipped = True
                    clipped_lines.extend(c_segs)
                if any_clipped:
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
    sep_connects = _connect_lanes_to_separate_cycleways(
        snapped_records, passthrough, aerial_throats=aerial_throats
    )
    curb_cut_trims = _trim_terminating_paths_at_curb_cut(
        passthrough, pavement_features, snapped_records, curb_index=curb_grid
    )

    chained_sharrows, _sh_merges = _chain_directed_curb_pieces(sharrow_pieces)
    sharrow_records: list[dict] = []
    for pc in chained_sharrows:
        s_line, hws, _used_pave = snap_polyline_to_travel_lane(
            pc["coords"], pc["props"], curb_grid, marking_grid=marking_grid
        )
        if len(s_line) < 2:
            continue
        new_props = dict(pc["props"])
        new_props["lane_side"] = "right"
        new_props["sharrow_lane"] = True
        new_props["width_m"] = round(2.0 * float(median(hws)), 2)
        new_tip = {**pc["tip"], "minzoom": max(15, int(pc["orig_minzoom"]))}
        new_tip.pop("maxzoom", None)
        sharrow_records.append({
            "feature": {
                "type": "Feature",
                "properties": new_props,
                "geometry": {"type": "LineString", "coordinates": s_line},
                "tippecanoe": new_tip,
            },
            "half_widths": hws,
            "orig_start_key": pc["orig_start_key"],
            "orig_end_key": pc["orig_end_key"],
        })

    chained_centered, _ = _chain_directed_curb_pieces(centered_sharrow_pieces)
    for pc in chained_centered:
        s_line, hws = _measure_centered_sharrow_ribbon(
            pc["coords"], pc["props"], curb_grid, marking_grid=marking_grid
        )
        if len(s_line) < 2:
            continue
        new_props = dict(pc["props"])
        new_props["width_m"] = round(2.0 * float(median(hws)), 2)
        new_tip = {**pc["tip"], "minzoom": max(15, int(pc["orig_minzoom"]))}
        new_tip.pop("maxzoom", None)
        sharrow_records.append({
            "feature": {
                "type": "Feature",
                "properties": new_props,
                "geometry": {"type": "LineString", "coordinates": s_line},
                "tippecanoe": new_tip,
            },
            "half_widths": hws,
            "orig_start_key": pc["orig_start_key"],
            "orig_end_key": pc["orig_end_key"],
        })

    if sharrow_records:
        _weld_shared_node_endpoints(sharrow_records, max_weld_m=4.5, smooth_taper=False)
        _blend_adjacent_sharrow_widths(sharrow_records)
    sharrow_lane_tapers = _taper_sharrows_into_lanes(
        sharrow_records, snapped_records, aerial_throats=aerial_throats
    )

    # Clip all z15+ curb-snapped bike lanes cleanly outside major crosswalk throats (both aerial
    # and clustered OSM multi-crosswalk intersections so intersection boxes stay clean inside),
    # then feed/taper approaching lanes smoothly into aerial green bike_merge_zones instead of
    # drawing on top of them.
    final_snapped: list[dict] = []
    throat_lane_clips = 0
    for rec in snapped_records:
        f = rec["feature"]
        if aerial_throats and str((f.get("properties") or {}).get("onroad_subtype") or "") in ("lane", "protected"):
            c_segs, did_c = _clip_line_outside_throats(
                f["geometry"]["coordinates"],
                aerial_throats,
                require_bike_throat=False,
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

    merge_zone_tapers = _taper_lanes_into_bike_merge_zones(final_snapped, marking_features)

    final_sharrows: list[dict] = []
    sharrow_polygons: list[dict] = []
    throat_sharrow_clips = 0
    for rec in sharrow_records:
        f = rec["feature"]
        sc = f["geometry"]["coordinates"]
        hws = rec["half_widths"]
        if aerial_throats:
            clipped_pairs, did_c = _clip_line_and_widths_outside_throats(
                sc,
                hws,
                aerial_throats,
                require_bike_throat=False,
                planes_key="sharrow_planes",
            )
            if did_c:
                throat_sharrow_clips += 1
        else:
            clipped_pairs = [(sc, hws)]

        for c_seg, c_hws in clipped_pairs:
            med_w = round(2.0 * float(median(c_hws)), 2) if c_hws else float((f.get("properties") or {}).get("width_m") or _SHARROW_STD_LANE_WIDTH_M)
            line_props = {**(f.get("properties") or {}), "width_m": med_w}
            final_sharrows.append({
                **f,
                "properties": line_props,
                "geometry": {"type": "LineString", "coordinates": c_seg},
            })
            poly_rings = _build_sharrow_ribbon_polygon(c_seg, c_hws)
            if poly_rings is not None:
                poly_props = {
                    "route_category": "designated",
                    "onroad_subtype": "sharrow",
                    "bike_tier": int(line_props.get("bike_tier") or 4),
                    "sharrow_polygon": True,
                    "width_m": med_w,
                }
                poly_tip = {**(f.get("tippecanoe") or {}), "minzoom": 15}
                poly_tip.pop("maxzoom", None)
                sharrow_polygons.append({
                    "type": "Feature",
                    "properties": poly_props,
                    "geometry": {"type": "Polygon", "coordinates": poly_rings},
                    "tippecanoe": poly_tip,
                })

    out = passthrough + final_snapped + final_sharrows + sharrow_polygons
    stats = {
        "curb_snapped_features": len(final_snapped),
        "curb_snapped_from_pavement": from_pavement,
        "curb_snapped_fallback": from_fallback,
        "curb_chains_merged": pre_merges,
        "curb_endpoints_welded": post_welds,
        "curb_t_overshoots_trimmed": t_trims,
        "separate_cycleway_connections": sep_connects,
        "path_curb_cut_trims": curb_cut_trims,
        "bike_merge_zone_tapers": merge_zone_tapers,
        "sharrow_lane_features": len(final_sharrows),
        "sharrow_polygon_features": len(sharrow_polygons),
        "sharrow_lane_tapers": sharrow_lane_tapers,
        "aerial_throats_indexed": len(aerial_throats),
        "aerial_throat_lane_clips": throat_lane_clips,
        "aerial_throat_sharrow_clips": throat_sharrow_clips,
        "indexed_curb_cells": len(curb_grid),
    }
    return out, stats
