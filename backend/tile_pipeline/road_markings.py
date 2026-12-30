"""High-zoom Apple-Maps-style road lane markings, turn-lane arrows, and crosswalks.

Generates a lightweight ``road_markings`` vector-tile layer (``z15``, overzoomed
smoothly to ``z20``) from our cached Front Range OSM road network and surveyed
DRCOG pavement curbs:

- ``center_yellow``: double-yellow centerline (or dual lines flanking a center
  two-way left-turn lane) on undivided 2-way arterials/collectors, with smooth
  cubic S-curve tapers across mid-block lane/centerline transitions.
- ``lane_dash``: dashed white lane dividers between same-direction travel lanes,
  trimmed cleanly back from real cross-street intersections and lane-shift tapers.
- ``lane_solid``: solid white turn-pocket divider near intersection approaches.
- ``turn_arrow``: rotated ``Point`` features referencing crisp retina SDF sprite
  icons (``arrow_icon``, ``arrow_bearing``) centered inside each lane before the
  stop bar — zero z15 tile-grid quantization jank and zero symbol collision drops.
- ``crosswalk``: marked/signalized OSM crosswalk centerlines rendered with
  ground-proportional zebra dash strokes.
"""

from __future__ import annotations

from collections import defaultdict
import json
import math
import os
from statistics import median

from .common import DEFAULT_BIKE_CROSSWALK_WIDTH_M, DEFAULT_CROSSWALK_WIDTH_M
from .pavement import (
    _FINE_CELL_DEG,
    _build_aerial_intersection_throats,
    _clip_line_outside_throats,
    _compute_vertex_tangents,
    _grid_cells_for_bbox,
    _meters_per_deg,
    _raycast_curb_distance,
    _resample_polyline_local,
    _smooth_curb_distances,
)

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_AERIAL_MARKINGS_PATH = os.path.join(BACKEND_DIR, "aerial_markings.json")
MARKINGS_LAYER_NAME = "road_markings"
MARKINGS_MIN_ZOOM = 15
MARKINGS_MAX_ZOOM = 15
_UNSET = object()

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
    "denver_corridor_osm_data.json",
    "denver_metro_osm_data.json",
)

_BIKE_LANE_TAGS = frozenset({"lane", "track", "opposite_lane", "opposite_track", "buffered_lane"})
_MARKED_CROSSING_VALUES = frozenset({
    "marked",
    "zebra",
    "traffic_signals",
    "uncontrolled",
    "toucan",
    "pelican",
    "controlled",
})
_BIKE_CROSSING_MARKINGS = frozenset({"surface", "pictograms", "dashes"})
_BIKE_POSITIVE_VALUES = frozenset({"yes", "designated"})
_LANE_WIDTH_DEFAULT_M = 3.25
_ANCHOR_LANE_WIDTH_M = 3.45
_FLARE_LANE_WIDTH_M = 3.85
_MIN_LANE_WIDTH_M = 2.25
_MAX_LANE_WIDTH_M = 4.5
_CURB_GUTTER_M = 0.35
_BIKE_LANE_RESERVE_M = 1.65
_TAPER_HALF_M = 8.0


def default_osm_paths(backend_dir: str = BACKEND_DIR) -> list[str]:
    unified_pbf = os.path.join(backend_dir, "front_range.osm.pbf")
    if os.path.isfile(unified_pbf):
        return [unified_pbf]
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


def map_turn_spec_to_icon(turn_spec: str) -> str | None:
    """Map an OSM ``turn:lanes`` lane specification to one of our 13 SDF sprite icon IDs."""
    tokens = {tok.strip().lower() for tok in str(turn_spec or "").split(";") if tok.strip()}
    tokens.discard("none")
    if not tokens:
        return None

    has_through = "through" in tokens
    has_left = "left" in tokens or "sharp_left" in tokens
    has_right = "right" in tokens or "sharp_right" in tokens
    has_slight_left = "slight_left" in tokens or "merge_to_left" in tokens
    has_slight_right = "slight_right" in tokens or "merge_to_right" in tokens
    has_reverse = "reverse" in tokens

    if has_left and has_reverse and not has_through and not has_right:
        return "turn_left_reverse"
    if has_reverse and not has_left and not has_through and not has_right:
        return "turn_reverse"
    if has_left and has_through and has_right:
        return "turn_left_through_right"
    if has_left and has_right:
        return "turn_left_right"
    if has_through and has_left:
        return "turn_through_left"
    if has_through and has_right:
        return "turn_through_right"
    if has_through and has_slight_left:
        return "turn_through_slight_left"
    if has_through and has_slight_right:
        return "turn_through_slight_right"
    if has_left:
        return "turn_left"
    if has_right:
        return "turn_right"
    if has_slight_left:
        return "turn_slight_left"
    if has_slight_right:
        return "turn_slight_right"
    if has_through:
        return "turn_through"
    return None


def _bearing_deg(tx: float, ty: float) -> float:
    """Clockwise compass bearing in degrees (0 = North, 90 = East, 180 = South, 270 = West)."""
    return round((math.degrees(math.atan2(tx, ty)) + 360.0) % 360.0, 1)


def _load_osm_elements(
    osm_paths: list[str] | None = None,
    osm_data: dict | None = None,
) -> tuple[dict[int, tuple[float, float]], dict[int, dict], list[dict]]:
    if osm_data is None:
        existing_paths = [p for p in (osm_paths or default_osm_paths()) if p and os.path.isfile(p)]
        if existing_paths:
            try:
                import bike_routing_core  # type: ignore

                if hasattr(bike_routing_core, "rust_load_filtered_osm_files"):
                    return bike_routing_core.rust_load_filtered_osm_files(existing_paths, True)
            except Exception:
                pass

    nodes: dict[int, tuple[float, float]] = {}
    node_tags: dict[int, dict] = {}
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
                    nid_i = int(nid)
                    nodes[nid_i] = (float(lon), float(lat))
                    tags = el.get("tags")
                    if isinstance(tags, dict) and tags:
                        if nid_i in node_tags:
                            merged = dict(node_tags[nid_i])
                            merged.update(tags)
                            node_tags[nid_i] = merged
                        else:
                            node_tags[nid_i] = tags
            elif etype == "way":
                wid = el.get("id")
                if wid is not None and int(wid) not in ways_by_id:
                    ways_by_id[int(wid)] = el

    return nodes, node_tags, list(ways_by_id.values())


