"""High-zoom Apple-Maps-style road lane markings, turn-lane arrows, and crosswalks.

Generates a lightweight ``road_markings`` vector-tile layer (``z15``, overzoomed
smoothly to ``z20``) from our cached Front Range OSM road network and surveyed
DRCOG pavement curbs:

- ``center_yellow``: double-yellow centerline (or dual lines flanking a center
  two-way left-turn lane) on undivided 2-way arterials/collectors.
- ``lane_dash``: dashed white lane dividers between same-direction travel lanes,
  trimmed cleanly back from real cross-street intersections.
- ``lane_solid``: solid white turn-pocket divider near intersection approaches.
- ``turn_arrow``: meter-accurate vector turn-lane arrows (``left``, ``through``,
  ``right``, ``through;right``, ``left;through``, ``merge_to_left``, etc.)
  centered inside each lane before the stop bar — zero font/collision drops.
- ``crosswalk``: marked/signalized OSM crosswalk centerlines rendered with
  ground-proportional zebra dash strokes.
"""

from __future__ import annotations

from collections import defaultdict
import glob
import json
import math
import os
from statistics import median

from .pavement import (
    _FINE_CELL_DEG,
    _build_curb_segment_index,
    _compute_vertex_tangents,
    _grid_cells_for_bbox,
    _meters_per_deg,
    _raycast_curb_distance,
    _resample_polyline_local,
    _smooth_curb_distances,
)

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MARKINGS_LAYER_NAME = "road_markings"
MARKINGS_MIN_ZOOM = 15
MARKINGS_MAX_ZOOM = 15

# Road classes that receive painted lane markings (skip residential/service to keep map clean)
_MARKED_HIGHWAYS = frozenset({
    "motorway",
    "trunk",
    "primary",
    "secondary",
    "tertiary",
    "unclassified",
})
_ALL_ROAD_HIGHWAYS = _MARKED_HIGHWAYS | frozenset({
    "motorway_link",
    "trunk_link",
    "primary_link",
    "secondary_link",
    "tertiary_link",
    "residential",
    "living_street",
})

_DEFAULT_OSM_GLOBS = (
    "boulder_osm_data.json",
    "broomfield_osm_data.json",
    "front_range_corridor_osm_data.json",
)

_BIKE_LANE_TAGS = frozenset({"lane", "track", "opposite_lane", "opposite_track", "buffered_lane"})
_MARKED_CROSSING_VALUES = frozenset({"marked", "zebra", "traffic_signals", "uncontrolled"})
_LANE_WIDTH_DEFAULT_M = 3.25
_MIN_LANE_WIDTH_M = 2.25
_MAX_LANE_WIDTH_M = 4.5
_CURB_GUTTER_M = 0.35
_BIKE_LANE_RESERVE_M = 1.65


def default_osm_paths(backend_dir: str = BACKEND_DIR) -> list[str]:
    paths: list[str] = []
    for name in _DEFAULT_OSM_GLOBS:
        p = os.path.join(backend_dir, name)
        if os.path.isfile(p):
            paths.append(p)
    return paths


def _parse_int_tag(val) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    # Handle occasional "2;3" or "2.0"
    if ";" in s:
        s = s.split(";", 1)[0].strip()
    try:
        n = int(round(float(s)))
        return n if 0 <= n <= 12 else None
    except ValueError:
        return None


def _has_bike_lane_on_side(tags: dict, side: str) -> bool:
    for key in (f"cycleway:{side}", "cycleway:both", "cycleway"):
        val = str(tags.get(key) or "").strip().lower()
        if val in _BIKE_LANE_TAGS:
            return True
    return False