def _find_intersection_nodes(
    nodes: dict[int, tuple[float, float]],
    ways: list[dict],
) -> dict[int, float]:
    """Identify true road-intersection nodes and map each to its stop-bar setback (meters).

    Nodes where only 2 collinear ways meet (e.g., mid-block lane-count transitions)
    are NOT treated as intersections so lane dividers can transition smoothly across them.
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

    if hasattr(curb_grid, "measure_curb_half_widths"):
        raw_r, raw_l = curb_grid.measure_curb_half_widths(pts, tangents, lon0, lat0, mx, my)
    else:
        raw_r = []
        raw_l = []
        for (px, py), (tx, ty) in zip(pts, tangents):
            raw_r.append(_raycast_curb_distance(px, py, tx, ty, ty, -tx, lon0, lat0, mx, my, curb_grid))
            raw_l.append(_raycast_curb_distance(px, py, tx, ty, -ty, tx, lon0, lat0, mx, my, curb_grid))

    smooth_r, _ = _smooth_curb_distances(raw_r, cum, fallback_half_m)
    smooth_l, _ = _smooth_curb_distances(raw_l, cum, fallback_half_m)
    return smooth_r, smooth_l


def _signed_ring_area2(ring: list) -> float:
    """Twice the signed area of a closed 2D ring (>0 CCW, <0 CW)."""
    area2 = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = float(ring[i][0]), float(ring[i][1])
        x2, y2 = float(ring[i + 1][0]), float(ring[i + 1][1])
        area2 += x1 * y2 - x2 * y1
    return area2


def _build_road_curb_index_for_markings(
    pavement_features: list[dict],
    road_bboxes: list[tuple[float, float, float, float]],
) -> dict[tuple[int, int], list[tuple]]:
    """Index DRCOG Corridor curb segments near roads/crosswalks, excluding internal seams.

    Each segment ``(x1, y1, x2, y2, poly_idx)`` is oriented so road pavement lies strictly
    on the LEFT of ``(x2 - x1, y2 - y1)`` (exterior rings CCW, median/island holes CW).
    """
    if not pavement_features or not road_bboxes:
        return {}
    coarse_deg = 0.0010
    active_coarse: set[tuple[int, int]] = set()
    for min_lon, min_lat, max_lon, max_lat in road_bboxes:
        for cell in _grid_cells_for_bbox(min_lon, min_lat, max_lon, max_lat, coarse_deg, pad_cells=1):
            active_coarse.add(cell)

    raw_segs: list[tuple[float, float, float, float, int, tuple]] = []
    key_polys: dict[tuple, set[int]] = defaultdict(set)
    for poly_idx, feat in enumerate(pavement_features):
        kind = (feat.get("properties") or {}).get("pave_kind")
        if kind not in ("corridor", "corridor_unpaved"):
            continue
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        ring_specs: list[tuple[list, bool]] = []  # (ring, is_hole)
        if gtype == "Polygon":
            for r_idx, r in enumerate(coords):
                ring_specs.append((r, r_idx > 0))
        elif gtype == "MultiPolygon":
            for poly in coords:
                for r_idx, r in enumerate(poly):
                    ring_specs.append((r, r_idx > 0))
        for ring, is_hole in ring_specs:
            if not isinstance(ring, list) or len(ring) < 3:
                continue
            area2 = _signed_ring_area2(ring)
            # Exterior must be CCW (area2 > 0), holes must be CW (area2 < 0) so pavement is on LEFT
            oriented = list(reversed(ring)) if ((not is_hole and area2 < 0.0) or (is_hole and area2 > 0.0)) else ring
            for i in range(len(oriented) - 1):
                x1, y1 = float(oriented[i][0]), float(oriented[i][1])
                x2, y2 = float(oriented[i + 1][0]), float(oriented[i + 1][1])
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
                k1 = (round(x1, 6), round(y1, 6))
                k2 = (round(x2, 6), round(y2, 6))
                canon = (k1, k2) if k1 <= k2 else (k2, k1)
                key_polys[canon].add(poly_idx)
                raw_segs.append((x1, y1, x2, y2, poly_idx, canon))

    curb_grid: dict[tuple[int, int], list[tuple]] = defaultdict(list)
    for x1, y1, x2, y2, poly_idx, canon in raw_segs:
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


def _clip_crosswalk_to_pavement_curbs(
    coords: list[list[float]],
    curb_grid: dict[tuple[int, int], list[tuple]],
    *,
    curb_inset_m: float = 0.18,
    min_span_m: float = 2.0,
) -> list[list[list[float]]]:
    """Clip a crosswalk polyline cleanly inside DRCOG road pavement curbs.

    Uses oriented pavement-left curb segments in ``curb_grid`` to detect exact
    enter/exit curb crossings, trimming sidewalk overhangs and splitting cleanly
    around raised center medians without touching crosswalks outside DRCOG coverage.
    """
    if not curb_grid or len(coords) < 2:
        return [coords]
    if hasattr(curb_grid, "clip_crosswalk"):
        pts_in = [(float(p[0]), float(p[1])) for p in coords]
        pieces_t = curb_grid.clip_crosswalk(pts_in, float(curb_inset_m), float(min_span_m))
        return [[[lon, lat] for lon, lat in piece] for piece in pieces_t]

    lon0, lat0 = float(coords[0][0]), float(coords[0][1])
    mx, my = _meters_per_deg(lat0)
    local_pts = [((float(p[0]) - lon0) * mx, (float(p[1]) - lat0) * my) for p in coords]
    cum = [0.0]
    for a, b in zip(local_pts, local_pts[1:]):
        cum.append(cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    total_len = cum[-1]
    if total_len < min_span_m:
        return [coords]

    # Collect oriented curb crossings (dist_along_m, +1=enter pavement / -1=exit pavement)
    raw_events: list[tuple[float, int]] = []
    for k in range(len(local_pts) - 1):
        px, py = local_pts[k]
        qx, qy = local_pts[k + 1]
        dx, dy = qx - px, qy - py
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-4:
            continue
        c_p0, c_p1 = coords[k], coords[k + 1]
        seen: set[tuple] = set()
        for cell in _grid_cells_for_bbox(
            min(float(c_p0[0]), float(c_p1[0])),
            min(float(c_p0[1]), float(c_p1[1])),
            max(float(c_p0[0]), float(c_p1[0])),
            max(float(c_p0[1]), float(c_p1[1])),
            _FINE_CELL_DEG,
        ):
            for seg in curb_grid.get(cell, ()):
                if seg in seen:
                    continue
                seen.add(seg)
                x1, y1, x2, y2, _pidx = seg
                ax, ay = (x1 - lon0) * mx, (y1 - lat0) * my
                bx, by = (x2 - lon0) * mx, (y2 - lat0) * my
                sx, sy = bx - ax, by - ay
                denom = dx * sy - dy * sx
                if abs(denom) < 1e-6:
                    continue
                rx, ry = ax - px, ay - py
                t = (rx * sy - ry * sx) / denom
                u = (rx * dy - ry * dx) / denom
                if 0.0 <= t <= 1.0 and -1e-4 <= u <= 1.0 + 1e-4:
                    # Pavement is strictly on the LEFT of (sx, sy).
                    # cross((sx, sy), (dx, dy)) = sx*dy - sy*dx = -denom
                    enter_sign = 1 if (sx * dy - sy * dx) > 0.0 else -1
                    raw_events.append((cum[k] + t * seg_len, enter_sign))

    if not raw_events:
        return [coords]

    raw_events.sort(key=lambda e: e[0])
    # Deduplicate shared-vertex hits within 0.15 m keeping matching polarity
    events: list[tuple[float, int]] = []
    for d_hit, sign in raw_events:
        if events and abs(d_hit - events[-1][0]) < 0.15:
            if events[-1][1] == sign:
                continue
        events.append((d_hit, sign))

    # Determine whether coords[0] starts inside pavement from the first curb crossing
    in_pave = events[0][1] < 0
    intervals: list[tuple[float, float, bool, bool]] = []
    cur_start = 0.0
    start_clipped = False
    for d_hit, sign in events:
        if sign > 0 and not in_pave:
            cur_start = d_hit
            start_clipped = True
            in_pave = True
        elif sign < 0 and in_pave:
            intervals.append((cur_start, d_hit, start_clipped, True))
            in_pave = False
    if in_pave:
        intervals.append((cur_start, total_len, start_clipped, False))

    pieces: list[list[list[float]]] = []
    for s0, s1, clip0, clip1 in intervals:
        a = s0 + (curb_inset_m if clip0 else 0.0)
        b = s1 - (curb_inset_m if clip1 else 0.0)
        if b - a < min_span_m:
            continue
        sub_local = _slice_local_polyline(local_pts, cum, a, b)
        if len(sub_local) >= 2:
            pieces.append([[round(lon0 + x / mx, 6), round(lat0 + y / my, 6)] for x, y in sub_local])

    return pieces if pieces else [coords]


def _emit_marking(
    coords: list[list[float]],
    mark_kind: str,
    layer_name: str = MARKINGS_LAYER_NAME,
    *,
    width_m: float | None = None,
) -> dict:
    props: dict = {"mark_kind": mark_kind}
    if width_m is not None and width_m > 0.0:
        props["width_m"] = round(float(width_m), 2)
    return {
        "type": "Feature",
        "properties": props,
        "geometry": {"type": "LineString", "coordinates": coords},
        "tippecanoe": {
            "layer": layer_name,
            "minzoom": MARKINGS_MIN_ZOOM,
            "maxzoom": MARKINGS_MAX_ZOOM,
        },
    }


def _emit_turn_arrow_point(
    lon: float,
    lat: float,
    arrow_icon: str,
    arrow_bearing: float,
    layer_name: str = MARKINGS_LAYER_NAME,
) -> dict:
    return {
        "type": "Feature",
        "properties": {
            "mark_kind": "turn_arrow",
            "arrow_icon": arrow_icon,
            "arrow_bearing": arrow_bearing,
        },
        "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
        "tippecanoe": {
            "layer": layer_name,
            "minzoom": MARKINGS_MIN_ZOOM,
            "maxzoom": MARKINGS_MAX_ZOOM,
        },
    }


def _build_hermite_taper(
    p0: list[float],
    p1: list[float],
    t_dir: tuple[float, float],
    steps: int = 12,
) -> list[list[float]]:
    """Build a smooth S-curve taper between two lane endpoints along travel tangent ``t_dir``."""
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
        s_lat = u * u * (3.0 - 2.0 * u)  # cubic smoothstep
        x = tx * (along * u) + nx * (across * s_lat)
        y = ty * (along * u) + ny * (across * s_lat)
        pts.append([round(lon0 + x / mx, 6), round(lat0 + y / my, 6)])
    return pts


def _load_aerial_markings(
    aerial_markings_path: str | None = None,
    aerial_markings_data: dict | None = None,
) -> tuple[list[tuple[float, float, float]], list[dict]]:
    """Load cached parametric aerial intersection markings (pure stdlib JSON)."""
    payload = aerial_markings_data
    if payload is None and aerial_markings_path and os.path.isfile(aerial_markings_path):
        with open(aerial_markings_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    if not isinstance(payload, dict):
        return [], []

    zones: list[tuple[float, float, float]] = []
    for inter in payload.get("intersections") or ():
        if not isinstance(inter, dict):
            continue
        try:
            lat = float(inter["lat"])
            lon = float(inter["lon"])
            rad = float(inter.get("radius_m") or 28.0)
        except (KeyError, TypeError, ValueError):
            continue
        if rad > 0.0:
            zones.append((lon, lat, rad))

    raw_feats = [f for f in (payload.get("features") or ()) if isinstance(f, dict) and isinstance(f.get("geometry"), dict)]
    return zones, raw_feats


def build_road_markings_features(
    pavement_features: list[dict] | None = None,
    *,
    osm_paths: list[str] | None = None,
    osm_data: dict | None = None,
    aerial_markings_path: object = _UNSET,
    aerial_markings_data: dict | None = None,
    layer_name: str = MARKINGS_LAYER_NAME,
    curb_index: object | None = None,
) -> tuple[list[dict], dict]:
    """Build Apple-Maps-style lane dividers, tapered centerlines, crisp turn arrows, and crosswalks."""
    nodes, node_tags, ways = _load_osm_elements(osm_paths=osm_paths, osm_data=osm_data)
    if not nodes or not ways:
        return [], {"marking_features": 0}

    # Resolve aerial markings overlay: skip real disk cache for inline synthetic unit tests unless requested
    if aerial_markings_path is _UNSET:
        resolved_aerial_path = None if osm_data is not None else DEFAULT_AERIAL_MARKINGS_PATH
    else:
        resolved_aerial_path = aerial_markings_path if isinstance(aerial_markings_path, str) else None
    aerial_zones, aerial_raw_features = _load_aerial_markings(
        aerial_markings_path=resolved_aerial_path,
        aerial_markings_data=aerial_markings_data,
    )

    aerial_zone_grid: dict[tuple[int, int], list[tuple[float, float, float]]] = defaultdict(list)
    _az_cell = 0.002
    for z_lon, z_lat, z_rad in aerial_zones:
        pad = max(0.0005, z_rad / 80000.0)
        for cell in _grid_cells_for_bbox(z_lon - pad, z_lat - pad, z_lon + pad, z_lat + pad, _az_cell):
            aerial_zone_grid[cell].append((z_lon, z_lat, z_rad))

    def _inside_aerial_zone(lon: float, lat: float) -> bool:
        if not aerial_zone_grid:
            return False
        bucket = aerial_zone_grid.get((int(math.floor(lon / _az_cell)), int(math.floor(lat / _az_cell))))
        if not bucket:
            return False
        mx_z, my_z = _meters_per_deg(lat)
        for z_lon, z_lat, z_rad in bucket:
            if math.hypot((lon - z_lon) * mx_z, (lat - z_lat) * my_z) <= z_rad:
                return True
        return False

    # Index aerial stop-bar segments in a spatial grid so OSM turn arrows never collide with painted white stop bars
    aerial_stop_bar_grid: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    _sb_cell = 0.001
    for raw_f in aerial_raw_features:
        if str((raw_f.get("properties") or {}).get("mark_kind") or "") != "stop_bar":
            continue
        g = raw_f.get("geometry") or {}
        c = g.get("coordinates") or []
        if g.get("type") == "LineString" and len(c) >= 2:
            x0, y0, x1, y1 = float(c[0][0]), float(c[0][1]), float(c[-1][0]), float(c[-1][1])
            for cell in _grid_cells_for_bbox(
                min(x0, x1) - 0.0002, min(y0, y1) - 0.0002, max(x0, x1) + 0.0002, max(y0, y1) + 0.0002, _sb_cell
            ):
                aerial_stop_bar_grid[cell].append((x0, y0, x1, y1))

    def _near_aerial_stop_bar(lon: float, lat: float, radius_m: float = 3.8) -> bool:
        if not aerial_stop_bar_grid:
            return False
        bucket = aerial_stop_bar_grid.get((int(math.floor(lon / _sb_cell)), int(math.floor(lat / _sb_cell))))
        if not bucket:
            return False
        mx_s, my_s = _meters_per_deg(lat)
        for x0, y0, x1, y1 in bucket:
            ax, ay = (x0 - lon) * mx_s, (y0 - lat) * my_s
            bx, by = (x1 - lon) * mx_s, (y1 - lat) * my_s
            dx, dy = bx - ax, by - ay
            len2 = dx * dx + dy * dy
            if len2 <= 1e-6:
                d = math.hypot(ax, ay)
            else:
                t = max(0.0, min(1.0, -(ax * dx + ay * dy) / len2))
                d = math.hypot(ax + t * dx, ay + t * dy)
            if d <= radius_m:
                return True
        return False

    intersections = _find_intersection_nodes(nodes, ways)

    # Index road nodes + local road tangents so we can identify road-crossing nodes and
    # synthesize curb-to-curb zebra crosswalks for standalone crossing nodes without a footway way.
    road_node_tangents: dict[int, tuple[float, float, str]] = {}
    for w in ways:
        tags = w.get("tags") or {}
        if str(tags.get("tunnel") or "").strip().lower() == "yes":
            continue
        hw = str(tags.get("highway") or "").strip().lower()
        if hw not in _ALL_ROAD_HIGHWAYS:
            continue
        nds = [int(n) for n in (w.get("nodes") or []) if int(n) in nodes]
        if len(nds) < 2:
            continue
        for idx, nid in enumerate(nds):
            if nid in road_node_tangents:
                continue
            pt = nodes[nid]
            mx_n, my_n = _meters_per_deg(pt[1])
            p_prev = nodes[nds[idx - 1]] if idx > 0 else pt
            p_next = nodes[nds[idx + 1]] if idx + 1 < len(nds) else pt
            dx = (p_next[0] - p_prev[0]) * mx_n
            dy = (p_next[1] - p_prev[1]) * my_n
            d = math.hypot(dx, dy)
            if d > 1e-3:
                road_node_tangents[nid] = (dx / d, dy / d, hw)

    road_candidates: list[tuple[dict, list[int], list[list[float]]]] = []
    road_bboxes: list[tuple[float, float, float, float]] = []
    crosswalk_candidates: list[tuple[list[list[float]], bool, bool]] = []
    crossing_way_node_ids: set[int] = set()
    cycleway_connector_crossings_suppressed = 0

    for w in ways:
        tags = w.get("tags") or {}
        if str(tags.get("tunnel") or "").strip().lower() == "yes":
            continue
        nds = [int(n) for n in (w.get("nodes") or []) if int(n) in nodes]
        if len(nds) < 2:
            continue

        hw = str(tags.get("highway") or "").strip().lower()
        fw_tag = str(tags.get("footway") or "").strip().lower()
        cw_tag = str(tags.get("cycleway") or "").strip().lower()
        pth_tag = str(tags.get("path") or "").strip().lower()
        is_crossing = fw_tag == "crossing" or cw_tag == "crossing" or pth_tag == "crossing"
        if is_crossing:
            crossing_way_node_ids.update(nds)
            # Suppress OSM cycleway-to-intersection-center routing connectors (e.g. diagonal
            # cycleway=crossing ways terminating directly at a multi-road intersection node).
            if cw_tag == "crossing" and fw_tag != "crossing" and (nds[0] in intersections or nds[-1] in intersections):
                cycleway_connector_crossings_suppressed += 1
                continue
            c_tag = str(tags.get("crossing") or "").strip().lower()
            c_mark = str(tags.get("crossing:markings") or "").strip().lower()
            way_unmarked = c_tag == "unmarked" or c_mark == "no"
            way_marked = c_tag in _MARKED_CROSSING_VALUES or (bool(c_mark) and c_mark != "no")
            is_foot_allowed = str(tags.get("foot") or "").strip().lower() not in ("no", "prohibited", "private")

            node_marked = False
            node_unmarked = False
            node_has_crossing_hw = False
            node_bike = False
            for n in nds:
                nt = node_tags.get(n)
                if not nt:
                    continue
                nc_hw = str(nt.get("highway") or "").strip().lower()
                nc_tag = str(nt.get("crossing") or "").strip().lower()
                nc_mark = str(nt.get("crossing:markings") or "").strip().lower()
                if nc_hw == "crossing":
                    node_has_crossing_hw = True
                if nc_tag in _MARKED_CROSSING_VALUES or (bool(nc_mark) and nc_mark != "no"):
                    node_marked = True
                elif nc_tag == "unmarked" or nc_mark == "no":
                    node_unmarked = True
                if (
                    str(nt.get("bicycle") or "").strip().lower() in _BIKE_POSITIVE_VALUES
                    or str(nt.get("crossing:bicycle") or "").strip().lower() in _BIKE_POSITIVE_VALUES
                    or nc_mark in _BIKE_CROSSING_MARKINGS
                ):
                    node_bike = True

            way_bike = (
                cw_tag == "crossing"
                or str(tags.get("bicycle") or "").strip().lower() in _BIKE_POSITIVE_VALUES
                or str(tags.get("crossing:bicycle") or "").strip().lower() in _BIKE_POSITIVE_VALUES
                or c_mark in _BIKE_CROSSING_MARKINGS
            )
            is_bike_cw = way_bike or node_bike
            crosses_road = any(n in road_node_tangents for n in nds)

            # Respect explicit unmarked tagging on way or node, while picking up both way-tagged,
            # node-tagged (e.g. Iris & 15th), and plain highway=crossing road crosswalks (e.g. 13th & Spruce).
            is_marked_cw = (
                not way_unmarked
                and (
                    way_marked
                    or node_marked
                    or (node_has_crossing_hw and not node_unmarked and (crosses_road or is_bike_cw))
                )
            )
            if is_marked_cw:
                coords = [[round(nodes[n][0], 6), round(nodes[n][1], 6)] for n in nds]
                crosswalk_candidates.append((coords, is_bike_cw, is_foot_allowed))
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

    # Also include bboxes around standalone marked/zebra crossing nodes so their curbs get indexed
    standalone_crossing_nodes: list[tuple[int, tuple[float, float], tuple[float, float, str], bool]] = []
    for nid, nt in node_tags.items():
        if nid in crossing_way_node_ids:
            continue
        if str(nt.get("highway") or "").strip().lower() != "crossing":
            continue
        rt = road_node_tangents.get(nid)
        pt = nodes.get(nid)
        if rt is None or pt is None:
            continue
        nc_tag = str(nt.get("crossing") or "").strip().lower()
        nc_mark = str(nt.get("crossing:markings") or "").strip().lower()
        if nc_tag == "unmarked" or nc_mark == "no":
            continue
        is_explicit_marked = (
            "zebra" in nc_tag
            or "zebra" in nc_mark
            or nc_tag in {"marked", "traffic_signals", "toucan", "pelican", "controlled"}
            or (bool(nc_mark) and nc_mark != "no")
        )
        if not is_explicit_marked:
            continue
        is_bike_node = (
            str(nt.get("bicycle") or "").strip().lower() in _BIKE_POSITIVE_VALUES
            or str(nt.get("crossing:bicycle") or "").strip().lower() in _BIKE_POSITIVE_VALUES
            or nc_mark in _BIKE_CROSSING_MARKINGS
        )
        standalone_crossing_nodes.append((nid, pt, rt, is_bike_node))
        road_bboxes.append((pt[0] - 0.0003, pt[1] - 0.0003, pt[0] + 0.0003, pt[1] + 0.0003))

    # Include crosswalk & aerial crosswalk bboxes so DRCOG curbs are indexed for curb-clipping
    for cw_coords, _is_bike_cw, _is_foot_allowed in crosswalk_candidates:
        if len(cw_coords) >= 2:
            lons = [pt[0] for pt in cw_coords]
            lats = [pt[1] for pt in cw_coords]
            road_bboxes.append((min(lons) - 0.0002, min(lats) - 0.0002, max(lons) + 0.0002, max(lats) + 0.0002))
    for raw_f in aerial_raw_features:
        props = raw_f.get("properties") or {}
        if props.get("mark_kind") == "crosswalk":
            coords = (raw_f.get("geometry") or {}).get("coordinates") or []
            if len(coords) >= 2 and isinstance(coords[0], list):
                lons = [pt[0] for pt in coords]
                lats = [pt[1] for pt in coords]
                road_bboxes.append((min(lons) - 0.0002, min(lats) - 0.0002, max(lons) + 0.0002, max(lats) + 0.0002))

    if curb_index is not None:
        curb_grid = curb_index
    else:
        curb_grid = _build_road_curb_index_for_markings(pavement_features or [], road_bboxes)

    # Spatial index of true intersection coordinates so turn arrows never land inside an intersection box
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

    # Pass 1: Compute lane geometry for every marked road way so we can detect
    # mid-block centerline / lane-count shifts across shared non-intersection nodes.
    road_specs: list[dict] = []
    node_incident: dict[int, list[tuple[int, str]]] = defaultdict(list)  # nid -> [(spec_idx, "start"|"end")]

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

        tangents_full = _compute_vertex_tangents(pts)
        fallback_half = max(2.8, 0.5 * n_tot * _LANE_WIDTH_DEFAULT_M)
        curb_r, curb_l = _measure_curb_half_widths(
            pts, cum, tangents_full, lon0, lat0, mx, my, curb_grid, fallback_half
        )

        med_r = float(median(curb_r))
        med_l = float(median(curb_l))
        span_r = max(curb_r) - min(curb_r) if curb_r else 0.0
        span_l = max(curb_l) - min(curb_l) if curb_l else 0.0
        right_res = _BIKE_LANE_RESERVE_M if _has_bike_lane_on_side(tags, "right") else _CURB_GUTTER_M
        left_res = _BIKE_LANE_RESERVE_M if _has_bike_lane_on_side(tags, "left") else _CURB_GUTTER_M

        raw_x_l = -(med_l - left_res)
        raw_x_r = +(med_r - right_res)
        raw_w = raw_x_r - raw_x_l
        x_l = raw_x_l
        x_r = raw_x_r
        w_drive = raw_w
        expected_w = n_tot * _LANE_WIDTH_DEFAULT_M
        has_excess_width = False
        anchor_strong = False
        prefer_side: str | None = None

        if w_drive < n_tot * _MIN_LANE_WIDTH_M:
            w_drive = min(max(w_drive, n_tot * _MIN_LANE_WIDTH_M), expected_w)
            center_shift = 0.5 * (x_l + x_r)
            x_l = center_shift - 0.5 * w_drive
            x_r = center_shift + 0.5 * w_drive
        elif ow and w_drive > n_tot * _FLARE_LANE_WIDTH_M:
            # One-way carriageway wider than normal travel lanes (turn-bay taper, slip-lane gore,
            # or wide shoulder): anchor lanes flush to the stable curb instead of re-centering into
            # the flaring gore. Pass 1.5 refines this further against collinear neighbor lanes.
            has_excess_width = True
            w_target = min(raw_w, n_tot * _ANCHOR_LANE_WIDTH_M)
            if span_l >= 0.8 and span_l > span_r + 0.5:
                x_r = raw_x_r
                x_l = x_r - w_target
                anchor_strong = True
                prefer_side = "right"
            elif span_r >= 0.8 and span_r > span_l + 0.5:
                x_l = raw_x_l
                x_r = x_l + w_target
                anchor_strong = True
                prefer_side = "left"
            else:
                excess_l = (-raw_x_l) - 0.5 * w_target
                excess_r = raw_x_r - 0.5 * w_target
                if excess_r > excess_l + 0.8:
                    x_l = raw_x_l
                    x_r = x_l + w_target
                    prefer_side = "left"
                elif excess_l > excess_r + 0.8:
                    x_r = raw_x_r
                    x_l = x_r - w_target
                    prefer_side = "right"
                else:
                    center_shift = 0.5 * (raw_x_l + raw_x_r)
                    x_l = center_shift - 0.5 * w_target
                    x_r = center_shift + 0.5 * w_target
            w_drive = x_r - x_l
        elif w_drive > n_tot * _MAX_LANE_WIDTH_M:
            center_shift = 0.5 * (x_l + x_r)
            w_drive = expected_w
            x_l = center_shift - 0.5 * w_drive
            x_r = center_shift + 0.5 * w_drive

        lane_w = w_drive / float(n_tot)

        # Compute signed right-normal offsets for yellow lines and white lane dividers
        yellow_offs: list[float] = []
        dash_offs: list[tuple[float, str]] = []
        dash_kinds: list[str] = []
        if not ow:
            if n_both == 1:
                yellow_offs = [x_l + n_bwd * lane_w, x_l + (n_bwd + 1) * lane_w]
            else:
                y_mid = x_l + n_bwd * lane_w
                yellow_offs = [y_mid - 0.12, y_mid + 0.12]
            for k in range(1, n_bwd):
                dash_offs.append((x_l + k * lane_w, "lane_dash"))
            fwd_start = x_l + (n_bwd + n_both) * lane_w
            for k in range(1, n_fwd):
                dash_offs.append((fwd_start + k * lane_w, "lane_dash"))
        else:
            for k in range(1, n_fwd):
                y_pos = x_l + k * lane_w
                is_pocket = False
                if tl_fwd and len(tl_fwd) == n_fwd:
                    left_tok = tl_fwd[k - 1]
                    right_tok = tl_fwd[k]
                    if (left_tok == "left" and "left" not in right_tok) or (
                        right_tok == "right" and "right" not in left_tok
                    ):
                        is_pocket = True
                mk = "lane_solid" if (is_pocket and nds[-1] in intersections and total_len <= 55.0) else "lane_dash"
                dash_kinds.append(mk)
                dash_offs.append((y_pos, mk))

        spec_idx = len(road_specs)
        road_specs.append({
            "nds": nds,
            "ow": ow,
            "n_fwd": n_fwd,
            "n_bwd": n_bwd,
            "n_both": n_both,
            "tl_fwd": tl_fwd,
            "tl_bwd": tl_bwd,
            "lon0": lon0,
            "lat0": lat0,
            "mx": mx,
            "my": my,
            "pts": pts,
            "cum": cum,
            "tangents": tangents_full,
            "total_len": total_len,
            "x_l": x_l,
            "lane_w": lane_w,
            "raw_x_l": raw_x_l,
            "raw_x_r": raw_x_r,
            "has_excess_width": has_excess_width,
            "anchor_strong": anchor_strong,
            "prefer_side": prefer_side,
            "yellow_offs": yellow_offs,
            "dash_offs": dash_offs,
            "dash_kinds": dash_kinds,
            "start_setback": intersections.get(nds[0], 0.0),
            "end_setback": intersections.get(nds[-1], 0.0),
            "start_taper": 0.0,
            "end_taper": 0.0,
        })
        if nds[0] not in intersections:
            node_incident[nds[0]].append((spec_idx, "start"))
        if nds[-1] not in intersections:
            node_incident[nds[-1]].append((spec_idx, "end"))

    # Pass 1.5: Refine lane placement on wide/flared one-way carriageways using collinear
    # well-constrained neighbors so lanes stay arrow-straight through turn-bay tapers and slip gores.
    def _world_pt_at_end(spec: dict, which: str, off_r: float) -> tuple[float, float]:
        s_val = 0.0 if which == "start" else spec["total_len"]
        (px, py), (tx, ty) = _sample_at_s(spec["pts"], spec["cum"], spec["tangents"], s_val)
        nx, ny = ty, -tx
        return (
            spec["lon0"] + (px + nx * off_r) / spec["mx"],
            spec["lat0"] + (py + ny * off_r) / spec["my"],
        )

    def _project_world_to_right_off(spec: dict, which: str, w_lon: float, w_lat: float) -> float:
        s_val = 0.0 if which == "start" else spec["total_len"]
        (px, py), (tx, ty) = _sample_at_s(spec["pts"], spec["cum"], spec["tangents"], s_val)
        nx, ny = ty, -tx
        dx = (w_lon - spec["lon0"]) * spec["mx"] - px
        dy = (w_lat - spec["lat0"]) * spec["my"] - py
        return dx * nx + dy * ny

    for _iter in range(2):
        for s_idx, spec in enumerate(road_specs):
            if not spec["ow"] or not spec["has_excess_width"] or spec["n_fwd"] < 2:
                continue
            neighbors: list[tuple[int, str, str, float]] = []
            for my_end, nid in (("start", spec["nds"][0]), ("end", spec["nds"][-1])):
                inc = node_incident.get(nid)
                if not inc or len(inc) != 2:
                    continue
                for nb_idx, nb_end in inc:
                    if nb_idx == s_idx:
                        continue
                    nb = road_specs[nb_idx]
                    if not nb["ow"] or nb["n_fwd"] < 2:
                        continue
                    # Must be collinear same-direction continuation (start meets end)
                    if my_end == nb_end:
                        continue
                    t_my = spec["tangents"][0] if my_end == "start" else spec["tangents"][-1]
                    t_nb = nb["tangents"][0] if nb_end == "start" else nb["tangents"][-1]
                    if (t_my[0] * t_nb[0] + t_my[1] * t_nb[1]) < 0.80:
                        continue
                    if not nb["has_excess_width"]:
                        neighbors.append((nb_idx, my_end, nb_end, 2.0))
                    elif nb["anchor_strong"]:
                        neighbors.append((nb_idx, my_end, nb_end, 1.0))
            if not neighbors:
                continue

            tight_lws = [road_specs[nb_idx]["lane_w"] for nb_idx, _, _, w_nb in neighbors if w_nb >= 1.5]
            if tight_lws:
                target_lw = max(3.20, min(3.65, sum(tight_lws) / len(tight_lws)))
            else:
                target_lw = _ANCHOR_LANE_WIDTH_M
            raw_x_l = spec["raw_x_l"]
            raw_x_r = spec["raw_x_r"]
            raw_w = raw_x_r - raw_x_l
            n_fwd = spec["n_fwd"]
            w_cand = min(raw_w, n_fwd * target_lw)
            cand_lw = w_cand / float(n_fwd)
            min_xl = raw_x_l
            max_xl = max(raw_x_l, raw_x_r - w_cand)

            cand_xls: list[float] = [
                min_xl,
                max_xl,
                max(min_xl, min(max_xl, 0.5 * (raw_x_l + raw_x_r) - 0.5 * w_cand)),
            ]
            for nb_idx, my_end, nb_end, _w_nb in neighbors:
                nb = road_specs[nb_idx]
                nb_xl_world = _world_pt_at_end(nb, nb_end, nb["x_l"])
                nb_xr_world = _world_pt_at_end(nb, nb_end, nb["x_l"] + nb["n_fwd"] * nb["lane_w"])
                proj_xl = _project_world_to_right_off(spec, my_end, nb_xl_world[0], nb_xl_world[1])
                proj_xr = _project_world_to_right_off(spec, my_end, nb_xr_world[0], nb_xr_world[1])
                cand_xls.append(max(min_xl, min(max_xl, proj_xl)))
                cand_xls.append(max(min_xl, min(max_xl, proj_xr - w_cand)))

            pref_side = spec.get("prefer_side")
            pref_xl = min_xl if pref_side == "left" else (max_xl if pref_side == "right" else None)

            best_xl = spec["x_l"]
            best_score = float("inf")
            for c_xl in cand_xls:
                score = 0.0
                for nb_idx, my_end, nb_end, w_nb in neighbors:
                    nb = road_specs[nb_idx]
                    my_divs = [c_xl + k * cand_lw for k in range(1, n_fwd)]
                    nb_divs_proj = [
                        _project_world_to_right_off(spec, my_end, *_world_pt_at_end(nb, nb_end, o))
                        for o, _ in nb["dash_offs"]
                    ]
                    if not my_divs or not nb_divs_proj:
                        continue
                    shorter, longer = (my_divs, nb_divs_proj) if len(my_divs) <= len(nb_divs_proj) else (nb_divs_proj, my_divs)
                    mean_err = sum(min(abs(a - b) for b in longer) for a in shorter) / float(len(shorter))
                    score += w_nb * mean_err
                # Gentle tie-breaker toward Pass 1's stable curb when multiple lane subsets
                # match a wider neighbor equally well (e.g. 4-lane approach meeting 5-lane way).
                if pref_xl is not None:
                    score += 0.15 * abs(c_xl - pref_xl)
                if score < best_score - 1e-4:
                    best_score = score
                    best_xl = c_xl

            spec["x_l"] = best_xl
            spec["lane_w"] = cand_lw
            spec["dash_offs"] = [
                (best_xl + k * cand_lw, spec["dash_kinds"][k - 1])
                for k in range(1, n_fwd)
            ]
            spec["anchor_strong"] = True

    # Pass 2: Detect mid-block lane/centerline transitions at shared non-intersection nodes
    # and plan smooth S-curve tapers connecting mismatched yellow centerlines & lane dividers.
    taper_pairs: list[tuple[int, str, int, str]] = []
    for nid, inc in node_incident.items():
        if len(inc) != 2:
            continue
        (i_a, end_a), (i_b, end_b) = inc
        if i_a == i_b:
            continue
        sa = road_specs[i_a]
        sb = road_specs[i_b]
        if sa["ow"] != sb["ow"]:
            continue
        # Outward unit tangents pointing AWAY from shared node nid
        ta_raw = sa["tangents"][0] if end_a == "start" else (-sa["tangents"][-1][0], -sa["tangents"][-1][1])
        tb_raw = sb["tangents"][0] if end_b == "start" else (-sb["tangents"][-1][0], -sb["tangents"][-1][1])
        # Collinear continuation means their outward vectors point in opposite directions (dot <= -0.80)
        if (ta_raw[0] * tb_raw[0] + ta_raw[1] * tb_raw[1]) > -0.80:
            continue

        # Check if yellow centerline offsets or lane divider offsets differ meaningfully (> 0.22 m)
        def _world_pts_at_node(spec: dict, which: str, offs: list[float]) -> list[list[float]]:
            s_val = 0.0 if which == "start" else spec["total_len"]
            (px, py), (tx, ty) = _sample_at_s(spec["pts"], spec["cum"], spec["tangents"], s_val)
            nx, ny = ty, -tx
            return [
                [spec["lon0"] + (px + nx * o) / spec["mx"], spec["lat0"] + (py + ny * o) / spec["my"]]
                for o in offs
            ]

        needs_taper = False
        if sa["yellow_offs"] and sb["yellow_offs"]:
            ya = _world_pts_at_node(sa, end_a, sa["yellow_offs"])
            yb = _world_pts_at_node(sb, end_b, sb["yellow_offs"])
            # Minimum pairing distance between the two yellow-line pairs
            d_direct = max(
                math.hypot((ya[0][0] - yb[0][0]) * sa["mx"], (ya[0][1] - yb[0][1]) * sa["my"]),
                math.hypot((ya[1][0] - yb[1][0]) * sa["mx"], (ya[1][1] - yb[1][1]) * sa["my"]),
            )
            d_swap = max(
                math.hypot((ya[0][0] - yb[1][0]) * sa["mx"], (ya[0][1] - yb[1][1]) * sa["my"]),
                math.hypot((ya[1][0] - yb[0][0]) * sa["mx"], (ya[1][1] - yb[0][1]) * sa["my"]),
            )
            if min(d_direct, d_swap) > 0.25:
                needs_taper = True

        if not needs_taper and (len(sa["dash_offs"]) != len(sb["dash_offs"])):
            needs_taper = True
        elif not needs_taper and sa["dash_offs"] and sb["dash_offs"]:
            da_n = _world_pts_at_node(sa, end_a, [o for o, _ in sa["dash_offs"]])
            db_n = _world_pts_at_node(sb, end_b, [o for o, _ in sb["dash_offs"]])
            for pa in da_n:
                min_d = min(
                    math.hypot((pa[0] - pb[0]) * sa["mx"], (pa[1] - pb[1]) * sa["my"])
                    for pb in db_n
                )
                if 0.25 < min_d <= 1.65:
                    needs_taper = True
                    break

        if needs_taper:
            taper_a = min(_TAPER_HALF_M, sa["total_len"] * 0.32)
            taper_b = min(_TAPER_HALF_M, sb["total_len"] * 0.32)
            if end_a == "start":
                sa["start_taper"] = max(sa["start_taper"], taper_a)
            else:
                sa["end_taper"] = max(sa["end_taper"], taper_a)
            if end_b == "start":
                sb["start_taper"] = max(sb["start_taper"], taper_b)
            else:
                sb["end_taper"] = max(sb["end_taper"], taper_b)
            taper_pairs.append((i_a, end_a, i_b, end_b))

    features: list[dict] = []
    counts = defaultdict(int)
    if cycleway_connector_crossings_suppressed:
        counts["cycleway_connector_crossings_suppressed"] = cycleway_connector_crossings_suppressed

    # Build OSM marked crosswalks (and green bike-crossing stripes when bike-designated) first
    # so both aerial AND major OSM crosswalk throat hulls clip car lane lines cleanly outside
    # intersection crosswalks.
    osm_cw_features: list[dict] = []
    for cw_coords, is_bike_cw, is_foot_allowed in crosswalk_candidates:
        if len(cw_coords) < 2:
            continue
        mid_lon = 0.5 * (cw_coords[0][0] + cw_coords[-1][0])
        mid_lat = 0.5 * (cw_coords[0][1] + cw_coords[-1][1])
        if _inside_aerial_zone(mid_lon, mid_lat):
            counts["osm_crosswalk_suppressed_by_aerial"] += 1
            continue
        mx, my = _meters_per_deg(cw_coords[0][1])
        clen = sum(
            math.hypot((cw_coords[i + 1][0] - cw_coords[i][0]) * mx, (cw_coords[i + 1][1] - cw_coords[i][1]) * my)
            for i in range(len(cw_coords) - 1)
        )
        if 2.5 <= clen <= 45.0:
            clipped_cws = _clip_crosswalk_to_pavement_curbs(cw_coords, curb_grid, curb_inset_m=0.18, min_span_m=2.0)
            for piece in clipped_cws:
                if is_foot_allowed:
                    osm_cw_features.append(_emit_marking(piece, "crosswalk", layer_name, width_m=DEFAULT_CROSSWALK_WIDTH_M))
                    counts["crosswalk"] += 1
                if is_bike_cw:
                    osm_cw_features.append(_emit_marking(piece, "bike_crosswalk", layer_name, width_m=DEFAULT_BIKE_CROSSWALK_WIDTH_M))
                    counts["bike_crosswalk"] += 1

    # Synthesize perpendicular curb-to-curb zebra crosswalks for standalone marked/zebra OSM nodes
    for _nid, (nlon, nlat), (tx, ty, hw), is_bike_node in standalone_crossing_nodes:
        if _inside_aerial_zone(nlon, nlat):
            counts["osm_crosswalk_suppressed_by_aerial"] += 1
            continue
        mx, my = _meters_per_deg(nlat)
        fallback_half = 5.5 if hw in ("primary", "secondary") else (4.5 if hw == "tertiary" else 3.8)
        hit_r = _raycast_curb_distance(0.0, 0.0, tx, ty, ty, -tx, nlon, nlat, mx, my, curb_grid)
        hit_l = _raycast_curb_distance(0.0, 0.0, tx, ty, -ty, tx, nlon, nlat, mx, my, curb_grid)
        half_r = max(2.2, min(11.0, (hit_r - 0.3) if hit_r is not None else fallback_half))
        half_l = max(2.2, min(11.0, (hit_l - 0.3) if hit_l is not None else fallback_half))
        nx, ny = ty, -tx
        p_left = [round(nlon - nx * half_l / mx, 6), round(nlat - ny * half_l / my, 6)]
        p_right = [round(nlon + nx * half_r / mx, 6), round(nlat + ny * half_r / my, 6)]
        cw_coords = [p_left, p_right]
        clipped_cws = _clip_crosswalk_to_pavement_curbs(cw_coords, curb_grid, curb_inset_m=0.18, min_span_m=2.0)
        for piece in clipped_cws:
            osm_cw_features.append(_emit_marking(piece, "crosswalk", layer_name, width_m=DEFAULT_CROSSWALK_WIDTH_M))
            counts["crosswalk"] += 1
            counts["crosswalk_node_synthesized"] += 1
            if is_bike_node:
                osm_cw_features.append(_emit_marking(piece, "bike_crosswalk", layer_name, width_m=DEFAULT_BIKE_CROSSWALK_WIDTH_M))
                counts["bike_crosswalk"] += 1

    # Build convex intersection throats (crosswalks + stop bars + 0.75 m buffer) from aerial
    # AND major OSM crosswalks so car lane lines (lane_dash, lane_solid, center_yellow) stop
    # cleanly right before crosswalks / stop bars and NEVER draw inside the intersection box.
    aerial_clip_throats = _build_aerial_intersection_throats(
        aerial_raw_features + osm_cw_features,
        expand_m=1.0,
        sharrow_stop_bar_expand_m=0.75,
    )

    def _emit_car_line(coords_ll: list[list[float]], mk: str) -> None:
        pieces = (
            _clip_line_outside_throats(coords_ll, aerial_clip_throats, planes_key="sharrow_planes")[0]
            if aerial_clip_throats
            else [coords_ll]
        )
        for piece in pieces:
            if len(piece) < 2:
                continue
            mid_pt = piece[len(piece) // 2]
            # Suppress short residual slivers stranded inside a non-aerial major intersection box
            mx_p, my_p = _meters_per_deg(mid_pt[1])
            plen = sum(
                math.hypot((b[0] - a[0]) * mx_p, (b[1] - a[1]) * my_p)
                for a, b in zip(piece, piece[1:])
            )
            if plen < 3.5:
                continue
            if plen < 18.0 and _inside_intersection_box(mid_pt[0], mid_pt[1], extra_m=0.0):
                continue
            features.append(_emit_marking(piece, mk, layer_name))
            counts[mk] += 1

    # Pass 3: Emit road lane markings and rotated Point turn-lane arrow symbols
    for spec in road_specs:
        pts = spec["pts"]
        cum = spec["cum"]
        tangents_full = spec["tangents"]
        total_len = spec["total_len"]
        lon0, lat0, mx, my = spec["lon0"], spec["lat0"], spec["mx"], spec["my"]

        # Never cap intersection setbacks to a fraction of total_len: interior dual-carriageway
        # links inside an intersection (where start_setback + end_setback >= total_len) must
        # emit ZERO car lane dividers inside the intersection box.
        s0_line = max(spec["start_setback"], spec["start_taper"])
        s1_line = total_len - max(spec["end_setback"], spec["end_taper"])

        if s1_line - s0_line >= 4.0:
            sub_pts = _slice_local_polyline(pts, cum, s0_line, s1_line)
            if len(sub_pts) >= 2:
                sub_t = _compute_vertex_tangents(sub_pts)
                m_n = len(sub_pts)
                for y_off in spec["yellow_offs"]:
                    _emit_car_line(
                        _offset_local_to_lonlat(sub_pts, sub_t, [y_off] * m_n, lon0, lat0, mx, my),
                        "center_yellow",
                    )
                for d_off, mk in spec["dash_offs"]:
                    _emit_car_line(
                        _offset_local_to_lonlat(sub_pts, sub_t, [d_off] * m_n, lon0, lat0, mx, my),
                        mk,
                    )

        # Turn-lane arrows: forward lanes (rotated Point SDF icon)
        tl_fwd = spec["tl_fwd"]
        n_fwd = spec["n_fwd"]
        n_bwd = spec["n_bwd"]
        n_both = spec["n_both"]
        x_l = spec["x_l"]
        lane_w = spec["lane_w"]
        end_setback = spec["end_setback"]
        start_setback = spec["start_setback"]
        s0_inter = min(total_len * 0.35, start_setback)
        s1_inter = max(s0_inter, total_len - min(total_len * 0.35, end_setback))

        if tl_fwd and len(tl_fwd) == n_fwd and total_len >= 16.0:
            arrow_positions = []
            s_arrow = max(4.0, s1_inter - 4.5) if end_setback > 0 else max(4.0, total_len - 12.0)
            if 2.5 < s_arrow < total_len - 1.5:
                arrow_positions.append(s_arrow)
            if total_len >= 85.0 and s_arrow - 42.0 >= s0_inter + 10.0:
                arrow_positions.append(s_arrow - 42.0)

            fwd_start = x_l + (n_bwd + n_both) * lane_w
            for s_pos in arrow_positions:
                (apx, apy), (atx, aty) = _sample_at_s(pts, cum, tangents_full, s_pos)
                a_lon = lon0 + apx / mx
                a_lat = lat0 + apy / my
                # If arrow lands on/near an aerial painted stop bar, push it 5.5m upstream
                if _near_aerial_stop_bar(a_lon, a_lat, radius_m=3.8):
                    shifted = s_pos - 5.5
                    if shifted < 2.0:
                        continue
                    (apx, apy), (atx, aty) = _sample_at_s(pts, cum, tangents_full, shifted)
                    a_lon = lon0 + apx / mx
                    a_lat = lat0 + apy / my
                    if _near_aerial_stop_bar(a_lon, a_lat, radius_m=2.8):
                        continue
                if _inside_intersection_box(a_lon, a_lat, extra_m=2.0):
                    continue
                if not _claim_arrow_cluster(a_lon, a_lat, atx, aty):
                    continue
                anx, any_ = aty, -atx
                bearing = _bearing_deg(atx, aty)
                for lane_i, turn_spec in enumerate(tl_fwd):
                    icon = map_turn_spec_to_icon(turn_spec)
                    if not icon:
                        continue
                    lat_off = fwd_start + (lane_i + 0.5) * lane_w
                    cx = apx + anx * lat_off
                    cy = apy + any_ * lat_off
                    features.append(_emit_turn_arrow_point(
                        lon0 + cx / mx,
                        lat0 + cy / my,
                        icon,
                        bearing,
                        layer_name,
                    ))
                    counts["turn_arrow"] += 1

        # Turn-lane arrows: backward lanes (pointing backward)
        tl_bwd = spec["tl_bwd"]
        if tl_bwd and len(tl_bwd) == n_bwd and not spec["ow"] and total_len >= 16.0:
            arrow_positions = []
            s_arrow = min(total_len - 4.0, s0_inter + 4.5) if start_setback > 0 else min(total_len - 4.0, 12.0)
            if 1.5 < s_arrow < total_len - 2.5:
                arrow_positions.append(s_arrow)
            if total_len >= 85.0 and s_arrow + 42.0 <= s1_inter - 10.0:
                arrow_positions.append(s_arrow + 42.0)

            for s_pos in arrow_positions:
                (apx, apy), (atx, aty) = _sample_at_s(pts, cum, tangents_full, s_pos)
                btx, bty = -atx, -aty
                a_lon = lon0 + apx / mx
                a_lat = lat0 + apy / my
                # If arrow lands on/near an aerial painted stop bar, push it 5.5m upstream (along +s for backward lane)
                if _near_aerial_stop_bar(a_lon, a_lat, radius_m=3.8):
                    shifted = s_pos + 5.5
                    if shifted > total_len - 2.0:
                        continue
                    (apx, apy), (atx, aty) = _sample_at_s(pts, cum, tangents_full, shifted)
                    btx, bty = -atx, -aty
                    a_lon = lon0 + apx / mx
                    a_lat = lat0 + apy / my
                    if _near_aerial_stop_bar(a_lon, a_lat, radius_m=2.8):
                        continue
                if _inside_intersection_box(a_lon, a_lat, extra_m=2.0):
                    continue
                if not _claim_arrow_cluster(a_lon, a_lat, btx, bty):
                    continue
                anx, any_ = aty, -atx
                bearing = _bearing_deg(btx, bty)
                for lane_i, turn_spec in enumerate(tl_bwd):
                    icon = map_turn_spec_to_icon(turn_spec)
                    if not icon:
                        continue
                    lat_off = x_l + (n_bwd - 0.5 - lane_i) * lane_w
                    cx = apx + anx * lat_off
                    cy = apy + any_ * lat_off
                    features.append(_emit_turn_arrow_point(
                        lon0 + cx / mx,
                        lat0 + cy / my,
                        icon,
                        bearing,
                        layer_name,
                    ))
                    counts["turn_arrow"] += 1

    # Pass 4: Emit smooth S-curve tapers across mid-block lane/centerline transitions
    for i_a, end_a, i_b, end_b in taper_pairs:
        sa = road_specs[i_a]
        sb = road_specs[i_b]

        def _end_pts(spec: dict, which: str, offs: list[float]) -> tuple[list[list[float]], tuple[float, float]]:
            s_val = spec["start_taper"] if which == "start" else (spec["total_len"] - spec["end_taper"])
            (px, py), (tx, ty) = _sample_at_s(spec["pts"], spec["cum"], spec["tangents"], s_val)
            nx, ny = ty, -tx
            world = [
                [spec["lon0"] + (px + nx * o) / spec["mx"], spec["lat0"] + (py + ny * o) / spec["my"]]
                for o in offs
            ]
            # Direction pointing INTO the shared transition node
            t_in = (-tx, -ty) if which == "start" else (tx, ty)
            return world, t_in

        if sa["yellow_offs"] and sb["yellow_offs"]:
            ya, t_a_in = _end_pts(sa, end_a, sa["yellow_offs"])
            yb, _t_b_in = _end_pts(sb, end_b, sb["yellow_offs"])
            d_direct = (
                math.hypot((ya[0][0] - yb[0][0]) * sa["mx"], (ya[0][1] - yb[0][1]) * sa["my"])
                + math.hypot((ya[1][0] - yb[1][0]) * sa["mx"], (ya[1][1] - yb[1][1]) * sa["my"])
            )
            d_swap = (
                math.hypot((ya[0][0] - yb[1][0]) * sa["mx"], (ya[0][1] - yb[1][1]) * sa["my"])
                + math.hypot((ya[1][0] - yb[0][0]) * sa["mx"], (ya[1][1] - yb[0][1]) * sa["my"])
            )
            pairs = [(ya[0], yb[0]), (ya[1], yb[1])] if d_direct <= d_swap else [(ya[0], yb[1]), (ya[1], yb[0])]
            for p_start, p_end in pairs:
                taper_ll = _build_hermite_taper(p_start, p_end, t_a_in)
                taper_pieces = (
                    _clip_line_outside_throats(taper_ll, aerial_clip_throats, planes_key="sharrow_planes")[0]
                    if aerial_clip_throats
                    else [taper_ll]
                )
                for piece in taper_pieces:
                    features.append(_emit_marking(piece, "center_yellow", layer_name))
                    counts["center_yellow_tapers"] += 1

        # Also smoothly connect matching white lane dividers within <= 1.65 m laterally across the taper
        # using globally nearest-first pairing so dividers never cross each other.
        if sa["dash_offs"] and sb["dash_offs"]:
            da, t_a_in = _end_pts(sa, end_a, [o for o, _ in sa["dash_offs"]])
            db, _t_b_in = _end_pts(sb, end_b, [o for o, _ in sb["dash_offs"]])
            cand_pairs: list[tuple[float, int, int]] = []
            for i, pa in enumerate(da):
                for j, pb in enumerate(db):
                    dx = (pb[0] - pa[0]) * sa["mx"]
                    dy = (pb[1] - pa[1]) * sa["my"]
                    lat = abs(dx * t_a_in[1] - dy * t_a_in[0])
                    if lat <= 1.65:
                        cand_pairs.append((lat, i, j))
            cand_pairs.sort()
            used_a: set[int] = set()
            used_b: set[int] = set()
            for _lat, i, j in cand_pairs:
                if i in used_a or j in used_b:
                    continue
                used_a.add(i)
                used_b.add(j)
                taper_ll = _build_hermite_taper(da[i], db[j], t_a_in)
                taper_pieces = (
                    _clip_line_outside_throats(taper_ll, aerial_clip_throats, planes_key="sharrow_planes")[0]
                    if aerial_clip_throats
                    else [taper_ll]
                )
                for piece in taper_pieces:
                    features.append(_emit_marking(piece, "lane_dash", layer_name))
                    counts["lane_dash_tapers"] += 1

    # Append OSM marked crosswalks & standalone crossing-node crosswalks built before Pass 3
    features.extend(osm_cw_features)

    # Emit parametric aerial-reconstructed intersection markings (clipping crosswalks flush inside curbs)
    for raw_f in aerial_raw_features:
        props = dict(raw_f.get("properties") or {})
        mk = str(props.get("mark_kind") or "").strip()
        if not mk:
            continue
        geom = raw_f["geometry"]
        if mk == "crosswalk" and geom.get("type") == "LineString" and len(geom.get("coordinates") or []) >= 2:
            clipped_cws = _clip_crosswalk_to_pavement_curbs(
                geom["coordinates"], curb_grid, curb_inset_m=0.10, min_span_m=2.0
            )
            for piece in clipped_cws:
                features.append({
                    "type": "Feature",
                    "properties": dict(props),
                    "geometry": {"type": "LineString", "coordinates": piece},
                    "tippecanoe": {
                        "layer": layer_name,
                        "minzoom": MARKINGS_MIN_ZOOM,
                        "maxzoom": MARKINGS_MAX_ZOOM,
                    },
                })
                counts[f"aerial_{mk}"] += 1
                counts["crosswalk"] += 1
            continue
        features.append({
            "type": "Feature",
            "properties": props,
            "geometry": geom,
            "tippecanoe": {
                "layer": layer_name,
                "minzoom": MARKINGS_MIN_ZOOM,
                "maxzoom": MARKINGS_MAX_ZOOM,
            },
        })
        counts[f"aerial_{mk}"] += 1
        if mk == "bike_crosswalk":
            counts["bike_crosswalk"] += 1

    stats = {
        "marking_features": len(features),
        "center_yellow": counts["center_yellow"],
        "center_yellow_tapers": counts["center_yellow_tapers"],
        "lane_dash": counts["lane_dash"],
        "lane_dash_tapers": counts["lane_dash_tapers"],
        "lane_solid": counts["lane_solid"],
        "turn_arrow": counts["turn_arrow"],
        "crosswalk": counts["crosswalk"],
        "bike_crosswalk": counts["bike_crosswalk"],
        "crosswalk_node_synthesized": counts["crosswalk_node_synthesized"],
        "cycleway_connector_crossings_suppressed": counts["cycleway_connector_crossings_suppressed"],
        "aerial_intersections": len(aerial_zones),
        "aerial_features": len(aerial_raw_features),
        "aerial_stop_bar": counts["aerial_stop_bar"],
        "aerial_bike_box": counts["aerial_bike_box"],
        "aerial_bike_merge_zone": counts["aerial_bike_merge_zone"],
        "aerial_protected_corner_bikeway": counts["aerial_protected_corner_bikeway"],
        "osm_crosswalk_suppressed_by_aerial": counts["osm_crosswalk_suppressed_by_aerial"],
    }
    return features, stats