def _parse_turn_lanes(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    parts = [p.strip().lower() for p in str(raw).split("|")]
    if not parts or all(p in ("", "none") for p in parts):
        return None
    return parts


def _is_oneway(tags: dict) -> int:
    """Return +1 for forward oneway, -1 for reverse oneway, 0 for two-way."""
    ow = str(tags.get("oneway") or "").strip().lower()
    if ow in ("yes", "true", "1"):
        return 1
    if ow == "-1":
        return -1
    if ow in ("no", "false", "0"):
        return 0
    hw = str(tags.get("highway") or "").strip().lower()
    if hw in ("motorway", "motorway_link"):
        return 1
    if str(tags.get("junction") or "").strip().lower() == "roundabout":
        return 1
    return 0


def _load_osm_elements(osm_paths: list[str] | None = None, osm_data: dict | None = None) -> tuple[dict[int, tuple[float, float]], list[dict]]:
    nodes: dict[int, tuple[float, float]] = {}
    ways_by_id: dict[int, dict] = {}

    sources = []
    if osm_data is not None:
        sources.append(osm_data)
    else:
        for path in (osm_paths or default_osm_paths()):
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as handle:
                    sources.append(json.load(handle))

    for data in sources:
        for el in data.get("elements") or []:
            etype = el.get("type")
            if etype == "node":
                nid = el.get("id")
                lon = el.get("lon")
                lat = el.get("lat")
                if nid is not None and lon is not None and lat is not None:
                    nodes[int(nid)] = (float(lon), float(lat))
            elif etype == "way":
                wid = el.get("id")
                if wid is not None and int(wid) not in ways_by_id:
                    ways_by_id[int(wid)] = el

    return nodes, list(ways_by_id.values())


def _find_intersection_nodes(
    nodes: dict[int, tuple[float, float]],
    ways: list[dict],
) -> dict[int, float]:
    """Identify true road-intersection nodes and map each to its stop-bar setback (meters).

    Nodes where only 2 collinear ways meet (e.g., mid-block lane-count transitions)
    are NOT treated as intersections so lane dividers remain continuous across them.
    """
    node_dirs: dict[int, list[tuple[float, float, str]]] = defaultdict(list)

    for w in ways:
        tags = w.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        if hw not in _ALL_ROAD_HIGHWAYS:
            continue
        if str(tags.get("tunnel") or "").strip().lower() == "yes":
            continue
        nds = w.get("nodes") or []
        if len(nds) < 2:
            continue
        for idx, nid in enumerate(nds):
            pt = nodes.get(int(nid))
            if pt is None:
                continue
            mx, my = _meters_per_deg(pt[1])
            for nb_idx in (idx - 1, idx + 1):
                if 0 <= nb_idx < len(nds):
                    nb = nodes.get(int(nds[nb_idx]))
                    if nb is None:
                        continue
                    dx = (nb[0] - pt[0]) * mx
                    dy = (nb[1] - pt[1]) * my
                    d = math.hypot(dx, dy)
                    if d > 1e-3:
                        node_dirs[int(nid)].append((dx / d, dy / d, hw))

    intersections: dict[int, float] = {}
    for nid, dirs in node_dirs.items():
        if len(dirs) < 3:
            continue
        # Check whether any pair of incident branches forms a transverse crossing (> 35 deg)
        is_transverse = False
        max_hw_major = False
        for i in range(len(dirs)):
            tx1, ty1, hw1 = dirs[i]
            if hw1 in ("motorway", "trunk", "primary", "secondary"):
                max_hw_major = True
            for j in range(i + 1, len(dirs)):
                tx2, ty2, _hw2 = dirs[j]
                if abs(tx1 * tx2 + ty1 * ty2) < 0.80:
                    is_transverse = True
        if is_transverse:
            intersections[nid] = 14.0 if max_hw_major else 8.5
    return intersections


def _slice_local_polyline(
    pts: list[tuple[float, float]],
    cum: list[float],
    s0: float,
    s1: float,
) -> list[tuple[float, float]]:
    if s1 <= s0 + 0.5 or len(pts) < 2:
        return []
    out: list[tuple[float, float]] = []
    n = len(pts)

    def _interp(s_target: float) -> tuple[float, float]:
        if s_target <= 0.0:
            return pts[0]
        if s_target >= cum[-1]:
            return pts[-1]
        for k in range(n - 1):
            if cum[k] <= s_target <= cum[k + 1]:
                span = max(1e-6, cum[k + 1] - cum[k])
                frac = (s_target - cum[k]) / span
                return (
                    pts[k][0] + (pts[k + 1][0] - pts[k][0]) * frac,
                    pts[k][1] + (pts[k + 1][1] - pts[k][1]) * frac,
                )
        return pts[-1]

    out.append(_interp(s0))
    for k in range(n):
        if s0 + 0.15 < cum[k] < s1 - 0.15:
            out.append(pts[k])
    out.append(_interp(s1))
    return out


def _sample_at_s(
    pts: list[tuple[float, float]],
    cum: list[float],
    tangents: list[tuple[float, float]],
    s_target: float,
) -> tuple[tuple[float, float], tuple[float, float]]:
    if s_target <= 0.0:
        return pts[0], tangents[0]
    if s_target >= cum[-1]:
        return pts[-1], tangents[-1]
    for k in range(len(pts) - 1):
        if cum[k] <= s_target <= cum[k + 1]:
            span = max(1e-6, cum[k + 1] - cum[k])
            frac = (s_target - cum[k]) / span
            px = pts[k][0] + (pts[k + 1][0] - pts[k][0]) * frac
            py = pts[k][1] + (pts[k + 1][1] - pts[k][1]) * frac
            dx = pts[k + 1][0] - pts[k][0]
            dy = pts[k + 1][1] - pts[k][1]
            d = math.hypot(dx, dy)
            t = (dx / d, dy / d) if d > 1e-6 else tangents[k]
            return (px, py), t
    return pts[-1], tangents[-1]


def _offset_local_to_lonlat(
    pts: list[tuple[float, float]],
    tangents: list[tuple[float, float]],
    offsets_r: list[float],
    lon0: float,
    lat0: float,
    mx: float,
    my: float,
) -> list[list[float]]:
    """Offset local polyline by signed right-normal distances (positive = right, negative = left)."""
    out: list[list[float]] = []
    for (px, py), (tx, ty), off_r in zip(pts, tangents, offsets_r):
        nx, ny = ty, -tx
        ox = px + nx * off_r
        oy = py + ny * off_r
        out.append([round(lon0 + ox / mx, 6), round(lat0 + oy / my, 6)])
    return out


def _build_turn_arrow_strokes(
    cx: float,
    cy: float,
    tx: float,
    ty: float,
    turn_spec: str,
    lon0: float,
    lat0: float,
    mx: float,
    my: float,
) -> list[list[list[float]]]:
    """Build crisp real-world meter-scale vector strokes for an OSM turn:lanes spec.

    Local frame: ``f`` = forward along travel (``T``), ``r`` = right of travel (``(ty, -tx)``).
    Arrow occupies ~3.4 m along the lane and ~1.5 m across the lane.
    """
    tokens = {tok.strip() for tok in turn_spec.split(";") if tok.strip()}
    tokens.discard("none")
    if not tokens:
        return []

    nx, ny = ty, -tx

    def _to_ll(f_m: float, r_m: float) -> list[float]:
        x = cx + tx * f_m + nx * r_m
        y = cy + ty * f_m + ny * r_m
        return [round(lon0 + x / mx, 6), round(lat0 + y / my, 6)]

    def _stroke(local_pts: list[tuple[float, float]]) -> list[list[float]]:
        return [_to_ll(f_m, r_m) for f_m, r_m in local_pts]

    strokes: list[list[list[float]]] = []
    has_through = "through" in tokens
    has_left = "left" in tokens or "sharp_left" in tokens
    has_right = "right" in tokens or "sharp_right" in tokens
    has_slight_left = "slight_left" in tokens or "merge_to_left" in tokens
    has_slight_right = "slight_right" in tokens or "merge_to_right" in tokens
    has_reverse = "reverse" in tokens

    if not any((has_through, has_left, has_right, has_slight_left, has_slight_right, has_reverse)):
        return []

    # Base vertical stem
    if has_through:
        strokes.append(_stroke([(-1.7, 0.0), (1.7, 0.0)]))
        strokes.append(_stroke([(1.05, -0.52), (1.7, 0.0), (1.05, 0.52)]))
    else:
        strokes.append(_stroke([(-1.7, 0.0), (0.35, 0.0)]))

    if has_left:
        # Smooth 90° left turn branch + arrowhead
        strokes.append(_stroke([(0.0, 0.0), (0.65, -0.15), (0.95, -0.55), (0.95, -1.05)]))
        strokes.append(_stroke([(1.40, -0.60), (0.95, -1.05), (0.50, -0.60)]))

    if has_right:
        strokes.append(_stroke([(0.0, 0.0), (0.65, 0.15), (0.95, 0.55), (0.95, 1.05)]))
        strokes.append(_stroke([(1.40, 0.60), (0.95, 1.05), (0.50, 0.60)]))

    if has_slight_left:
        strokes.append(_stroke([(-0.1, 0.0), (1.35, -0.78)]))
        strokes.append(_stroke([(0.68, -0.82), (1.35, -0.78), (1.10, -0.18)]))

    if has_slight_right:
        strokes.append(_stroke([(-0.1, 0.0), (1.35, 0.78)]))
        strokes.append(_stroke([(0.68, 0.82), (1.35, 0.78), (1.10, 0.18)]))

    if has_reverse:
        # U-turn hook on the left
        strokes.append(_stroke([(0.1, 0.0), (0.95, -0.25), (0.95, -0.85), (0.1, -0.95), (-0.55, -0.95)]))
        strokes.append(_stroke([(-0.15, -1.32), (-0.55, -0.95), (-0.15, -0.58)]))

    return strokes


def _measure_curb_half_widths(
    pts: list[tuple[float, float]],
    cum: list[float],
    tangents: list[tuple[float, float]],
    lon0: float,
    lat0: float,
    mx: float,
    my: float,
    curb_grid: dict,
    fallback_half_m: float,
) -> tuple[list[float], list[float]]:
    """Measure smooth surveyed right-curb and left-curb distances along a road polyline."""
    if not curb_grid:
        return [fallback_half_m] * len(pts), [fallback_half_m] * len(pts)

    raw_r: list[float | None] = []
    raw_l: list[float | None] = []
    for (px, py), (tx, ty) in zip(pts, tangents):
        # Right normal = (ty, -tx); Left normal = (-ty, tx)
        raw_r.append(_raycast_curb_distance(px, py, tx, ty, ty, -tx, lon0, lat0, mx, my, curb_grid))
        raw_l.append(_raycast_curb_distance(px, py, tx, ty, -ty, tx, lon0, lat0, mx, my, curb_grid))

    smooth_r, _ = _smooth_curb_distances(raw_r, cum, fallback_half_m)
    smooth_l, _ = _smooth_curb_distances(raw_l, cum, fallback_half_m)
    return smooth_r, smooth_l


def _build_road_curb_index_for_markings(
    pavement_features: list[dict],
    road_bboxes: list[tuple[float, float, float, float]],
) -> dict[tuple[int, int], list[tuple[float, float, float, float]]]:
    """Index DRCOG Corridor curb segments near arterial/collector roads."""
    if not pavement_features or not road_bboxes:
        return {}
    coarse_deg = 0.0010
    active_coarse: set[tuple[int, int]] = set()
    for min_lon, min_lat, max_lon, max_lat in road_bboxes:
        for cell in _grid_cells_for_bbox(min_lon, min_lat, max_lon, max_lat, coarse_deg, pad_cells=1):
            active_coarse.add(cell)

    curb_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    for feat in pavement_features:
        kind = (feat.get("properties") or {}).get("pave_kind")
        if kind != "corridor":
            continue
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        rings = []
        if gtype == "Polygon":
            rings = coords
        elif gtype == "MultiPolygon":
            for poly in coords:
                rings.extend(poly)
        for ring in rings:
            if not isinstance(ring, list) or len(ring) < 3:
                continue
            for i in range(len(ring) - 1):
                x1, y1 = float(ring[i][0]), float(ring[i][1])
                x2, y2 = float(ring[i + 1][0]), float(ring[i + 1][1])
                if x1 == x2 and y1 == y2:
                    continue
                min_x = x1 if x1 < x2 else x2
                max_x = x2 if x1 < x2 else x1
                min_y = y1 if y1 < y2 else y2
                max_y = y2 if y1 < y2 else y1
                cx0 = int(math.floor(min_x / coarse_deg))
                cx1 = int(math.floor(max_x / coarse_deg))
                cy0 = int(math.floor(min_y / coarse_deg))
                cy1 = int(math.floor(max_y / coarse_deg))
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


def _emit_marking(coords: list[list[float]], mark_kind: str, layer_name: str = MARKINGS_LAYER_NAME) -> dict:
    return {
        "type": "Feature",
        "properties": {"mark_kind": mark_kind},
        "geometry": {"type": "LineString", "coordinates": coords},
        "tippecanoe": {
            "layer": layer_name,
            "minzoom": MARKINGS_MIN_ZOOM,
            "maxzoom": MARKINGS_MAX_ZOOM,
        },
    }


def build_road_markings_features(
    pavement_features: list[dict] | None = None,
    *,
    osm_paths: list[str] | None = None,
    osm_data: dict | None = None,
    layer_name: str = MARKINGS_LAYER_NAME,
) -> tuple[list[dict], dict]:
    """Build Apple-Maps-style lane dividers, centerlines, turn arrows, and crosswalks."""
    nodes, ways = _load_osm_elements(osm_paths=osm_paths, osm_data=osm_data)
    if not nodes or not ways:
        return [], {"marking_features": 0}

    intersections = _find_intersection_nodes(nodes, ways)

    # First pass: gather candidate marked road ways & their bboxes for curb indexing
    road_candidates: list[tuple[dict, list[int], list[list[float]]]] = []
    road_bboxes: list[tuple[float, float, float, float]] = []
    crosswalk_candidates: list[list[list[float]]] = []

    for w in ways:
        tags = w.get("tags") or {}
        if str(tags.get("tunnel") or "").strip().lower() == "yes":
            continue
        nds = [int(n) for n in (w.get("nodes") or []) if int(n) in nodes]
        if len(nds) < 2:
            continue

        hw = str(tags.get("highway") or "").strip().lower()
        # Marked/signalized crosswalks
        is_crossing = (
            str(tags.get("footway") or "").strip().lower() == "crossing"
            or str(tags.get("cycleway") or "").strip().lower() == "crossing"
            or str(tags.get("path") or "").strip().lower() == "crossing"
        )
        if is_crossing:
            c_tag = str(tags.get("crossing") or "").strip().lower()
            c_mark = str(tags.get("crossing:markings") or "").strip().lower()
            if c_tag in _MARKED_CROSSING_VALUES or (c_mark and c_mark != "no"):
                coords = [[round(nodes[n][0], 6), round(nodes[n][1], 6)] for n in nds]
                crosswalk_candidates.append(coords)
            continue

        if hw not in _MARKED_HIGHWAYS:
            continue
        if str(tags.get("access") or "").strip().lower() == "private":
            continue
        if str(tags.get("service") or "").strip().lower() != "":
            continue

        ow = _is_oneway(tags)
        if ow == -1:
            nds = list(reversed(nds))
        coords = [[nodes[n][0], nodes[n][1]] for n in nds]
        lons = [pt[0] for pt in coords]
        lats = [pt[1] for pt in coords]
        road_bboxes.append((min(lons), min(lats), max(lons), max(lats)))
        road_candidates.append((w, nds, coords))

    curb_grid = _build_road_curb_index_for_markings(pavement_features or [], road_bboxes)

    # Spatial index of true intersection coordinates so turn arrows & lane dashes never land inside an intersection box
    inter_grid: dict[tuple[int, int], list[tuple[float, float, float]]] = defaultdict(list)
    for iid, setback_m in intersections.items():
        ipt = nodes.get(iid)
        if ipt is None:
            continue
        for cell in _grid_cells_for_bbox(ipt[0], ipt[1], ipt[0], ipt[1], _FINE_CELL_DEG):
            inter_grid[cell].append((ipt[0], ipt[1], setback_m))

    def _inside_intersection_box(lon: float, lat: float, extra_m: float = 0.0) -> bool:
        mx_i, my_i = _meters_per_deg(lat)
        for cell in _grid_cells_for_bbox(lon, lat, lon, lat, _FINE_CELL_DEG, pad_cells=1):
            for ix, iy, sb in inter_grid.get(cell, ()):
                if math.hypot((lon - ix) * mx_i, (lat - iy) * my_i) < (sb + extra_m):
                    return True
        return False

    # Dedupe arrow clusters so OSM crosswalk/midblock splits never emit back-to-back rows of arrows
    arrow_cluster_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)

    def _claim_arrow_cluster(lon: float, lat: float, tx: float, ty: float, min_spacing_m: float = 28.0) -> bool:
        mx_a, my_a = _meters_per_deg(lat)
        for cell in _grid_cells_for_bbox(lon, lat, lon, lat, _FINE_CELL_DEG, pad_cells=2):
            for ax, ay, atx, aty in arrow_cluster_grid.get(cell, ()):
                if (tx * atx + ty * aty) >= 0.75:
                    if math.hypot((lon - ax) * mx_a, (lat - ay) * my_a) < min_spacing_m:
                        return False
        for cell in _grid_cells_for_bbox(lon, lat, lon, lat, _FINE_CELL_DEG):
            arrow_cluster_grid[cell].append((lon, lat, tx, ty))
        return True

    features: list[dict] = []
    counts = defaultdict(int)

    for w, nds, coords in road_candidates:
        tags = w.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        ow = _is_oneway(tags) != 0

        lanes_total = _parse_int_tag(tags.get("lanes"))
        lanes_fwd = _parse_int_tag(tags.get("lanes:forward"))
        lanes_bwd = _parse_int_tag(tags.get("lanes:backward"))
        lanes_both = _parse_int_tag(tags.get("lanes:both_ways")) or 0

        if ow:
            n_fwd = lanes_total if lanes_total is not None else (lanes_fwd if lanes_fwd is not None else 1)
            n_bwd = 0
            n_both = 0
            if n_fwd < 1:
                continue
        else:
            if lanes_fwd is not None or lanes_bwd is not None:
                n_fwd = lanes_fwd if lanes_fwd is not None else max(1, (lanes_total or 2) - (lanes_bwd or 1) - lanes_both)
                n_bwd = lanes_bwd if lanes_bwd is not None else max(1, (lanes_total or 2) - n_fwd - lanes_both)
                n_both = min(1, lanes_both)
            elif lanes_total is not None and lanes_total >= 2:
                if lanes_total == 3 and hw in ("primary", "secondary", "tertiary"):
                    n_fwd, n_both, n_bwd = 1, 1, 1
                else:
                    n_fwd = lanes_total // 2
                    n_bwd = lanes_total - n_fwd
                    n_both = 0
            elif hw in ("primary", "secondary", "tertiary"):
                n_fwd, n_both, n_bwd = 1, 0, 1
            else:
                continue

        n_tot = n_bwd + n_both + n_fwd
        if n_tot < 1:
            continue

        tl_main = _parse_turn_lanes(tags.get("turn:lanes")) if ow else None
        tl_fwd = _parse_turn_lanes(tags.get("turn:lanes:forward")) if not ow else tl_main
        tl_bwd = _parse_turn_lanes(tags.get("turn:lanes:backward")) if not ow else None

        # Skip 1-lane oneway with no turn arrows (nothing to paint)
        if ow and n_fwd == 1 and not tl_fwd:
            continue

        mid = coords[len(coords) // 2]
        lon0, lat0 = float(mid[0]), float(mid[1])
        mx, my = _meters_per_deg(lat0)
        pts, cum = _resample_polyline_local(coords, lon0, lat0, mx, my, step_m=10.0)
        if len(pts) < 2:
            continue
        total_len = cum[-1]
        if total_len < 12.0:
            continue

        # Determine setbacks at start/end true intersections so lines stop at the stop bar
        start_setback = intersections.get(nds[0], 0.0)
        end_setback = intersections.get(nds[-1], 0.0)
        s0 = min(total_len * 0.35, start_setback)
        s1 = max(s0, total_len - min(total_len * 0.35, end_setback))

        # Measure surveyed left & right curbs along the full way
        tangents_full = _compute_vertex_tangents(pts)
        fallback_half = max(2.8, 0.5 * n_tot * _LANE_WIDTH_DEFAULT_M)
        curb_r, curb_l = _measure_curb_half_widths(
            pts, cum, tangents_full, lon0, lat0, mx, my, curb_grid, fallback_half
        )

        med_r = float(median(curb_r))
        med_l = float(median(curb_l))
        right_res = _BIKE_LANE_RESERVE_M if _has_bike_lane_on_side(tags, "right") else _CURB_GUTTER_M
        left_res = _BIKE_LANE_RESERVE_M if _has_bike_lane_on_side(tags, "left") else _CURB_GUTTER_M

        # Effective drivable span in signed right-normal coordinates [x_L, x_R]
        x_l = -(med_l - left_res)
        x_r = +(med_r - right_res)
        w_drive = x_r - x_l
        # Clamp to realistic roadway width around expected lane count so wide intersections don't distort
        expected_w = n_tot * _LANE_WIDTH_DEFAULT_M
        if w_drive < n_tot * _MIN_LANE_WIDTH_M:
            # Too narrow for this lane count -> clamp lane count or skip dividers
            w_drive = min(max(w_drive, n_tot * _MIN_LANE_WIDTH_M), expected_w)
            center_shift = 0.5 * (x_l + x_r)
            x_l = center_shift - 0.5 * w_drive
            x_r = center_shift + 0.5 * w_drive
        elif w_drive > n_tot * _MAX_LANE_WIDTH_M:
            center_shift = 0.5 * (x_l + x_r)
            w_drive = expected_w
            x_l = center_shift - 0.5 * w_drive
            x_r = center_shift + 0.5 * w_drive

        lane_w = w_drive / float(n_tot)

        # Slice polyline cleanly between intersection stop bars for painted lines
        if s1 - s0 >= 8.0:
            sub_pts = _slice_local_polyline(pts, cum, s0, s1)
            if len(sub_pts) >= 2:
                sub_t = _compute_vertex_tangents(sub_pts)
                m_n = len(sub_pts)

                if not ow:
                    # Centerline(s)
                    if n_both == 1:
                        # Dual yellow lines flanking center two-way left-turn lane
                        y_left = x_l + n_bwd * lane_w
                        y_right = x_l + (n_bwd + 1) * lane_w
                        for y_pos in (y_left, y_right):
                            features.append(_emit_marking(
                                _offset_local_to_lonlat(sub_pts, sub_t, [y_pos] * m_n, lon0, lat0, mx, my),
                                "center_yellow",
                                layer_name,
                            ))
                            counts["center_yellow"] += 1
                    else:
                        # Double yellow centerline (two parallel lines 0.24 m apart)
                        y_mid = x_l + n_bwd * lane_w
                        for dy in (-0.12, 0.12):
                            features.append(_emit_marking(
                                _offset_local_to_lonlat(sub_pts, sub_t, [y_mid + dy] * m_n, lon0, lat0, mx, my),
                                "center_yellow",
                                layer_name,
                            ))
                            counts["center_yellow"] += 1

                    # Backward same-direction lane dividers
                    for k in range(1, n_bwd):
                        y_pos = x_l + k * lane_w
                        features.append(_emit_marking(
                            _offset_local_to_lonlat(sub_pts, sub_t, [y_pos] * m_n, lon0, lat0, mx, my),
                            "lane_dash",
                            layer_name,
                        ))
                        counts["lane_dash"] += 1

                    # Forward same-direction lane dividers
                    fwd_start = x_l + (n_bwd + n_both) * lane_w
                    for k in range(1, n_fwd):
                        y_pos = fwd_start + k * lane_w
                        features.append(_emit_marking(
                            _offset_local_to_lonlat(sub_pts, sub_t, [y_pos] * m_n, lon0, lat0, mx, my),
                            "lane_dash",
                            layer_name,
                        ))
                        counts["lane_dash"] += 1
                else:
                    # One-way carriageway: n_fwd - 1 white dividers
                    for k in range(1, n_fwd):
                        y_pos = x_l + k * lane_w
                        # Solid white divider on exclusive turn pockets near approach end
                        is_pocket = False
                        if tl_fwd and len(tl_fwd) == n_fwd:
                            left_tok = tl_fwd[k - 1]
                            right_tok = tl_fwd[k]
                            if (left_tok == "left" and "left" not in right_tok) or (
                                right_tok == "right" and "right" not in left_tok
                            ):
                                is_pocket = True
                        mk = "lane_solid" if (is_pocket and (s1 - s0) <= 55.0) else "lane_dash"
                        features.append(_emit_marking(
                            _offset_local_to_lonlat(sub_pts, sub_t, [y_pos] * m_n, lon0, lat0, mx, my),
                            mk,
                            layer_name,
                        ))
                        counts[mk] += 1

        # Turn-lane arrows: forward lanes (cleanly behind the stop bar, outside any intersection box)
        if tl_fwd and len(tl_fwd) == n_fwd and total_len >= 16.0:
            arrow_positions = []
            # Place 4.5 m behind the stop bar (or ~14 m before end when no intersection setback)
            s_arrow = max(4.0, s1 - 4.5) if end_setback > 0 else max(4.0, total_len - 12.0)
            if s_arrow > 2.5 and s_arrow < total_len - 1.5:
                arrow_positions.append(s_arrow)
            if total_len >= 85.0 and s_arrow - 42.0 >= s0 + 10.0:
                arrow_positions.append(s_arrow - 42.0)

            fwd_start = x_l + (n_bwd + n_both) * lane_w
            for s_pos in arrow_positions:
                (apx, apy), (atx, aty) = _sample_at_s(pts, cum, tangents_full, s_pos)
                a_lon = lon0 + apx / mx
                a_lat = lat0 + apy / my
                if _inside_intersection_box(a_lon, a_lat, extra_m=2.0):
                    continue
                if not _claim_arrow_cluster(a_lon, a_lat, atx, aty):
                    continue
                anx, any_ = aty, -atx
                for lane_i, spec in enumerate(tl_fwd):
                    if not spec or spec == "none":
                        continue
                    lat_off = fwd_start + (lane_i + 0.5) * lane_w
                    cx = apx + anx * lat_off
                    cy = apy + any_ * lat_off
                    for stroke in _build_turn_arrow_strokes(cx, cy, atx, aty, spec, lon0, lat0, mx, my):
                        features.append(_emit_marking(stroke, "turn_arrow", layer_name))
                        counts["turn_arrow"] += 1

        # Turn-lane arrows: backward lanes (near start intersection, pointing backward)
        if tl_bwd and len(tl_bwd) == n_bwd and not ow and total_len >= 16.0:
            arrow_positions = []
            s_arrow = min(total_len - 4.0, s0 + 4.5) if start_setback > 0 else min(total_len - 4.0, 12.0)
            if s_arrow > 1.5 and s_arrow < total_len - 2.5:
                arrow_positions.append(s_arrow)
            if total_len >= 85.0 and s_arrow + 42.0 <= s1 - 10.0:
                arrow_positions.append(s_arrow + 42.0)

            for s_pos in arrow_positions:
                (apx, apy), (atx, aty) = _sample_at_s(pts, cum, tangents_full, s_pos)
                btx, bty = -atx, -aty
                a_lon = lon0 + apx / mx
                a_lat = lat0 + apy / my
                if _inside_intersection_box(a_lon, a_lat, extra_m=2.0):
                    continue
                if not _claim_arrow_cluster(a_lon, a_lat, btx, bty):
                    continue
                anx, any_ = aty, -atx  # forward-right normal
                for lane_i, spec in enumerate(tl_bwd):
                    if not spec or spec == "none":
                        continue
                    lat_off = x_l + (n_bwd - 0.5 - lane_i) * lane_w
                    cx = apx + anx * lat_off
                    cy = apy + any_ * lat_off
                    for stroke in _build_turn_arrow_strokes(cx, cy, btx, bty, spec, lon0, lat0, mx, my):
                        features.append(_emit_marking(stroke, "turn_arrow", layer_name))
                        counts["turn_arrow"] += 1

    # Emit marked crosswalk centerlines (skip tiny < 2.5 m or overly long > 45 m anomalies)
    for cw_coords in crosswalk_candidates:
        if len(cw_coords) < 2:
            continue
        mx, my = _meters_per_deg(cw_coords[0][1])
        clen = sum(
            math.hypot((cw_coords[i + 1][0] - cw_coords[i][0]) * mx, (cw_coords[i + 1][1] - cw_coords[i][1]) * my)
            for i in range(len(cw_coords) - 1)
        )
        if 2.5 <= clen <= 45.0:
            features.append(_emit_marking(cw_coords, "crosswalk", layer_name))
            counts["crosswalk"] += 1

    stats = {
        "marking_features": len(features),
        "center_yellow": counts["center_yellow"],
        "lane_dash": counts["lane_dash"],
        "lane_solid": counts["lane_solid"],
        "turn_arrow": counts["turn_arrow"],
        "crosswalk": counts["crosswalk"],
    }
    return features, stats
