"""Stage 3: Hybrid GIS-to-OSM Visual Conflation.

Projects official city/county/regional GIS bike inventory onto OpenStreetMap's
connected, intersection-snapped road-and-trail geometry (read-only from cached
``backend/*_osm_data.json`` files) while preserving 100% of official bike
inventory and leaving the routing engine completely untouched.

Contract: ``run(geojson: dict, config: dict) -> tuple[dict, dict]`` (zero input mutation).

Key behaviors:
  1. Facility-aware matching (authority-ordered with topological continuity):
     - On-street GIS (``lanes``, ``protected``, ``designated``) matches ONLY
       bikeable OSM ``road`` ways (never motorways, toll roads, proposed/construction,
       or ``bicycle=no`` expressways), collapsing dual-curb bike lanes onto one
       clean road centerline with exact shared intersection nodes.
     - Single median centerlines sitting strictly between opposing ``oneway=yes``
       dual carriageways stay centered rather than shifting sideways into adjacent
       off-street paths or bouncing across medians.
     - Off-street GIS (``paths:paved``, ``paths:sidepath``, ``paths:soft``) matches
       ONLY OSM ``offstreet`` ways (``cycleway``, ``path``, ``footway``, ``track``,
       ``bridleway``, ``pedestrian``), never snapping separated paths onto roads.
     - Official loops (``source_region == "official_loop"`` / ``route_category == "featured"``)
       and micro crosswalk ``connectors`` pass through intact with highest precedence.
  2. Attribute merging & agency precedence:
     - Features are matched in authority order (featured + local city > county >
       DRCOG > COTREX) with claim-gravity pulling overlapping regional agency lines
       onto the exact same OSM edge so they merge into ONE clean feature with
       merged trail labels and highest prominence category/tier.
  3. Exact intersection, crossing, T-junction & mid-block handling:
     - Short-of-intersection end (``<= 30 m`` from OSM intersection/continuation node):
       extended cleanly to the OSM node so corners meet with zero gap.
     - Short intersection / crossing gap (``1-2`` unmatched OSM edges totaling ``<= 55 m``
       between compatible matched edges): promoted with corridor attributes.
     - Short 1-edge T-junction connector (``<= 25 m``) and direct straight-ahead
       T-junction closure (``<= 16 m``): connects undershooting spurs cleanly into
       crossing corridors.
     - Continuous GIS crossings across unmapped OSM road gaps are always preserved
       anchored between the matched OSM curb nodes (zero holes cut into trails).
     - Genuine mid-block termination (``> 30 m`` from next intersection): OSM edge
       is split at the exact projected point where the official GIS facility stops.
  4. Unmatched GIS fallback (zero lost official inventory):
     - Any unmatched GIS segment (or continuous unmatched sub-run ``>= 25 m``) is
       kept intact as a fallback feature, and endpoints within ``<= 15 m`` of a
       layer-compatible OSM bike/intersection node (or matched bike segment) snap
       cleanly onto the connected network.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
import os

from .common import (
    DEFAULT_LAYER_NAME,
    DEFAULT_MIN_ZOOM,
    DEFAULT_TIER_MIN_ZOOM,
    copy_feature,
    copy_geojson,
    feature_authority_key,
    merge_bike_route_labels,
    parse_osm_width_m,
    point_distance_m,
    point_to_segment_m,
    polyline_cumulative_lengths,
    polyline_length_m,
    project_point_onto_polyline,
    resolve_bike_route_width_m,
    scale_x,
    slice_polyline_by_distance,
)
from . import gis_hygiene

DEFAULT_CONFIG: dict = {
    "region_id": None,
    "osm_files": None,
    "osm_data": None,  # Optional inline Overpass JSON dict (for unit tests)
    "layer_name": DEFAULT_LAYER_NAME,
    "min_zoom": DEFAULT_MIN_ZOOM,
    "road_match_radius_m": 22.0,
    "offstreet_match_radius_m": 22.0,
    "min_alignment": 0.80,
    "sample_step_m": 8.0,
    "extend_to_node_m": 30.0,
    "dead_end_snap_m": 12.0,
    "max_bridge_gap_m": 55.0,
    "max_bridge_edges": 2,
    "max_tj_bridge_m": 25.0,
    "max_tj_direct_snap_m": 15.5,
    "min_fallback_len_m": 25.0,
    "min_featured_fallback_len_m": 2.0,
    "fallback_snap_m": 15.0,
    "max_coalesce_len_m": 800.0,
}

ONSTREET_CATEGORIES: frozenset[str] = frozenset({"lanes", "protected", "designated"})
OFFSTREET_CATEGORIES: frozenset[str] = frozenset({"paths"})

_FORBIDDEN_HIGHWAYS: frozenset[str] = frozenset({
    "motorway",
    "motorway_link",
    "proposed",
    "construction",
    "raceway",
    "bus_guideway",
    "escape",
    "steps",
    "escalator",
    "elevator",
    "corridor",
    "planned",
    "abandoned",
    "razed",
})

_EXPRESSWAY_HIGHWAYS: frozenset[str] = frozenset({
    "trunk",
    "trunk_link",
    "primary",
    "primary_link",
})

_LINK_HIGHWAYS: frozenset[str] = frozenset({
    "trunk_link",
    "primary_link",
    "secondary_link",
    "tertiary_link",
})

_MAJOR_ROAD_HIGHWAYS: frozenset[str] = frozenset({
    "trunk",
    "trunk_link",
    "primary",
    "primary_link",
    "secondary",
    "secondary_link",
    "tertiary",
    "tertiary_link",
})

_DEDICATED_CYCLEWAY_VALUES: frozenset[str] = frozenset({
    "lane",
    "track",
    "shoulder",
    "opposite_lane",
    "opposite_track",
})

_SHARROW_CYCLEWAY_VALUES: frozenset[str] = frozenset({
    "shared_lane",
    "share_busway",
})

_ROAD_HIGHWAYS: frozenset[str] = frozenset({
    "trunk",
    "trunk_link",
    "primary",
    "primary_link",
    "secondary",
    "secondary_link",
    "tertiary",
    "tertiary_link",
    "unclassified",
    "residential",
    "living_street",
    "road",
    "busway",
})

_OFFSTREET_HIGHWAYS: frozenset[str] = frozenset({
    "cycleway",
    "path",
    "footway",
    "track",
    "bridleway",
    "pedestrian",
})

_EXCLUDED_SERVICE_TYPES: frozenset[str] = frozenset({
    "parking_aisle",
    "driveway",
    "drive-through",
    "emergency_access",
})


def _parse_osm_layer(tags: dict) -> int:
    raw = str(tags.get("layer") or "").strip()
    if raw:
        try:
            return int(float(raw.split(";")[0].strip()))
        except (TypeError, ValueError):
            pass
    bridge = str(tags.get("bridge") or "").strip().lower()
    if bridge and bridge not in {"no", "false", "0"}:
        return 1
    tunnel = str(tags.get("tunnel") or "").strip().lower()
    if tunnel and tunnel not in {"no", "false", "0"}:
        return -1
    return 0


def _classify_osm_way(tags: dict) -> str | None:
    """Return ``'road'``, ``'offstreet'``, or ``None`` (excluded/forbidden)."""
    hw = str(tags.get("highway") or "").strip().lower()
    if not hw or hw in _FORBIDDEN_HIGHWAYS:
        return None
    if hw in {"proposed", "construction"}:
        return None

    toll = str(tags.get("toll") or "").strip().lower()
    if toll in {"yes", "lane"}:
        return None

    bike = str(tags.get("bicycle") or "").strip().lower()
    motorroad = str(tags.get("motorroad") or "").strip().lower()
    if motorroad == "yes":
        return None

    if hw in _ROAD_HIGHWAYS:
        if bike == "no" and hw in _EXPRESSWAY_HIGHWAYS:
            return None
        return "road"

    if hw == "service":
        svc = str(tags.get("service") or "").strip().lower()
        if svc in _EXCLUDED_SERVICE_TYPES:
            return None
        access = str(tags.get("access") or "").strip().lower()
        if access in {"private", "no"} and bike not in {"yes", "designated", "permissive"}:
            return None
        if bike in {"yes", "designated", "permissive"}:
            return "road"
        return None

    if hw in _OFFSTREET_HIGHWAYS:
        footway = str(tags.get("footway") or "").strip().lower()
        if bike == "no" and footway != "crossing":
            return None
        return "offstreet"

    return None


def _resolve_default_osm_files(region_id: str | None) -> list[str]:
    """Resolve cached OSM JSON files for ``region_id`` via graph_cache (stdlib-only)."""
    try:
        try:
            from graph_cache import (
                REGIONS,
                UNIFIED_GRAPH_CONFIG,
                UNIFIED_GRAPH_ID,
                iter_configured_source_files,
            )
        except ImportError:
            from backend.graph_cache import (
                REGIONS,
                UNIFIED_GRAPH_CONFIG,
                UNIFIED_GRAPH_ID,
                iter_configured_source_files,
            )

        target = region_id or UNIFIED_GRAPH_ID
        cfg = UNIFIED_GRAPH_CONFIG if target == UNIFIED_GRAPH_ID else REGIONS.get(target, UNIFIED_GRAPH_CONFIG)
        files = [
            p
            for p in iter_configured_source_files(cfg, "osm_cache_file", "osm_cache_files")
            if p and os.path.isfile(p)
        ]
        if files:
            return files
    except Exception:
        pass

    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    unified_pbf = os.path.join(backend_dir, "front_range.osm.pbf")
    if os.path.isfile(unified_pbf):
        return [unified_pbf]
    defaults = [
        os.path.join(backend_dir, "boulder_osm_data.json"),
        os.path.join(backend_dir, "broomfield_osm_data.json"),
        os.path.join(backend_dir, "front_range_corridor_osm_data.json"),
        os.path.join(backend_dir, "denver_corridor_osm_data.json"),
        os.path.join(backend_dir, "denver_metro_osm_data.json"),
    ]
    return [p for p in defaults if os.path.isfile(p)]


def _segs_intersect(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
    *,
    allow_target_vertex: bool = False,
) -> bool:
    """Return True if segment (a->b) crosses segment (c->d)."""
    def _orient(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    if allow_target_vertex:
        return (o3 * o4 < 0.0) and (o1 * o2 <= 0.0) and (o1 != 0.0 or o2 != 0.0)
    return (o1 * o2 < 0.0) and (o3 * o4 < 0.0)


def _outward_tangent(coords: list, at_end: bool) -> tuple[float, float]:
    """Unit tangent vector in local meter plane pointing OUTWARD from endpoint."""
    if len(coords) < 2:
        return (0.0, 0.0)
    if not at_end:
        ax, ay = float(coords[0][0]), float(coords[0][1])
        sx = scale_x(ay)
        for pt in coords[1:]:
            dx = (ax - float(pt[0])) * sx
            dy = (ay - float(pt[1])) * 110540.0
            d = math.hypot(dx, dy)
            if d > 1e-4:
                return (dx / d, dy / d)
    else:
        ax, ay = float(coords[-1][0]), float(coords[-1][1])
        sx = scale_x(ay)
        for pt in reversed(coords[:-1]):
            dx = (ax - float(pt[0])) * sx
            dy = (ay - float(pt[1])) * 110540.0
            d = math.hypot(dx, dy)
            if d > 1e-4:
                return (dx / d, dy / d)
    return (0.0, 0.0)


class _OsmEdge:
    __slots__ = (
        "edge_id",
        "way_id",
        "way_class",
        "highway",
        "footway",
        "oneway",
        "is_link",
        "layer",
        "road_class",
        "cycleway",
        "cycleway_left",
        "cycleway_right",
        "cycleway_both",
        "bicycle",
        "osm_width_m",
        "has_right_turn_fwd",
        "has_right_turn_bwd",
        "has_parking_fwd",
        "has_parking_bwd",
        "u",
        "v",
        "node_ids",
        "coords",
        "cum_lens",
        "length_m",
        "start_tangent",
        "end_tangent",
        "side_pref",
    )

    def __init__(
        self,
        edge_id: int,
        way_id: int,
        way_class: str,
        highway: str,
        footway: str,
        oneway: bool,
        layer: int,
        node_ids: list[int],
        coords: list[list[float]],
        cycleway: str = "",
        cycleway_left: str = "",
        cycleway_right: str = "",
        cycleway_both: str = "",
        bicycle: str = "",
        osm_width_m: float | None = None,
        has_right_turn_fwd: bool = False,
        has_right_turn_bwd: bool = False,
        has_parking_fwd: bool | None = None,
        has_parking_bwd: bool | None = None,
    ):
        self.edge_id = edge_id
        self.way_id = way_id
        self.way_class = way_class
        self.highway = highway
        self.footway = footway
        self.oneway = oneway
        self.is_link = highway in _LINK_HIGHWAYS
        self.layer = layer
        self.road_class = (
            ("major" if highway in _MAJOR_ROAD_HIGHWAYS else "minor")
            if way_class == "road"
            else ""
        )
        self.cycleway = cycleway
        self.cycleway_left = cycleway_left
        self.cycleway_right = cycleway_right
        self.cycleway_both = cycleway_both
        self.bicycle = bicycle
        self.osm_width_m = osm_width_m
        self.has_right_turn_fwd = has_right_turn_fwd
        self.has_right_turn_bwd = has_right_turn_bwd
        self.has_parking_fwd = has_parking_fwd
        self.has_parking_bwd = has_parking_bwd
        self.u = node_ids[0]
        self.v = node_ids[-1]
        self.node_ids = node_ids
        self.coords = coords
        self.cum_lens = polyline_cumulative_lengths(coords)
        self.length_m = self.cum_lens[-1]
        self.start_tangent = _outward_tangent(coords, at_end=False)
        self.end_tangent = _outward_tangent(coords, at_end=True)

        avg_lon = 0.5 * (coords[0][0] + coords[-1][0])
        avg_lat = 0.5 * (coords[0][1] + coords[-1][1])
        dx_span = abs(coords[-1][0] - coords[0][0]) * math.cos(math.radians(avg_lat))
        dy_span = abs(coords[-1][1] - coords[0][1])
        self.side_pref = (
            avg_lon * 111320.0 * math.cos(math.radians(avg_lat))
            if dy_span >= dx_span
            else -avg_lat * 110540.0
        )


class _OsmWayGraph:
    """Topological intersection-split OSM road & off-street graph with spatial segment grids."""

    def __init__(self, cell_deg: float = 0.0005):
        self.cell_deg = float(cell_deg)
        self.inv_cell = 1.0 / self.cell_deg
        self.nodes: dict[int, tuple[float, float]] = {}
        self.edges: list[_OsmEdge] = []
        self.node_edges: dict[int, list[int]] = defaultdict(list)
        self.node_class_edges: dict[tuple[str, int], list[int]] = defaultdict(list)
        self.node_layers: dict[int, set[int]] = defaultdict(set)
        self.node_classes: dict[int, set[str]] = defaultdict(set)
        self.grids: dict[str, dict[tuple[int, int], list[tuple]]] = {
            "road": defaultdict(list),
            "offstreet": defaultdict(list),
        }
        self.raw_ways_loaded = 0
        self.raw_ways_kept = 0

    def load_elements(
        self,
        payloads: list[dict],
        *,
        preloaded_nodes: dict[int, tuple[float, float]] | None = None,
        preloaded_ways: list[dict] | None = None,
    ) -> None:
        nodes: dict[int, tuple[float, float]] = preloaded_nodes if preloaded_nodes is not None else {}
        seen_ways: set[int] = set()
        kept_ways: list[tuple[int, str, str, str, bool, int, str, str, str, str, list[int]]] = []

        if preloaded_nodes is None:
            for data in payloads:
                elements = data.get("elements") or ()
                for el in elements:
                    if el.get("type") == "node" and "lat" in el and "lon" in el:
                        nid = el.get("id")
                        if nid is not None and nid not in nodes:
                            nodes[nid] = (float(el["lon"]), float(el["lat"]))

        way_iter = (
            preloaded_ways
            if preloaded_ways is not None
            else (
                el
                for data in payloads
                for el in (data.get("elements") or ())
                if el.get("type") == "way"
            )
        )
        for el in way_iter:
                wid = el.get("id")
                if wid is not None:
                    if wid in seen_ways:
                        continue
                    seen_ways.add(wid)
                self.raw_ways_loaded += 1
                tags = el.get("tags") or {}
                wclass = _classify_osm_way(tags)
                if wclass is None:
                    continue
                raw_nds = [nid for nid in (el.get("nodes") or ()) if nid in nodes]
                if len(raw_nds) < 2:
                    continue
                hw = str(tags.get("highway") or "").strip().lower()
                fw = str(tags.get("footway") or "").strip().lower()
                ow_raw = str(tags.get("oneway") or "").strip().lower()
                oneway = ow_raw in {"yes", "1", "true", "-1"}
                cw = str(tags.get("cycleway") or "").strip().lower()
                cw_l = str(tags.get("cycleway:left") or "").strip().lower()
                cw_r = str(tags.get("cycleway:right") or "").strip().lower()
                cw_b = str(tags.get("cycleway:both") or "").strip().lower()
                bike_tag = str(tags.get("bicycle") or "").strip().lower()
                if wclass == "road":
                    osm_w_m = (
                        parse_osm_width_m(tags.get("cycleway:width"))
                        or parse_osm_width_m(tags.get("cycleway:both:width"))
                        or parse_osm_width_m(tags.get("cycleway:right:width"))
                        or parse_osm_width_m(tags.get("cycleway:left:width"))
                    )
                else:
                    osm_w_m = parse_osm_width_m(tags.get("width"))
                tl_fwd = str(tags.get("turn:lanes:forward") or (tags.get("turn:lanes") if oneway else "") or "").lower()
                tl_bwd = str(tags.get("turn:lanes:backward") or "").lower()
                # Require at least 2 lanes in that travel direction so a single-lane channelized
                # right-turn slip branch (e.g. oneway=yes, lanes=1, turn:lanes=right) is not
                # treated as an interior bike lane beside a separate right-turn pocket.
                has_rt_fwd = "|" in tl_fwd and "right" in tl_fwd.split("|")[-1]
                has_rt_bwd = "|" in tl_bwd and "right" in tl_bwd.split("|")[-1]

                def _parse_parking_side(side_key: str) -> bool | None:
                    for key in (
                        f"parking:{side_key}",
                        f"parking:lane:{side_key}",
                        "parking:both",
                        "parking:lane:both",
                    ):
                        val = str(tags.get(key) or "").strip().lower()
                        if not val:
                            continue
                        if val in ("no", "none", "separate"):
                            return False
                        if val in (
                            "lane",
                            "parallel",
                            "diagonal",
                            "perpendicular",
                            "street_side",
                            "half_on_kerb",
                            "on_kerb",
                            "marked",
                            "yes",
                        ):
                            return True
                    return None

                has_park_fwd = _parse_parking_side("right")
                has_park_bwd = _parse_parking_side("left")
                if oneway and str(tags.get("lanes") or "").strip() == "1" and tl_fwd and "|" not in tl_fwd:
                    # Single-lane channelized turn slip (e.g. turn:lanes=right) has no curbside parking
                    if has_park_fwd is None:
                        has_park_fwd = False
                    if has_park_bwd is None:
                        has_park_bwd = False

                if ow_raw == "-1":
                    # Normalize reverse oneway so u -> v always matches traffic direction
                    raw_nds = list(reversed(raw_nds))
                    cw_l, cw_r = cw_r, cw_l
                    has_rt_fwd, has_rt_bwd = has_rt_bwd, has_rt_fwd
                    has_park_fwd, has_park_bwd = has_park_bwd, has_park_fwd
                layer = _parse_osm_layer(tags)
                kept_ways.append((
                    wid if wid is not None else len(kept_ways),
                    wclass,
                    hw,
                    fw,
                    oneway,
                    layer,
                    cw,
                    cw_l,
                    cw_r,
                    cw_b,
                    bike_tag,
                    osm_w_m,
                    has_rt_fwd,
                    has_rt_bwd,
                    has_park_fwd,
                    has_park_bwd,
                    raw_nds,
                ))
                self.raw_ways_kept += 1

        self.nodes = nodes
        if not kept_ways:
            return

        node_ref_count: Counter = Counter()
        for _wid, _wclass, _hw, _fw, _ow, _layer, _cw, _cwl, _cwr, _cwb, _bike, _owm, _rtf, _rtb, _pkf, _pkb, nds in kept_ways:
            for nid in nds:
                node_ref_count[nid] += 1

        for wid, wclass, hw, fw, oneway, layer, cw, cw_l, cw_r, cw_b, bike_tag, osm_w_m, has_rt_fwd, has_rt_bwd, has_park_fwd, has_park_bwd, nds in kept_ways:
            n_len = len(nds)
            split_indices = [0]
            for idx in range(1, n_len - 1):
                if node_ref_count[nds[idx]] >= 2:
                    split_indices.append(idx)
            split_indices.append(n_len - 1)

            for a_i, b_i in zip(split_indices, split_indices[1:]):
                sub_nds = nds[a_i : b_i + 1]
                if len(sub_nds) < 2:
                    continue
                coords = [[nodes[nid][0], nodes[nid][1]] for nid in sub_nds]
                if polyline_length_m(coords) < 0.5:
                    continue
                eid = len(self.edges)
                edge = _OsmEdge(
                    eid,
                    wid,
                    wclass,
                    hw,
                    fw,
                    oneway,
                    layer,
                    sub_nds,
                    coords,
                    cycleway=cw,
                    cycleway_left=cw_l,
                    cycleway_right=cw_r,
                    cycleway_both=cw_b,
                    bicycle=bike_tag,
                    osm_width_m=osm_w_m,
                    has_right_turn_fwd=has_rt_fwd,
                    has_right_turn_bwd=has_rt_bwd,
                    has_parking_fwd=has_park_fwd,
                    has_parking_bwd=has_park_bwd,
                )
                self.edges.append(edge)
                self.node_edges[edge.u].append(eid)
                self.node_edges[edge.v].append(eid)
                self.node_class_edges[(wclass, edge.u)].append(eid)
                self.node_class_edges[(wclass, edge.v)].append(eid)
                self.node_layers[edge.u].add(layer)
                self.node_layers[edge.v].add(layer)
                self.node_classes[edge.u].add(wclass)
                self.node_classes[edge.v].add(wclass)
                self._index_edge_segments(edge)

    def _index_edge_segments(self, edge: _OsmEdge) -> None:
        grid = self.grids[edge.way_class]
        inv = self.inv_cell
        coords = edge.coords
        cum = edge.cum_lens
        eid = edge.edge_id
        for i in range(len(coords) - 1):
            x1, y1 = coords[i][0], coords[i][1]
            x2, y2 = coords[i + 1][0], coords[i + 1][1]
            seg_len = cum[i + 1] - cum[i]
            if seg_len <= 1e-4:
                continue
            sx = scale_x(0.5 * (y1 + y2))
            dx = (x2 - x1) * sx
            dy = (y2 - y1) * 110540.0
            tx, ty = dx / seg_len, dy / seg_len
            item = (x1, y1, x2, y2, tx, ty, cum[i], seg_len, eid)
            cx0 = int(math.floor(min(x1, x2) * inv))
            cx1 = int(math.floor(max(x1, x2) * inv))
            cy0 = int(math.floor(min(y1, y2) * inv))
            cy1 = int(math.floor(max(y1, y2) * inv))
            if (cx1 - cx0) > 40 or (cy1 - cy0) > 40:
                continue
            for cx in range(cx0, cx1 + 1):
                for cy in range(cy0, cy1 + 1):
                    grid[(cx, cy)].append(item)

    def node_degree(self, nid: int) -> int:
        return len(self.node_edges.get(nid, ()))

    def edges_within_2_hops(self, eid: int) -> tuple[set[int], set[int]]:
        """Return (1-hop connected edges sharing u/v, 2-hop edges reachable across a <=60 m junction)."""
        e = self.edges[eid]
        wclass = e.way_class
        hop1: set[int] = set()
        hop2: set[int] = set()
        for nid in (e.u, e.v):
            for nb in self.node_class_edges.get((wclass, nid), ()):
                if nb != eid:
                    hop1.add(nb)
        for h1 in hop1:
            e1 = self.edges[h1]
            if e1.length_m > 60.0:
                continue
            for nid in (e1.u, e1.v):
                if nid == e.u or nid == e.v:
                    continue
                for nb2 in self.node_class_edges.get((wclass, nid), ()):
                    if nb2 != eid and nb2 not in hop1:
                        hop2.add(nb2)
        return hop1, hop2

    def find_osm_path_within(self, e_a: _OsmEdge, e_b: _OsmEdge, max_dist_m: float = 55.0) -> list[int] | None:
        """Return 0-to-2 bridging OSM edge IDs connecting e_a and e_b within max_dist_m, or None."""
        if e_a.edge_id == e_b.edge_id:
            return []
        if {e_a.u, e_a.v} & {e_b.u, e_b.v}:
            return []
        wclass = e_a.way_class
        targets = {e_b.u, e_b.v}
        best: tuple[float, list[int]] | None = None
        for n1 in (e_a.u, e_a.v):
            for b1_id in self.node_class_edges.get((wclass, n1), ()):
                b1 = self.edges[b1_id]
                if b1.length_m > max_dist_m or (wclass == "road" and b1.is_link):
                    continue
                mid = b1.v if b1.u == n1 else b1.u
                if mid in targets:
                    if best is None or b1.length_m < best[0]:
                        best = (b1.length_m, [b1_id])
                    continue
                for b2_id in self.node_class_edges.get((wclass, mid), ()):
                    if b2_id == b1_id:
                        continue
                    b2 = self.edges[b2_id]
                    if wclass == "road" and b2.is_link:
                        continue
                    tot = b1.length_m + b2.length_m
                    if tot > max_dist_m:
                        continue
                    n2 = b2.v if b2.u == mid else b2.u
                    if n2 in targets:
                        if best is None or tot < best[0]:
                            best = (tot, [b1_id, b2_id])
        return best[1] if best is not None else None

    def crosses_parallel_road(
        self,
        lon1: float,
        lat1: float,
        lon2: float,
        lat2: float,
        ref_tx: float,
        ref_ty: float,
        expected_layer: int,
        *,
        min_parallel_dot: float = 0.50,
    ) -> bool:
        """Return True if segment (lon1,lat1)->(lon2,lat2) crosses an OSM road running parallel to (ref_tx,ref_ty)."""
        road_grid = self.grids["road"]
        if not road_grid or (ref_tx == 0.0 and ref_ty == 0.0):
            return False
        inv = self.inv_cell
        cx0 = int(math.floor(min(lon1, lon2) * inv))
        cx1 = int(math.floor(max(lon1, lon2) * inv))
        cy0 = int(math.floor(min(lat1, lat2) * inv))
        cy1 = int(math.floor(max(lat1, lat2) * inv))
        if (cx1 - cx0) > 10 or (cy1 - cy0) > 10:
            return False
        edges = self.edges
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                bucket = road_grid.get((cx, cy))
                if not bucket:
                    continue
                for rx1, ry1, rx2, ry2, rtx, rty, _s_base, _seg_len, r_eid in bucket:
                    if edges[r_eid].layer != expected_layer:
                        continue
                    if abs(ref_tx * rtx + ref_ty * rty) < min_parallel_dot:
                        continue
                    if _segs_intersect(lon1, lat1, lon2, lat2, rx1, ry1, rx2, ry2, allow_target_vertex=True):
                        return True
        return False

    def match_sample(
        self,
        lon: float,
        lat: float,
        tx: float,
        ty: float,
        way_class: str,
        max_dist_m: float,
        min_alignment: float,
        *,
        path_subtype: str = "",
        expected_layer: int = 0,
        prev_edge_id: int | None = None,
        prev_hop1: set[int] | None = None,
        prev_hop2: set[int] | None = None,
        claimed_edges: set[int] | None = None,
        featured_claimed_edges: set[int] | None = None,
        cycleway_only: bool = False,
        skip_parallel_road_guard: bool = False,
    ) -> tuple[int, float, float] | None:
        """Find best bearing-aligned OSM edge for a sample point -> (edge_id, s_along, dist_m)."""
        grid = self.grids[way_class]
        if not grid:
            return None
        inv = self.inv_cell
        cx = int(math.floor(lon * inv))
        cy = int(math.floor(lat * inv))

        edges = self.edges
        # (score, eid, s_val, perp, signed_lat, oneway, is_link)
        cands: list[tuple[float, int, float, float, float, bool, bool]] = []

        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                bucket = grid.get((cx + dcx, cy + dcy))
                if not bucket:
                    continue
                for x1, y1, x2, y2, otx, oty, s_base, seg_len, eid in bucket:
                    dot_dir = tx * otx + ty * oty
                    if abs(dot_dir) < min_alignment:
                        continue
                    sx = scale_x(0.5 * (lat + y1))
                    vx = (lon - x1) * sx
                    vy = (lat - y1) * 110540.0
                    # Signed lateral offset relative to the GIS tangent (tx, ty)
                    signed_lat = vx * (-ty) + vy * tx
                    perp = abs(vx * (-oty) + vy * otx)
                    if perp > max_dist_m:
                        continue
                    along = vx * otx + vy * oty
                    slack = min(4.0, 0.25 * perp)
                    if along < -slack or along > seg_len + slack:
                        continue
                    t_clamped = max(0.0, min(1.0, along / seg_len)) if seg_len > 1e-6 else 0.0
                    e = edges[eid]
                    if way_class == "offstreet":
                        if cycleway_only and e.highway != "cycleway":
                            continue
                        # Plain residential/courtyard footways & sidewalks are narrow curb-level ways:
                        # a 10-22 m lateral jump onto one almost always latches onto an unrelated walkway
                        # or opposite-side sidewalk rather than the GIS path's true OSM counterpart.
                        if e.highway == "footway" and e.footway != "crossing":
                            footway_max_perp = 10.0 if e.footway == "sidewalk" else 9.0
                            if perp > footway_max_perp:
                                continue
                        # Never match an off-street path across a parallel OSM road onto the opposite sidewalk
                        if not skip_parallel_road_guard and perp > 3.5:
                            clon = x1 + t_clamped * (x2 - x1)
                            clat = y1 + t_clamped * (y2 - y1)
                            if self.crosses_parallel_road(lon, lat, clon, clat, tx, ty, e.layer):
                                continue

                    score = perp

                    # Strong topological continuity keeps a corridor locked to ONE connected OSM
                    # spine across intersections and curves
                    if prev_edge_id is not None:
                        if eid == prev_edge_id:
                            score -= 14.0
                        elif prev_hop1 and eid in prev_hop1:
                            score -= 12.0
                        elif prev_hop2 and eid in prev_hop2:
                            score -= 9.0

                    # Prefer layer-compatible OSM ways when stacked ground/bridge/tunnel ways overlap
                    if e.layer != expected_layer:
                        score += 10.0

                    if way_class == "road" and e.is_link:
                        score += 8.0

                    if way_class == "offstreet":
                        if path_subtype == "paved" and e.highway in ("cycleway", "path"):
                            score -= 2.5
                        elif path_subtype == "sidepath" and e.footway == "sidewalk":
                            score -= 1.5

                    cands.append((score, eid, s_base + t_clamped * seg_len, perp, signed_lat, e.oneway, e.is_link))

        if not cands:
            return None

        # Authority claim-gravity: pull overlapping lower-authority agency layers (DRCOG/COTREX)
        # onto the exact OSM edge already claimed by local city/county when genuinely close (<= 12 m),
        # UNLESS an unclaimed distinct OSM way sits right underneath this GIS line (min_perp <= 4 m
        # and the claimed edge is > min_perp + 3.5 m away — e.g. Pond Trail 8 m beside US 36 Bikeway).
        if claimed_edges or featured_claimed_edges:
            min_perp = min(c[3] for c in cands)
            adjusted_cands = []
            for score, eid, s_pos, perp, signed_lat, oneway, is_link in cands:
                allow_gravity = perp <= 12.0 and (min_perp > 4.0 or perp <= min_perp + 3.5)
                if allow_gravity:
                    if claimed_edges and eid in claimed_edges:
                        score -= 6.0
                    if featured_claimed_edges and eid in featured_claimed_edges:
                        score -= 4.0
                adjusted_cands.append((score, eid, s_pos, perp, signed_lat, oneway, is_link))
            cands = adjusted_cands

        # Divided-boulevard median guard: if a single road centerline sits strictly between TWO
        # opposing oneway=yes carriageways (one on the left >= 4.5 m, one on the right >= 4.5 m,
        # and no two-way road centerline closer), do NOT drag it sideways onto one carriageway!
        if way_class == "road":
            has_close_twoway = any((not ow) and (not lnk) and perp <= 12.0 for _sc, _eid, _s, perp, _sl, ow, lnk in cands)
            if not has_close_twoway:
                ow_nonlink = [(perp, sl, eid) for _sc, eid, _s, perp, sl, ow, lnk in cands if ow and not lnk]
                if len(ow_nonlink) >= 2:
                    left_d = [p for p, sl, _e in ow_nonlink if sl > 3.0]
                    right_d = [p for p, sl, _e in ow_nonlink if sl < -3.0]
                    min_ow = min(p for p, _sl, _e in ow_nonlink)
                    if left_d and right_d and min_ow >= 4.5 and min(left_d) <= 18.0 and min(right_d) <= 18.0:
                        # Strictly straddling a divided boulevard median -> leave unmatched so the
                        # single median centerline stays centered (and snaps cleanly at intersections)
                        return None

        best_score = float("inf")
        best_res: tuple[int, float, float] | None = None
        for sc, eid, s_val, perp, _sl, _ow, _lnk in cands:
            if sc < best_score:
                best_score = sc
                best_res = (eid, s_val, perp)
        return best_res

    def match_divided_pair(
        self,
        lon: float,
        lat: float,
        tx: float,
        ty: float,
        max_dist_m: float,
        min_alignment: float,
        *,
        expected_layer: int = 0,
    ) -> tuple[tuple[int, float], tuple[int, float]] | None:
        """If sample straddles opposing oneway=yes carriageways, return ((left_eid, s), (right_eid, s))."""
        grid = self.grids["road"]
        if not grid:
            return None
        inv = self.inv_cell
        cx = int(math.floor(lon * inv))
        cy = int(math.floor(lat * inv))
        edges = self.edges

        left_best: tuple[float, int, float, float, float] | None = None
        right_best: tuple[float, int, float, float, float] | None = None
        has_close_twoway = False

        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                bucket = grid.get((cx + dcx, cy + dcy))
                if not bucket:
                    continue
                for x1, y1, x2, y2, otx, oty, s_base, seg_len, eid in bucket:
                    dot_dir = tx * otx + ty * oty
                    if abs(dot_dir) < min_alignment:
                        continue
                    sx = scale_x(0.5 * (lat + y1))
                    vx = (lon - x1) * sx
                    vy = (lat - y1) * 110540.0
                    signed_lat = vx * (-ty) + vy * tx
                    perp = abs(vx * (-oty) + vy * otx)
                    if perp > max_dist_m:
                        continue
                    along = vx * otx + vy * oty
                    slack = min(4.0, 0.25 * perp)
                    if along < -slack or along > seg_len + slack:
                        continue
                    e = edges[eid]
                    if e.is_link:
                        continue
                    if not e.oneway:
                        if perp <= 12.0:
                            has_close_twoway = True
                        continue
                    if perp < 4.0 or perp > max_dist_m:
                        continue
                    t_clamped = max(0.0, min(1.0, along / seg_len)) if seg_len > 1e-6 else 0.0
                    s_val = s_base + t_clamped * seg_len
                    score = perp + (10.0 if e.layer != expected_layer else 0.0)
                    if signed_lat > 3.0:
                        if left_best is None or score < left_best[0]:
                            left_best = (score, eid, s_val, otx, oty)
                    elif signed_lat < -3.0:
                        if right_best is None or score < right_best[0]:
                            right_best = (score, eid, s_val, otx, oty)

        if has_close_twoway or left_best is None or right_best is None:
            return None
        if left_best[1] == right_best[1]:
            return None
        # Confirm opposing traffic directions (divided boulevard, not two parallel same-way lanes)
        if left_best[3] * right_best[3] + left_best[4] * right_best[4] > -0.50:
            return None
        return ((left_best[1], left_best[2]), (right_best[1], right_best[2]))

    def match_opposing_carriageway(
        self,
        edge: _OsmEdge,
        lon: float,
        lat: float,
        tx: float,
        ty: float,
        *,
        min_perp_m: float = 4.0,
        max_perp_m: float = 24.0,
        min_alignment: float = 0.80,
    ) -> tuple[int, float] | None:
        """For a oneway=yes carriageway sample, find the opposing divided partner to its left."""
        if not edge.oneway or edge.way_class != "road" or edge.is_link:
            return None
        grid = self.grids["road"]
        if not grid:
            return None
        inv = self.inv_cell
        cx = int(math.floor(lon * inv))
        cy = int(math.floor(lat * inv))
        edges = self.edges

        best: tuple[float, int, float] | None = None
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                bucket = grid.get((cx + dcx, cy + dcy))
                if not bucket:
                    continue
                for x1, y1, x2, y2, otx, oty, s_base, seg_len, eid in bucket:
                    if eid == edge.edge_id:
                        continue
                    # Must travel in OPPOSING direction (dot <= -min_alignment)
                    if tx * otx + ty * oty > -min_alignment:
                        continue
                    e = edges[eid]
                    if not e.oneway or e.is_link or e.layer != edge.layer:
                        continue
                    if e.road_class != edge.road_class:
                        continue
                    # Respect explicit OSM cycleway=no on the opposing carriageway
                    if e.cycleway == "no" and e.cycleway_right in ("", "no") and e.cycleway_left in ("", "no"):
                        continue
                    sx = scale_x(0.5 * (lat + y1))
                    vx = (lon - x1) * sx
                    vy = (lat - y1) * 110540.0
                    # Signed lateral offset of partner relative to `edge`'s forward tangent:
                    # In right-hand traffic, the opposing carriageway sits to the LEFT of `edge`
                    # so `edge` sits to the LEFT of the partner too -> signed_lat < 0 from edge's
                    # point of view relative to partner's point:
                    # Vector from sample (lon,lat) to partner (x1,y1) is (-vx, -vy); left of (tx,ty) is (-ty, tx).
                    partner_left_offset = (-vx) * (-ty) + (-vy) * tx
                    if partner_left_offset < min_perp_m or partner_left_offset > max_perp_m:
                        continue
                    perp = abs(vx * (-oty) + vy * otx)
                    if perp < min_perp_m or perp > max_perp_m:
                        continue
                    along = vx * otx + vy * oty
                    slack = min(4.0, 0.25 * perp)
                    if along < -slack or along > seg_len + slack:
                        continue
                    t_clamped = max(0.0, min(1.0, along / seg_len)) if seg_len > 1e-6 else 0.0
                    s_val = s_base + t_clamped * seg_len
                    if best is None or perp < best[0]:
                        best = (perp, eid, s_val)
        return (best[1], best[2]) if best is not None else None


def _subdivide_gis_line(
    coords: list,
    sample_step_m: float,
) -> tuple[list[list[float]], list[tuple[float, float, float, float, float]]]:
    """Subdivide polyline into points ``sub_pts`` and segment samples ``(mid_lon, mid_lat, tx, ty, seg_len)``."""
    sub_pts: list[list[float]] = [[float(coords[0][0]), float(coords[0][1])]]
    samples: list[tuple[float, float, float, float, float]] = []
    for a, b in zip(coords, coords[1:]):
        ax, ay = float(a[0]), float(a[1])
        bx, by = float(b[0]), float(b[1])
        sx = scale_x(0.5 * (ay + by))
        dx = (bx - ax) * sx
        dy = (by - ay) * 110540.0
        dist = math.hypot(dx, dy)
        if dist <= 1e-4:
            continue
        tx, ty = dx / dist, dy / dist
        n = max(1, int(math.ceil(dist / sample_step_m)))
        sub_len = dist / n
        for k in range(1, n + 1):
            t0 = (k - 1) / n
            t1 = k / n
            tm = 0.5 * (t0 + t1)
            px = ax + (bx - ax) * t1
            py = ay + (by - ay) * t1
            sub_pts.append([px, py])
            samples.append((ax + (bx - ax) * tm, ay + (by - ay) * tm, tx, ty, sub_len))
    return sub_pts, samples


def _merge_claim_properties(
    claims: list[dict],
    *,
    min_zoom: int,
    layer_name: str,
) -> tuple[dict, int]:
    """Merge overlapping GIS agency claims on one OSM span using authority precedence."""
    ordered = sorted(claims, key=feature_authority_key)
    winner = dict(ordered[0])

    win_cat = str(winner.get("route_category") or "")
    win_lbl = str(winner.get("label_name") or "").strip()
    win_feat = str(winner.get("featured_route") or "").strip()

    try:
        best_tier = int(winner.get("bike_tier") or 4)
    except (TypeError, ValueError):
        best_tier = 4
    is_atc = bool(winner.get("is_atc"))
    try:
        max_bikes = int(winner.get("daily_bikes") or 0)
    except (TypeError, ValueError):
        max_bikes = 0
    try:
        max_width = float(winner.get("width_ft") or 0.0)
    except (TypeError, ValueError):
        max_width = 0.0
    osm_net = str(winner.get("osm_network") or "")
    is_spur = bool(winner.get("is_spur"))

    for other in ordered[1:]:
        o_lbl = str(other.get("label_name") or "").strip()
        if o_lbl:
            if not win_lbl:
                win_lbl = o_lbl
                if str(winner.get("name") or "").lower().startswith("unnamed"):
                    winner["name"] = o_lbl
            elif win_cat == "paths" and not win_feat:
                merged = merge_bike_route_labels(win_lbl, o_lbl)
                if merged:
                    win_lbl = merged

        if other.get("is_atc"):
            is_atc = True
        if not other.get("is_spur"):
            is_spur = False
        if not osm_net and other.get("osm_network"):
            osm_net = str(other["osm_network"])
        try:
            o_tier = int(other.get("bike_tier") or 4)
            if o_tier < best_tier:
                best_tier = o_tier
        except (TypeError, ValueError):
            pass
        try:
            o_bikes = int(other.get("daily_bikes") or 0)
            if o_bikes > max_bikes:
                max_bikes = o_bikes
        except (TypeError, ValueError):
            pass
        try:
            o_width = float(other.get("width_ft") or 0.0)
            if o_width > max_width:
                max_width = o_width
        except (TypeError, ValueError):
            pass

    winner["label_name"] = win_lbl
    winner["bike_tier"] = best_tier
    winner["is_atc"] = is_atc
    winner["is_spur"] = is_spur
    winner["daily_bikes"] = max_bikes
    winner["width_ft"] = round(max_width, 1)
    winner["osm_network"] = osm_net

    mz = max(int(min_zoom), int(DEFAULT_TIER_MIN_ZOOM.get(best_tier, 13)))
    return winner, mz


def _spans_compatible_for_bridge(props_a: dict, props_b: dict) -> bool:
    """Return True if two matched spans represent the same compatible facility class."""
    cat_a = str(props_a.get("route_category") or "")
    cat_b = str(props_b.get("route_category") or "")
    sub_a = str(props_a.get("path_subtype") or "")
    sub_b = str(props_b.get("path_subtype") or "")

    feat_a = str(props_a.get("featured_route") or "").strip()
    feat_b = str(props_b.get("featured_route") or "").strip()
    if feat_a and feat_a == feat_b:
        return True

    if cat_a in ("protected", "lanes") and cat_b in ("protected", "lanes"):
        return True
    if cat_a == "designated" and cat_b == "designated":
        return True
    if cat_a == "paths" and cat_b == "paths":
        if sub_a == sub_b:
            return True
        if {sub_a, sub_b} <= {"paved", "sidepath"}:
            return True
    return False


def _bridge_props(props_a: dict, props_b: dict, *, min_zoom: int) -> tuple[dict, int]:
    """Build merged corridor properties for a promoted intersection/crossing bridge edge."""
    ordered = sorted([props_a, props_b], key=feature_authority_key)
    out = dict(ordered[0])
    cat_a = str(props_a.get("route_category") or "")
    cat_b = str(props_b.get("route_category") or "")
    if {cat_a, cat_b} == {"protected", "lanes"}:
        out["route_category"] = "lanes"
        out["FACILITYTYPE"] = "On-Street Bike Lane"

    feat_a = str(props_a.get("featured_route") or "").strip()
    feat_b = str(props_b.get("featured_route") or "").strip()
    if feat_a != feat_b:
        out["featured_route"] = ""
        out["featured_tier"] = ""
        out["featured_color"] = ""

    try:
        ta = int(props_a.get("bike_tier") or 4)
    except (TypeError, ValueError):
        ta = 4
    try:
        tb = int(props_b.get("bike_tier") or 4)
    except (TypeError, ValueError):
        tb = 4
    tier = min(ta, tb) if (feat_a and feat_a == feat_b) else max(ta, tb)
    out["bike_tier"] = tier
    out["is_spur"] = False
    mz = max(int(min_zoom), int(DEFAULT_TIER_MIN_ZOOM.get(tier, 13)))
    return out, mz


def _fallback_layer(props: dict) -> int:
    text = f"{props.get('FACILITYTYPE') or ''} {props.get('name') or ''} {props.get('label_name') or ''}".lower()
    if "underpass" in text or "tunnel" in text:
        return -1
    if "overpass" in text or "pedestrian bridge" in text or "bike bridge" in text:
        return 1
    return 0


def _compute_claim_side_hint(
    edge: _OsmEdge,
    run_samples: list[tuple[float, float, float, float, float]],
    min_offset_m: float = 0.85,
) -> str:
    """Return 'right', 'left', or '' based on where a GIS run sits laterally relative to ``edge``."""
    if edge.way_class != "road" or not run_samples:
        return ""
    signed_offsets: list[float] = []
    for mlon, mlat, _tx, _ty, _slen in run_samples:
        _d, _s, cl_lon, cl_lat = project_point_onto_polyline(edge.coords, edge.cum_lens, mlon, mlat)
        # Tangent along edge (u -> v): pick nearest segment tangent
        sx = scale_x(mlat)
        best_dist2 = float("inf")
        etx, ety = 0.0, 0.0
        for p1, p2 in zip(edge.coords, edge.coords[1:]):
            mx_pt = 0.5 * (p1[0] + p2[0])
            my_pt = 0.5 * (p1[1] + p2[1])
            d2 = ((cl_lon - mx_pt) * sx) ** 2 + ((cl_lat - my_pt) * 110540.0) ** 2
            if d2 < best_dist2:
                dx = (p2[0] - p1[0]) * sx
                dy = (p2[1] - p1[1]) * 110540.0
                ln = math.hypot(dx, dy)
                if ln > 1e-6:
                    best_dist2 = d2
                    etx, ety = dx / ln, dy / ln
        if etx == 0.0 and ety == 0.0:
            continue
        # Right normal of (etx, ety) is (ety, -etx)
        ox = (mlon - cl_lon) * sx
        oy = (mlat - cl_lat) * 110540.0
        signed_offsets.append(ox * ety + oy * (-etx))
    if not signed_offsets:
        return ""
    n_off = len(signed_offsets)
    mean_off = sum(signed_offsets) / n_off
    pos_frac = sum(1 for v in signed_offsets if v > 0.15) / n_off
    neg_frac = sum(1 for v in signed_offsets if v < -0.15) / n_off
    if mean_off >= min_offset_m and pos_frac >= 0.75:
        return "right"
    if mean_off <= -min_offset_m and neg_frac >= 0.75:
        return "left"
    return ""


def _enrich_onroad_display_props(
    props: dict,
    edge: _OsmEdge,
    gis_side_hints: set[str] | None = None,
) -> dict:
    """Attach road-aligned display attributes (onroad_subtype, lane_side, road_class, is_oneway)."""
    cat = str(props.get("route_category") or "")
    if edge.way_class == "offstreet" and cat == "protected" and edge.highway == "cycleway":
        props["onroad_subtype"] = "protected"
        props["lane_side"] = "center"
        props["road_class"] = ""
        props["is_oneway"] = bool(edge.oneway)
        props["separate_cycleway"] = True
        return props
    if edge.way_class != "road" or cat not in ONSTREET_CATEGORIES:
        return props

    fac_type = str(props.get("FACILITYTYPE") or "").strip().lower()
    cw_vals = (edge.cycleway, edge.cycleway_left, edge.cycleway_right, edge.cycleway_both)
    has_sharrow_tag = any(v in _SHARROW_CYCLEWAY_VALUES for v in cw_vals)

    if cat == "protected":
        subtype = "protected"
    elif cat == "lanes":
        subtype = "lane"
    else:
        if has_sharrow_tag or edge.highway in _MAJOR_ROAD_HIGHWAYS:
            subtype = "sharrow"
        else:
            subtype = "quiet_route"

    if subtype in ("sharrow", "quiet_route"):
        lane_side = "center"
    else:
        has_l = edge.cycleway_left in _DEDICATED_CYCLEWAY_VALUES
        has_r = edge.cycleway_right in _DEDICATED_CYCLEWAY_VALUES
        has_b = edge.cycleway_both in _DEDICATED_CYCLEWAY_VALUES
        has_any = edge.cycleway in _DEDICATED_CYCLEWAY_VALUES
        is_contraflow = "contra" in fac_type or edge.cycleway_left in ("opposite_lane", "opposite_track")

        if edge.oneway:
            if is_contraflow and not (has_r and not has_l):
                lane_side = "left"
            elif (has_l and has_r) or has_b:
                lane_side = "both"
            elif has_l and not has_r:
                lane_side = "left"
            else:
                lane_side = "right"
        else:
            is_surveyed_city_gis = str(props.get("source_region") or "").strip().lower() == "boulder"
            if has_l and not has_r and not has_b and not has_any:
                if is_surveyed_city_gis and gis_side_hints == {"right"}:
                    lane_side = "right"
                else:
                    lane_side = "left"
            elif has_r and not has_l and not has_b and not has_any:
                if is_surveyed_city_gis and gis_side_hints == {"left"}:
                    lane_side = "left"
                else:
                    lane_side = "right"
            elif not (has_l or has_r or has_b or has_any) and gis_side_hints == {"left"}:
                lane_side = "left"
            elif not (has_l or has_r or has_b or has_any) and gis_side_hints == {"right"}:
                lane_side = "right"
            else:
                lane_side = "both"

    props["onroad_subtype"] = subtype
    props["lane_side"] = lane_side
    props["road_class"] = edge.road_class
    props["is_oneway"] = bool(edge.oneway)
    if edge.has_parking_fwd is not None:
        props["has_parking_right"] = bool(edge.has_parking_fwd)
    if edge.has_parking_bwd is not None:
        props["has_parking_left"] = bool(edge.has_parking_bwd)
    # Interior bike lane next to a right-turn car lane (e.g. 13th St SB approaching Spruce):
    # keep it interior to the right-turn pocket instead of snapping to the outer curb.
    if (
        subtype == "lane"
        and str(props.get("source_region") or "").strip().lower() == "boulder"
        and (
            (lane_side == "left" and edge.has_right_turn_bwd)
            or (lane_side == "right" and edge.has_right_turn_fwd)
        )
    ):
        props["interior_lane_offset_m"] = 2.0
    return props


def _enrich_onroad_fallback_props(props: dict) -> dict:
    """Attach safe centered defaults for unmatched on-street GIS fallback / median overview lines."""
    cat = str(props.get("route_category") or "")
    if cat not in ONSTREET_CATEGORIES:
        return props
    if cat == "protected":
        subtype = "protected"
    elif cat == "lanes":
        subtype = "lane"
    else:
        subtype = "quiet_route"
    props.setdefault("onroad_subtype", subtype)
    props["lane_side"] = "center"
    props.setdefault("road_class", "")
    props["is_oneway"] = False
    return props


def _display_coalesce_key(props: dict, minzoom: int) -> tuple:
    return (
        str(props.get("route_category") or ""),
        str(props.get("path_subtype") or ""),
        str(props.get("onroad_subtype") or ""),
        str(props.get("lane_side") or ""),
        str(props.get("road_class") or ""),
        bool(props.get("is_oneway")),
        bool(props.get("divided_carriageway")),
        str(props.get("featured_route") or ""),
        str(props.get("featured_tier") or ""),
        str(props.get("featured_color") or ""),
        int(props.get("bike_tier") or 4),
        str(props.get("label_name") or ""),
        str(props.get("FACILITYTYPE") or ""),
        str(props.get("source_region") or ""),
        bool(props.get("is_atc")),
        bool(props.get("is_spur")),
        str(props.get("osm_network") or ""),
        int(minzoom),
    )


def _anchor_point_on_edge(
    osm: _OsmWayGraph,
    edge: _OsmEdge,
    pt: list[float],
    extend_to_node_m: float,
    dead_end_snap_m: float,
) -> list[float]:
    """Project `pt` onto `edge`, snapping to `u`/`v` if within node-extension distance."""
    _d, s_proj, clon, clat = project_point_onto_polyline(edge.coords, edge.cum_lens, pt[0], pt[1])
    snap_u = extend_to_node_m if osm.node_degree(edge.u) >= 2 else dead_end_snap_m
    snap_v = extend_to_node_m if osm.node_degree(edge.v) >= 2 else dead_end_snap_m
    if s_proj <= snap_u:
        return [edge.coords[0][0], edge.coords[0][1]]
    if edge.length_m - s_proj <= snap_v:
        return [edge.coords[-1][0], edge.coords[-1][1]]
    return [clon, clat]


def run(geojson: dict, config: dict | None = None) -> tuple[dict, dict]:
    """Project official GIS bike inventory onto the cached OSM road/trail graph."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    layer_name = str(cfg.get("layer_name") or DEFAULT_LAYER_NAME)
    min_zoom = int(cfg.get("min_zoom", DEFAULT_MIN_ZOOM))
    road_radius_m = float(cfg["road_match_radius_m"])
    offstreet_radius_m = float(cfg["offstreet_match_radius_m"])
    min_alignment = float(cfg["min_alignment"])
    sample_step_m = float(cfg["sample_step_m"])
    extend_to_node_m = float(cfg["extend_to_node_m"])
    dead_end_snap_m = float(cfg["dead_end_snap_m"])
    max_bridge_gap_m = float(cfg["max_bridge_gap_m"])
    max_bridge_edges = int(cfg["max_bridge_edges"])
    max_tj_bridge_m = float(cfg["max_tj_bridge_m"])
    max_tj_direct_snap_m = float(cfg["max_tj_direct_snap_m"])
    min_fallback_len_m = float(cfg["min_fallback_len_m"])
    min_feat_fallback_len_m = float(cfg["min_featured_fallback_len_m"])
    fallback_snap_m = float(cfg["fallback_snap_m"])
    max_coalesce_len_m = float(cfg["max_coalesce_len_m"])

    features = geojson.get("features") or []
    stats: Counter = Counter()
    stats["input_features"] = len(features)

    # 1. Load OSM graph (read-only)
    payloads: list[dict] = []
    preloaded_nodes: dict[int, tuple[float, float]] | None = None
    preloaded_ways: list[dict] | None = None
    if cfg.get("osm_data") is not None:
        osm_data = cfg["osm_data"]
        payloads = osm_data if isinstance(osm_data, list) else [osm_data]
    else:
        osm_files = cfg.get("osm_files")
        if osm_files is None:
            osm_files = _resolve_default_osm_files(cfg.get("region_id"))
        existing_osm = [p for p in (osm_files or ()) if p and os.path.isfile(p)]
        if existing_osm:
            try:
                import bike_routing_core  # type: ignore

                if hasattr(bike_routing_core, "rust_load_filtered_osm_files"):
                    preloaded_nodes, _nt, preloaded_ways = bike_routing_core.rust_load_filtered_osm_files(
                        existing_osm, False
                    )
            except Exception:
                preloaded_nodes = None
                preloaded_ways = None
            if preloaded_nodes is None:
                for path in existing_osm:
                    with open(path, "r", encoding="utf-8") as handle:
                        payloads.append(json.load(handle))

    osm = _OsmWayGraph(cell_deg=0.0005)
    if preloaded_nodes is not None and preloaded_ways is not None:
        osm.load_elements([], preloaded_nodes=preloaded_nodes, preloaded_ways=preloaded_ways)
    elif payloads:
        osm.load_elements(payloads)

    stats["osm_ways_loaded"] = osm.raw_ways_loaded
    stats["osm_ways_kept"] = osm.raw_ways_kept
    stats["osm_graph_edges"] = len(osm.edges)

    if not osm.edges:
        out = copy_geojson(geojson)
        stats["output_features"] = len(out.get("features") or [])
        stats["skipped_no_osm_data"] = 1
        return out, dict(stats)

    hop_cache: dict[int, tuple[set[int], set[int]]] = {}

    def _get_hops(eid: int) -> tuple[set[int], set[int]]:
        cached = hop_cache.get(eid)
        if cached is None:
            cached = osm.edges_within_2_hops(eid)
            hop_cache[eid] = cached
        return cached

    # 2. Match GIS features in authority order (featured + local city > county > DRCOG > COTREX)
    #    so claim-gravity pulls overlapping regional lines onto the exact same OSM edge!
    ordered_features = sorted(
        enumerate(features),
        key=lambda item: (*feature_authority_key(item[1].get("properties") or {}), item[0]),
    )

    passthrough_features: list[dict] = []
    fallback_items: list[tuple[dict, str]] = []  # (feature_dict, way_class)
    # edge_id -> list of (s0, s1, props, claiming_gis_len_m)
    edge_claims: dict[int, list[tuple[float, float, dict, float]]] = defaultdict(list)
    # edge_id -> list of (s0, s1, route_category, side_hint) for single-side curb inference
    edge_claim_sides: dict[int, list[tuple[float, float, str, str]]] = defaultdict(list)
    claimed_edges_by_class: dict[str, set[int]] = {"road": set(), "offstreet": set()}
    claimed_by_featured: dict[str, set[int]] = defaultdict(set)
    edge_owner_featured: dict[int, str] = {}

    for _orig_idx, raw_feat in ordered_features:
        feat = copy_feature(raw_feat)
        props = feat["properties"]
        geom = feat.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") != "LineString":
            passthrough_features.append(feat)
            stats["passthrough_non_line"] += 1
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue

        cat = str(props.get("route_category") or "")
        sub = str(props.get("path_subtype") or "")
        sr = str(props.get("source_region") or "").strip().lower()

        if sr == "official_loop" or cat == "featured":
            passthrough_features.append(feat)
            stats["preserved_official_loops"] += 1
            continue
        if cat == "connectors":
            # Promote City on-street Connectors that lie on OSM road ways explicitly tagged
            # with cycleway*=shared_lane (e.g. University Ave approaches at 6th St) into z15+
            # sharrow routes so intersection transitions connect cleanly to adjacent bike lanes.
            promoted_sharrow = False
            fac_raw = str(props.get("FACILITYTYPE") or "").strip()
            if sub == "connector" and fac_raw in ("Connector", "Connector - On Street"):
                _sub_c, c_samples = _subdivide_gis_line(coords, sample_step_m=sample_step_m)
                c_total = sum(s[4] for s in c_samples)
                if c_total > 0.0:
                    sh_matched = 0.0
                    for mlon, mlat, tx, ty, slen in c_samples:
                        c_res = osm.match_sample(
                            mlon,
                            mlat,
                            tx,
                            ty,
                            "road",
                            12.0,
                            min_alignment,
                            expected_layer=_fallback_layer(props),
                        )
                        if c_res is not None:
                            ce = osm.edges[c_res[0]]
                            if any(
                                v in _SHARROW_CYCLEWAY_VALUES
                                for v in (ce.cycleway, ce.cycleway_left, ce.cycleway_right, ce.cycleway_both)
                            ):
                                sh_matched += slen
                    if sh_matched / c_total >= 0.55:
                        promoted_sharrow = True
                        feat = copy_feature(feat)
                        props = feat["properties"]
                        props["route_category"] = "designated"
                        props["FACILITYTYPE"] = "Designated Bike Route"
                        props["path_subtype"] = ""
                        props["onroad_subtype"] = "sharrow"
                        props["bike_tier"] = 3
                        if not props.get("label_name") and props.get("name"):
                            props["label_name"] = str(props["name"])
                        feat.setdefault("tippecanoe", {})["minzoom"] = max(
                            15, int((feat.get("tippecanoe") or {}).get("minzoom", 15))
                        )
                        cat = "designated"
                        sub = ""
                        stats["connectors_promoted_to_sharrow"] += 1
            if not promoted_sharrow:
                passthrough_features.append(feat)
                stats["preserved_connectors"] += 1
                continue

        if cat in ONSTREET_CATEGORIES:
            way_class = "road"
            max_dist_m = road_radius_m
        elif cat in OFFSTREET_CATEGORIES:
            way_class = "offstreet"
            max_dist_m = offstreet_radius_m
        else:
            passthrough_features.append(feat)
            stats["passthrough_other"] += 1
            continue

        sub_pts, samples = _subdivide_gis_line(coords, sample_step_m=sample_step_m)
        if not samples:
            continue

        n_samples = len(samples)
        gis_total_len = sum(s[4] for s in samples)
        feat_layer = _fallback_layer(props)

        # Physically separated protected/contraflow bike lanes (e.g. 13th St in Boulder,
        # Blake St in Denver) often have their own dedicated OSM highway=cycleway separated
        # by a raised/green median. Conflate strictly onto highway=cycleway (never straying
        # onto adjacent pedestrian sidewalks/crosswalks), allowing road-centerline GIS lines
        # to snap across the road centerline to the parallel cycleway.
        use_cycleway_only = False
        if cat == "protected" and way_class == "road" and gis_total_len > 0.0:
            cw_matched_len = 0.0
            for mlon, mlat, tx, ty, slen in samples:
                cw_res = osm.match_sample(
                    mlon,
                    mlat,
                    tx,
                    ty,
                    "offstreet",
                    8.0,
                    min_alignment,
                    path_subtype="paved",
                    expected_layer=feat_layer,
                    cycleway_only=True,
                    skip_parallel_road_guard=True,
                )
                if cw_res is not None and osm.edges[cw_res[0]].highway == "cycleway":
                    cw_matched_len += slen
            if cw_matched_len / gis_total_len >= 0.55:
                way_class = "offstreet"
                max_dist_m = 14.0
                use_cycleway_only = True
                stats["protected_matched_separate_cycleway"] += 1

        feat_slug = str(props.get("featured_route") or "").strip()
        claimed_set = claimed_edges_by_class[way_class]
        feat_claimed_set = claimed_by_featured.get(feat_slug) if feat_slug else None

        matches: list[tuple[int, float, float] | None] = [None] * n_samples
        prev_eid: int | None = None
        prev_h1: set[int] | None = None
        prev_h2: set[int] | None = None

        for idx, (mlon, mlat, tx, ty, _slen) in enumerate(samples):
            res = osm.match_sample(
                mlon,
                mlat,
                tx,
                ty,
                way_class,
                max_dist_m,
                min_alignment,
                path_subtype=sub,
                expected_layer=feat_layer,
                prev_edge_id=prev_eid,
                prev_hop1=prev_h1,
                prev_hop2=prev_h2,
                claimed_edges=claimed_set,
                featured_claimed_edges=feat_claimed_set,
                cycleway_only=use_cycleway_only,
                skip_parallel_road_guard=use_cycleway_only,
            )
            matches[idx] = res
            if res is not None and res[0] != prev_eid:
                prev_eid = res[0]
                prev_h1, prev_h2 = _get_hops(prev_eid)

        # Smooth brief unmatched dips (< 18 m) sandwiched between matched samples on same/adjacent edge
        i = 0
        while i < n_samples:
            if matches[i] is None:
                j = i
                gap_len = 0.0
                while j < n_samples and matches[j] is None:
                    gap_len += samples[j][4]
                    j += 1
                if i > 0 and j < n_samples and gap_len < 18.0:
                    left_eid = matches[i - 1][0]
                    right_eid = matches[j][0]
                    el, er = osm.edges[left_eid], osm.edges[right_eid]
                    same_or_adj = left_eid == right_eid or bool({el.u, el.v} & {er.u, er.v})
                    if same_or_adj:
                        for k in range(i, j):
                            mlon, mlat, _tx, _ty, _slen = samples[k]
                            d_p, s_p, _cl, _ct = project_point_onto_polyline(el.coords, el.cum_lens, mlon, mlat)
                            if d_p <= max_dist_m + 10.0:
                                matches[k] = (left_eid, s_p, d_p)
                i = j
            else:
                i += 1

        # Group contiguous sample runs by matched edge_id (or None)
        runs: list[tuple[int | None, int, int, float]] = []
        i = 0
        while i < n_samples:
            eid_cur = matches[i][0] if matches[i] is not None else None
            j = i + 1
            rlen = samples[i][4]
            while j < n_samples and ((matches[j][0] if matches[j] is not None else None) == eid_cur):
                rlen += samples[j][4]
                j += 1
            runs.append((eid_cur, i, j, rlen))
            i = j

        # Guard against stray disconnected short jumps (< 30 m) onto parallel/turn-lane edges
        valid_runs: list[tuple[int | None, int, int, float]] = []
        for r_idx, (eid_cur, i0, i1, rlen) in enumerate(runs):
            if eid_cur is not None and gis_total_len > 30.0 and rlen < 30.0:
                h1_cur, h2_cur = _get_hops(eid_cur)
                prev_m = runs[r_idx - 1][0] if r_idx > 0 else None
                next_m = runs[r_idx + 1][0] if r_idx + 1 < len(runs) else None
                conn_prev = prev_m is not None and (prev_m == eid_cur or prev_m in h1_cur or prev_m in h2_cur)
                conn_next = next_m is not None and (next_m == eid_cur or next_m in h1_cur or next_m in h2_cur)
                if not conn_prev and not conn_next and (prev_m is not None or next_m is not None or rlen < 12.0):
                    eid_cur = None
            if valid_runs and valid_runs[-1][0] == eid_cur:
                prev_e, prev_i0, _prev_i1, prev_len = valid_runs[-1]
                valid_runs[-1] = (prev_e, prev_i0, i1, prev_len + rlen)
            else:
                valid_runs.append((eid_cur, i0, i1, rlen))

        matched_run_count = sum(1 for eid_cur, *_ in valid_runs if eid_cur is not None)
        if matched_run_count == 0:
            # Drop short (< 120 m) completely-unmatched on-street `designated` GIS stubs
            # (e.g. Low_Stress_Network schematics dangling off-road after masking against lanes).
            if cat == "designated" and way_class == "road" and gis_total_len < 120.0:
                stats["gis_short_unmatched_overhang_trimmed"] += 1
            else:
                fallback_items.append((feat, way_class))
                stats["gis_unmatched_full_fallback"] += 1
            continue

        # Compute matched span bounds for every matched run
        run_osm_bounds: list[tuple[float, float] | None] = [None] * len(valid_runs)
        for r_idx, (eid_cur, i0, i1, rlen) in enumerate(valid_runs):
            if eid_cur is None:
                continue
            edge = osm.edges[eid_cur]
            s_vals = [matches[k][1] for k in range(i0, i1) if matches[k] is not None and matches[k][0] == eid_cur]
            for v_pt in (sub_pts[i0], sub_pts[i1]):
                d_v, s_v, _cl, _ct = project_point_onto_polyline(edge.coords, edge.cum_lens, v_pt[0], v_pt[1])
                if d_v <= max_dist_m + 8.0:
                    s_vals.append(s_v)
            if not s_vals:
                continue
            s_min = max(0.0, min(s_vals))
            s_max = min(edge.length_m, max(s_vals))
            if edge.length_m <= 20.0:
                # Short OSM edge (e.g. curved bridge/ramp/intersection micro-edge): any valid
                # bearing-aligned match claims the full short edge so we never punch holes
                # through finely-segmented OSM trails!
                s_min, s_max = 0.0, edge.length_m
            elif s_max - s_min < 2.0:
                if rlen >= 4.0:
                    s_min = max(0.0, s_min - 1.5)
                    s_max = min(edge.length_m, s_max + 1.5)
                else:
                    continue
            run_osm_bounds[r_idx] = (s_min, s_max)

        matched_any = False
        unmatched_subruns = 0
        eff_min_fb = min_feat_fallback_len_m if feat_slug else min_fallback_len_m

        for r_idx, (eid_cur, i0, i1, rlen) in enumerate(valid_runs):
            if eid_cur is None:
                is_interior = (
                    r_idx > 0
                    and r_idx + 1 < len(valid_runs)
                    and run_osm_bounds[r_idx - 1] is not None
                    and run_osm_bounds[r_idx + 1] is not None
                )
                if is_interior:
                    e_left = osm.edges[valid_runs[r_idx - 1][0]]
                    e_right = osm.edges[valid_runs[r_idx + 1][0]]
                    bridge_ids = osm.find_osm_path_within(
                        e_left, e_right, max_dist_m=max(max_bridge_gap_m, min(110.0, 1.5 * rlen + 15.0))
                    )
                    # Determine whether e_left / e_right have uncovered partial tails leading into
                    # the bridge endpoints (e.g. a divided-boulevard median run that only grazed the
                    # middle of a 250 m one-way carriageway edge before crossing a short intersection).
                    uncov_l: tuple[float, float] | None = None
                    uncov_r: tuple[float, float] | None = None
                    bridge_total_span = 0.0
                    if bridge_ids is not None and len(bridge_ids) > 0:
                        b_first = osm.edges[bridge_ids[0]]
                        b_last = osm.edges[bridge_ids[-1]]

                        def _join_s(edge: _OsmEdge, nbr: _OsmEdge, ref_pt: list[float]) -> float | None:
                            shared = {edge.u, edge.v} & {nbr.u, nbr.v}
                            if not shared:
                                return None
                            if len(shared) == 1:
                                nid = next(iter(shared))
                                return 0.0 if nid == edge.u else edge.length_m
                            d_u = point_distance_m(ref_pt[0], ref_pt[1], edge.coords[0][0], edge.coords[0][1])
                            d_v = point_distance_m(ref_pt[0], ref_pt[1], edge.coords[-1][0], edge.coords[-1][1])
                            return 0.0 if d_u <= d_v else edge.length_m

                        s_join_l = _join_s(e_left, b_first, sub_pts[i0])
                        s_join_r = _join_s(e_right, b_last, sub_pts[i1])
                        s0_l, s1_l = run_osm_bounds[r_idx - 1]
                        s0_r, s1_r = run_osm_bounds[r_idx + 1]
                        if s_join_l == 0.0 and s0_l > 0.5:
                            uncov_l = (0.0, s0_l)
                        elif s_join_l == e_left.length_m and (e_left.length_m - s1_l) > 0.5:
                            uncov_l = (s1_l, e_left.length_m)
                        if s_join_r == 0.0 and s0_r > 0.5:
                            uncov_r = (0.0, s0_r)
                        elif s_join_r == e_right.length_m and (e_right.length_m - s1_r) > 0.5:
                            uncov_r = (s1_r, e_right.length_m)
                        bridge_total_span = (
                            sum(osm.edges[beid].length_m for beid in bridge_ids)
                            + ((uncov_l[1] - uncov_l[0]) if uncov_l else 0.0)
                            + ((uncov_r[1] - uncov_r[0]) if uncov_r else 0.0)
                        )

                    # If e_left == e_right or they share a node (bridge_ids == []) yet the GIS line
                    # took a long unmatched interior excursion (>= eff_min_fb), keep that excursion
                    # intact as a fallback instead of silently dropping it!
                    # Likewise, if the uncovered OSM path along e_left -> bridge -> e_right is far
                    # longer than the GIS run (or the GIS run departed from the OSM corridor), keep
                    # the GIS run as a fallback rather than fabricating an unrelated road span.
                    preserve_excursion = bridge_ids is None or (len(bridge_ids) == 0 and rlen >= eff_min_fb)
                    if not preserve_excursion and (uncov_l or uncov_r):
                        span_limit = max(max_bridge_gap_m, 1.5 * rlen + 30.0)
                        if bridge_total_span > span_limit:
                            preserve_excursion = True
                        else:
                            # Confirm the unmatched run's midpoint actually tracks e_left / bridge /
                            # e_right (or straddles a divided-boulevard pair) rather than looping off-road.
                            mid_s = samples[(i0 + i1) // 2]
                            mid_ok = False
                            for cand_e in [e_left, e_right] + [osm.edges[beid] for beid in bridge_ids]:
                                d_m, _s_m, _cl, _ct = project_point_onto_polyline(
                                    cand_e.coords, cand_e.cum_lens, mid_s[0], mid_s[1]
                                )
                                if d_m <= max_dist_m + 10.0:
                                    mid_ok = True
                                    break
                            if not mid_ok and way_class == "road":
                                mid_ok = (
                                    osm.match_divided_pair(
                                        mid_s[0],
                                        mid_s[1],
                                        mid_s[2],
                                        mid_s[3],
                                        max_dist_m=road_radius_m,
                                        min_alignment=min_alignment,
                                        expected_layer=feat_layer,
                                    )
                                    is not None
                                )
                            if not mid_ok:
                                preserve_excursion = True

                    if not preserve_excursion:
                        if uncov_l is not None:
                            edge_claims[e_left.edge_id].append((uncov_l[0], uncov_l[1], props, gis_total_len))
                            stats["gis_interior_span_extended"] += 1
                        if uncov_r is not None:
                            edge_claims[e_right.edge_id].append((uncov_r[0], uncov_r[1], props, gis_total_len))
                            stats["gis_interior_span_extended"] += 1
                        for beid in bridge_ids:
                            bedge = osm.edges[beid]
                            edge_claims[beid].append((0.0, bedge.length_m, props, gis_total_len))
                            claimed_set.add(beid)
                            if feat_slug:
                                claimed_by_featured[feat_slug].add(beid)
                            stats["gis_interior_osm_path_claimed"] += 1
                    else:
                        fb_coords = [list(p) for p in sub_pts[i0 : i1 + 1]]
                        anchor_l = _anchor_point_on_edge(osm, e_left, fb_coords[0], extend_to_node_m, dead_end_snap_m)
                        anchor_r = _anchor_point_on_edge(osm, e_right, fb_coords[-1], extend_to_node_m, dead_end_snap_m)
                        if point_distance_m(anchor_l[0], anchor_l[1], fb_coords[0][0], fb_coords[0][1]) <= max_dist_m + 12.0:
                            fb_coords[0] = anchor_l
                        if point_distance_m(anchor_r[0], anchor_r[1], fb_coords[-1][0], fb_coords[-1][1]) <= max_dist_m + 12.0:
                            fb_coords[-1] = anchor_r
                        if len(fb_coords) >= 2 and polyline_length_m(fb_coords) >= 2.0:
                            fb_feat = copy_feature(feat)
                            fb_feat["geometry"] = {"type": "LineString", "coordinates": fb_coords}
                            fallback_items.append((fb_feat, way_class))
                            unmatched_subruns += 1
                            stats["gis_interior_crossing_preserved"] += 1
                    continue

                # Exterior tail unmatched sub-run
                # Never emit off-road unmatched exterior tails for on-street `designated` routes
                # (e.g. Low_Stress_Network GIS schematics overshooting a T-intersection into a park).
                if cat == "designated" and way_class == "road":
                    stats["gis_short_unmatched_overhang_trimmed"] += 1
                    continue
                if rlen >= eff_min_fb:
                    fb_coords = [list(p) for p in sub_pts[i0 : i1 + 1]]
                    # Anchor inner end onto adjacent matched OSM edge
                    adj_r = r_idx + 1 if r_idx == 0 else r_idx - 1
                    if 0 <= adj_r < len(valid_runs) and run_osm_bounds[adj_r] is not None:
                        e_adj = osm.edges[valid_runs[adj_r][0]]
                        inner_pt = fb_coords[-1] if r_idx == 0 else fb_coords[0]
                        anchor = _anchor_point_on_edge(osm, e_adj, inner_pt, extend_to_node_m, dead_end_snap_m)
                        if point_distance_m(anchor[0], anchor[1], inner_pt[0], inner_pt[1]) <= max_dist_m + 10.0:
                            if r_idx == 0:
                                fb_coords[-1] = anchor
                            else:
                                fb_coords[0] = anchor
                    if len(fb_coords) >= 2 and polyline_length_m(fb_coords) >= 2.0:
                        fb_feat = copy_feature(feat)
                        fb_feat["geometry"] = {"type": "LineString", "coordinates": fb_coords}
                        fallback_items.append((fb_feat, way_class))
                        unmatched_subruns += 1
                        stats["gis_unmatched_subrun_fallback"] += 1
                else:
                    stats["gis_short_unmatched_overhang_trimmed"] += 1
                continue

            bounds = run_osm_bounds[r_idx]
            if bounds is None:
                continue
            s_min, s_max = bounds
            # If a DIFFERENT featured_route slug already owns this OSM edge, preserve this
            # co-running featured route on its own GIS geometry (anchored to the OSM edge ends)
            # so neither signature trail loses continuity or creates an exact 6-decimal duplicate!
            existing_feat_owner = edge_owner_featured.get(eid_cur)
            if feat_slug and existing_feat_owner and existing_feat_owner != feat_slug:
                fb_coords = [list(p) for p in sub_pts[i0 : i1 + 1]]
                if len(fb_coords) >= 2 and polyline_length_m(fb_coords) >= 2.0:
                    fb_feat = copy_feature(feat)
                    fb_feat["geometry"] = {"type": "LineString", "coordinates": fb_coords}
                    fallback_items.append((fb_feat, way_class))
                    unmatched_subruns += 1
                    stats["corunning_featured_preserved"] += 1
                continue

            edge_claims[eid_cur].append((s_min, s_max, props, gis_total_len))
            if way_class == "road" and cat in ("lanes", "protected"):
                sh = _compute_claim_side_hint(osm.edges[eid_cur], samples[i0:i1])
                if sh:
                    edge_claim_sides[eid_cur].append((s_min, s_max, cat, sh))
            claimed_set.add(eid_cur)
            if feat_slug:
                claimed_by_featured[feat_slug].add(eid_cur)
                edge_owner_featured.setdefault(eid_cur, feat_slug)
            matched_any = True

            # CRITICAL: Check direct transition [matched_edge_left -> matched_edge_right] where
            # the continuous GIS line jumped across an unmapped OSM road crossing (zero None samples)!
            if r_idx + 1 < len(valid_runs) and run_osm_bounds[r_idx + 1] is not None:
                eid_next = valid_runs[r_idx + 1][0]
                if eid_next is not None and eid_next != eid_cur:
                    e_cur = osm.edges[eid_cur]
                    e_nxt = osm.edges[eid_next]
                    bridge_ids = osm.find_osm_path_within(e_cur, e_nxt, max_dist_m=max_bridge_gap_m)
                    if bridge_ids is not None:
                        for beid in bridge_ids:
                            bedge = osm.edges[beid]
                            edge_claims[beid].append((0.0, bedge.length_m, props, gis_total_len))
                            claimed_set.add(beid)
                            if feat_slug:
                                claimed_by_featured[feat_slug].add(beid)
                            stats["gis_adjacent_osm_path_claimed"] += 1
                    else:
                        join_pt = sub_pts[i1]
                        a_cur = _anchor_point_on_edge(osm, e_cur, join_pt, extend_to_node_m, dead_end_snap_m)
                        a_nxt = _anchor_point_on_edge(osm, e_nxt, join_pt, extend_to_node_m, dead_end_snap_m)
                        gap_m = point_distance_m(a_cur[0], a_cur[1], a_nxt[0], a_nxt[1])
                        allow_bridge = 3.0 <= gap_m <= 120.0
                        if allow_bridge and way_class == "offstreet":
                            j_idx = min(max(i1 - 1, 0), len(samples) - 1)
                            jtx, jty = samples[j_idx][2], samples[j_idx][3]
                            if osm.crosses_parallel_road(
                                a_cur[0], a_cur[1], a_nxt[0], a_nxt[1], jtx, jty, feat_layer
                            ):
                                allow_bridge = False
                            elif gap_m > 8.0 and (jtx != 0.0 or jty != 0.0):
                                sx_j = scale_x(0.5 * (a_cur[1] + a_nxt[1]))
                                bdx = (a_nxt[0] - a_cur[0]) * sx_j
                                bdy = (a_nxt[1] - a_cur[1]) * 110540.0
                                if abs((bdx * jtx + bdy * jty) / max(gap_m, 1e-6)) < 0.35:
                                    allow_bridge = False
                        if allow_bridge:
                            fb_feat = copy_feature(feat)
                            fb_feat["geometry"] = {"type": "LineString", "coordinates": [a_cur, a_nxt]}
                            fallback_items.append((fb_feat, way_class))
                            unmatched_subruns += 1
                            stats["gis_adjacent_crossing_bridged"] += 1

        if matched_any:
            if unmatched_subruns:
                stats["gis_partial_matched"] += 1
            else:
                stats["gis_full_matched"] += 1
        else:
            # Drop short (< 120 m) completely-unmatched on-street `designated` GIS stubs
            # (e.g. Low_Stress_Network schematics dangling off-road after masking against lanes).
            if cat == "designated" and way_class == "road" and gis_total_len < 120.0:
                stats["gis_short_unmatched_overhang_trimmed"] += 1
            else:
                fallback_items.append((feat, way_class))
                stats["gis_unmatched_full_fallback"] += 1

    # 3. Resolve & merge overlapping agency claims on each OSM edge (with <=30m intersection extension
    #    and exact >30m mid-block splits). Distinct featured_route slugs sharing an OSM edge are
    #    resolved independently so co-running signature trails (e.g. US 36 Bikeway + Big Dry Creek)
    #    never overwrite each other's continuity or featured_km!
    spans_by_edge: dict[int, list[dict]] = defaultdict(list)

    def _resolve_claim_group(
        eid: int,
        edge: _OsmEdge,
        group_claims: list[tuple[float, float, dict, float]],
    ) -> list[dict]:
        L = edge.length_m
        deg_u = osm.node_degree(edge.u)
        deg_v = osm.node_degree(edge.v)
        if edge.way_class == "offstreet":
            # Do not extend an off-street trail past its GIS trailhead out into the middle
            # of an unmarked non-bike road (where OSM only drew a connector stub to the
            # street centerline for routing and no path continues across).
            def _path_node_snap_m(nid: int, deg: int) -> float:
                adj_eids = osm.node_edges.get(nid, ())
                path_deg = sum(1 for oeid in adj_eids if osm.edges[oeid].way_class == "offstreet")
                has_other_bike_claim = any(oeid != eid and oeid in edge_claims for oeid in adj_eids)
                if path_deg >= 2 or has_other_bike_claim:
                    return extend_to_node_m
                has_road = any(osm.edges[oeid].way_class == "road" for oeid in adj_eids)
                if has_road:
                    return 1.5
                return dead_end_snap_m

            snap_u = _path_node_snap_m(edge.u, deg_u)
            snap_v = _path_node_snap_m(edge.v, deg_v)
        else:
            snap_u = extend_to_node_m if deg_u >= 2 else dead_end_snap_m
            snap_v = extend_to_node_m if deg_v >= 2 else dead_end_snap_m

        adjusted: list[tuple[float, float, dict, float]] = []
        for s0, s1, props, gis_len in group_claims:
            claim_len = s1 - s0
            allow_ext = claim_len >= 6.0 or (L > 0.0 and claim_len >= 0.40 * L)
            ns0 = 0.0 if (allow_ext and s0 <= snap_u) else s0
            ns1 = L if (allow_ext and (L - s1) <= snap_v) else s1
            if ns0 == 0.0 and s0 > 0.5:
                stats["extended_to_osm_node"] += 1
            if ns1 == L and (L - s1) > 0.5:
                stats["extended_to_osm_node"] += 1
            adjusted.append((ns0, ns1, props, gis_len))

        raw_pts = sorted({0.0, L} | {p for s0, s1, _, _ in adjusted for p in (s0, s1)})
        snapped_pts: list[float] = [raw_pts[0]]
        u_collapse_m = min(10.0, snap_u)
        v_collapse_m = min(10.0, snap_v)
        for p in raw_pts[1:]:
            if p == L:
                if len(snapped_pts) > 1 and (L - snapped_pts[-1]) <= v_collapse_m:
                    snapped_pts[-1] = L
                elif L - snapped_pts[-1] > 1e-6:
                    snapped_pts.append(L)
            elif len(snapped_pts) == 1 and snapped_pts[0] == 0.0:
                if p <= u_collapse_m:
                    continue
                snapped_pts.append(p)
            elif p - snapped_pts[-1] >= 10.0:
                snapped_pts.append(p)
        if snapped_pts[-1] < L - 1e-6:
            snapped_pts.append(L)

        def _snap_val(val: float) -> float:
            best = snapped_pts[0]
            best_d = abs(val - best)
            for sp in snapped_pts[1:]:
                d = abs(val - sp)
                if d < best_d:
                    best_d = d
                    best = sp
            return best

        snapped_claims = []
        for s0, s1, props, gis_len in adjusted:
            a = _snap_val(s0)
            b = _snap_val(s1)
            if b - a >= 0.4:
                snapped_claims.append((a, b, props, gis_len))

        elem_spans: list[dict] = []
        for a, b in zip(snapped_pts, snapped_pts[1:]):
            if b - a < 0.4:
                continue
            mid = 0.5 * (a + b)
            active = [(props, gis_len) for s0, s1, props, gis_len in snapped_claims if s0 <= mid <= s1]
            if not active:
                continue
            if len(active) > 1:
                stats["agency_overlap_merges"] += len(active) - 1
            merged_props, mz = _merge_claim_properties([p for p, _ in active], min_zoom=min_zoom, layer_name=layer_name)
            # Suppress unverified regional GIS "On-Street Bike Lane" claims on major state
            # highways (primary/trunk, e.g. SH 128 / West 120th Ave & Sheridan at 120th) where
            # OSM has no cycleway lane/track/shoulder tag. Genuine primary bike lanes (e.g.
            # Sheridan further north, Interlocken Loop, 144th) carry explicit OSM cycleway tags.
            if (
                edge.way_class == "road"
                and edge.highway in ("primary", "trunk")
                and str(merged_props.get("route_category") or "") == "lanes"
                and str(merged_props.get("source_region") or "").strip().lower() != "boulder"
                and not any(
                    v in ("lane", "track", "buffered_lane", "opposite_lane", "opposite_track", "shoulder")
                    for v in (edge.cycleway, edge.cycleway_left, edge.cycleway_right, edge.cycleway_both)
                )
            ):
                stats["suppressed_phantom_primary_lanes"] += 1
                continue
            side_hints: set[str] | None = None
            if edge.way_class == "road" and str(merged_props.get("route_category") or "") in ("lanes", "protected"):
                raw_sides = edge_claim_sides.get(eid)
                if raw_sides:
                    hints = {
                        sh
                        for cs0, cs1, _ccat, sh in raw_sides
                        if (cs0 - snap_u) <= mid <= (cs1 + snap_v)
                    }
                    if hints:
                        side_hints = hints
            _enrich_onroad_display_props(merged_props, edge, gis_side_hints=side_hints)
            if not float(merged_props.get("width_ft") or 0.0):
                merged_props.pop("width_m", None)
            merged_props["width_m"] = resolve_bike_route_width_m(merged_props, osm_width_m=edge.osm_width_m)
            elem_spans.append({
                "edge_id": eid,
                "s0": a,
                "s1": b,
                "props": merged_props,
                "minzoom": mz,
                "bridged": False,
                "max_gis_len": max(gl for _, gl in active),
            })

        if not elem_spans:
            return []

        merged_spans: list[dict] = [elem_spans[0]]
        for cur in elem_spans[1:]:
            prev = merged_spans[-1]
            gap = cur["s0"] - prev["s1"]
            if gap <= 1e-3 and _display_coalesce_key(prev["props"], prev["minzoom"]) == _display_coalesce_key(cur["props"], cur["minzoom"]):
                prev["s1"] = cur["s1"]
                prev["max_gis_len"] = max(prev["max_gis_len"], cur["max_gis_len"])
            elif 0.0 < gap <= extend_to_node_m and _spans_compatible_for_bridge(prev["props"], cur["props"]):
                if _display_coalesce_key(prev["props"], prev["minzoom"]) == _display_coalesce_key(cur["props"], cur["minzoom"]):
                    prev["s1"] = cur["s1"]
                    prev["max_gis_len"] = max(prev["max_gis_len"], cur["max_gis_len"])
                else:
                    mid_pt = 0.5 * (prev["s1"] + cur["s0"])
                    prev["s1"] = mid_pt
                    cur["s0"] = mid_pt
                    merged_spans.append(cur)
                stats["same_edge_gaps_closed"] += 1
            else:
                merged_spans.append(cur)

        for sp in merged_spans:
            if sp["s0"] <= snap_u:
                sp["s0"] = 0.0
            if L - sp["s1"] <= snap_v:
                sp["s1"] = L
            sp["full_edge"] = sp["s0"] <= 1e-3 and (L - sp["s1"]) <= 1e-3
            if not sp["full_edge"]:
                stats["midblock_splits"] += 1

        # Preserve companion shared-lane (sharrow) facility on asymmetric dual-facility roads
        # (e.g. 13th St in Boulder: one side has a bike lane or contraflow cycleway while OSM
        # explicitly tags the opposite side or roadway with shared_lane). Emit at z15+ only so
        # overview zooms remain clean.
        if edge.way_class == "road":
            companion_spans: list[dict] = []
            for sp in merged_spans:
                p = sp["props"]
                sub_t = str(p.get("onroad_subtype") or "")
                ls = str(p.get("lane_side") or "")
                if sub_t not in ("lane", "protected") or ls not in ("left", "right"):
                    continue
                opp_has_sharrow = (
                    (ls == "right" and edge.cycleway_left in _SHARROW_CYCLEWAY_VALUES)
                    or (ls == "left" and edge.cycleway_right in _SHARROW_CYCLEWAY_VALUES)
                    or (edge.cycleway in _SHARROW_CYCLEWAY_VALUES)
                    or (
                        str(p.get("source_region") or "").strip().lower() == "boulder"
                        and (
                            edge.cycleway_left in _SHARROW_CYCLEWAY_VALUES
                            or edge.cycleway_right in _SHARROW_CYCLEWAY_VALUES
                        )
                    )
                )
                if not opp_has_sharrow:
                    continue
                sh_props = dict(p)
                sh_props["route_category"] = "designated"
                sh_props["FACILITYTYPE"] = "Designated Bike Route"
                sh_props["onroad_subtype"] = "sharrow"
                # Place companion sharrow on the opposite travel lane (so it never overlaps
                # the dedicated bike lane on the other side of the road!)
                sh_props["lane_side"] = "left" if ls == "right" else "right"
                sh_props["bike_tier"] = max(3, int(p.get("bike_tier") or 3))
                sh_props["featured_route"] = ""
                sh_props["featured_tier"] = ""
                sh_props["featured_color"] = ""
                sh_props["dual_facility_companion"] = True
                companion_spans.append({
                    "edge_id": eid,
                    "s0": sp["s0"],
                    "s1": sp["s1"],
                    "full_edge": sp["full_edge"],
                    "props": sh_props,
                    "minzoom": 15,
                    "bridged": False,
                    "max_gis_len": sp["max_gis_len"],
                })
                stats["dual_facility_companion_sharrows"] += 1
            if companion_spans:
                merged_spans.extend(companion_spans)

        return merged_spans

    for eid, claims in edge_claims.items():
        edge = osm.edges[eid]
        distinct_feat_slugs = sorted({
            str(p.get("featured_route") or "").strip()
            for _s0, _s1, p, _gl in claims
            if str(p.get("featured_route") or "").strip()
        })
        if len(distinct_feat_slugs) <= 1:
            resolved = _resolve_claim_group(eid, edge, claims)
            if resolved:
                spans_by_edge[eid].extend(resolved)
        else:
            # Co-running distinct featured routes: keep each featured slug intact while still
            # merging non-featured agency claims onto the primary featured slug
            non_feat = [c for c in claims if not str(c[2].get("featured_route") or "").strip()]
            for slug_idx, slug in enumerate(distinct_feat_slugs):
                slug_claims = [c for c in claims if str(c[2].get("featured_route") or "").strip() == slug]
                if slug_idx == 0 and non_feat:
                    slug_claims = slug_claims + non_feat
                resolved = _resolve_claim_group(eid, edge, slug_claims)
                if resolved:
                    spans_by_edge[eid].extend(resolved)
            stats["corunning_featured_preserved"] += len(distinct_feat_slugs) - 1

    # 4a. Bridge short collinear intersection / crossing gaps (1-2 unmatched OSM edges totaling <= 55 m)
    node_matched_ends: dict[int, list[tuple[int, dict, tuple[float, float]]]] = defaultdict(list)
    matched_adj: dict[int, list[tuple[int, float]]] = defaultdict(list)

    def _register_span_endpoints(eid: int, sp: dict) -> None:
        edge = osm.edges[eid]
        if sp["s0"] <= 1e-3:
            node_matched_ends[edge.u].append((eid, sp, edge.start_tangent))
        if edge.length_m - sp["s1"] <= 1e-3:
            node_matched_ends[edge.v].append((eid, sp, edge.end_tangent))
        if sp["full_edge"]:
            matched_adj[edge.u].append((edge.v, edge.length_m))
            matched_adj[edge.v].append((edge.u, edge.length_m))

    for eid, sps in spans_by_edge.items():
        for sp in sps:
            _register_span_endpoints(eid, sp)

    def _already_connected_short(n_start: int, n_target: int, max_dist: float = 80.0) -> bool:
        if n_start == n_target:
            return True
        dist_map = {n_start: 0.0}
        frontier = [(0.0, n_start)]
        while frontier:
            frontier.sort(key=lambda x: x[0])
            d_cur, u = frontier.pop(0)
            if u == n_target:
                return True
            if d_cur > dist_map.get(u, float("inf")):
                continue
            for nxt, w in matched_adj.get(u, ()):
                nd = d_cur + w
                if nd <= max_dist and nd < dist_map.get(nxt, float("inf")):
                    dist_map[nxt] = nd
                    frontier.append((nd, nxt))
        return False

    def _edge_dir_from(edge: _OsmEdge, from_node: int) -> tuple[float, float]:
        if from_node == edge.u:
            return (-edge.start_tangent[0], -edge.start_tangent[1])
        return (-edge.end_tangent[0], -edge.end_tangent[1])

    bridges_to_add: list[tuple[list[int], dict, int]] = []
    bridged_edge_ids: set[int] = set()

    for n1, end_list in list(node_matched_ends.items()):
        lon1, lat1 = osm.nodes[n1]
        sx1 = scale_x(lat1)

        for eid_a, sp_a, out_a in end_list:
            if out_a == (0.0, 0.0):
                continue
            edge_a = osm.edges[eid_a]
            wclass = edge_a.way_class

            has_cont = False
            for o_eid, o_sp, o_out in end_list:
                if o_eid == eid_a:
                    continue
                if osm.edges[o_eid].way_class != wclass:
                    continue
                if not _spans_compatible_for_bridge(sp_a["props"], o_sp["props"]):
                    continue
                if out_a[0] * (-o_out[0]) + out_a[1] * (-o_out[1]) >= 0.65:
                    has_cont = True
                    break
            if has_cont:
                continue

            best_bridge: tuple[float, list[int], dict, int] | None = None

            for b1_id in osm.node_class_edges.get((wclass, n1), ()):
                if b1_id in spans_by_edge or b1_id in bridged_edge_ids:
                    continue
                b1 = osm.edges[b1_id]
                if b1.length_m > max_bridge_gap_m or abs(b1.layer - edge_a.layer) > 1:
                    continue
                if wclass == "road" and b1.is_link:
                    continue
                dir_b1 = _edge_dir_from(b1, n1)
                if out_a[0] * dir_b1[0] + out_a[1] * dir_b1[1] < 0.45:
                    continue
                mid_node = b1.v if b1.u == n1 else b1.u
                if mid_node == n1:
                    continue

                candidates_to_check: list[tuple[int, list[int], float]] = [(mid_node, [b1_id], b1.length_m)]

                if max_bridge_edges >= 2 and mid_node not in node_matched_ends:
                    for b2_id in osm.node_class_edges.get((wclass, mid_node), ()):
                        if b2_id == b1_id or b2_id in spans_by_edge or b2_id in bridged_edge_ids:
                            continue
                        b2 = osm.edges[b2_id]
                        if wclass == "road" and b2.is_link:
                            continue
                        tot_len = b1.length_m + b2.length_m
                        if tot_len > max_bridge_gap_m or abs(b2.layer - b1.layer) > 1:
                            continue
                        dir_b2 = _edge_dir_from(b2, mid_node)
                        if out_a[0] * dir_b2[0] + out_a[1] * dir_b2[1] < 0.40:
                            continue
                        n2 = b2.v if b2.u == mid_node else b2.u
                        if n2 != n1 and n2 != mid_node:
                            candidates_to_check.append((n2, [b1_id, b2_id], tot_len))

                for target_node, path_eids, tot_len in candidates_to_check:
                    target_ends = node_matched_ends.get(target_node)
                    if not target_ends:
                        continue
                    lon2, lat2 = osm.nodes[target_node]
                    dx = (lon2 - lon1) * sx1
                    dy = (lat2 - lat1) * 110540.0
                    chord = math.hypot(dx, dy)
                    if chord < 0.5:
                        continue
                    ux, uy = dx / chord, dy / chord
                    if out_a[0] * ux + out_a[1] * uy < 0.55:
                        continue

                    for eid_b, sp_b, out_b in target_ends:
                        if eid_b == eid_a or osm.edges[eid_b].way_class != wclass:
                            continue
                        if not _spans_compatible_for_bridge(sp_a["props"], sp_b["props"]):
                            continue
                        if out_b[0] * (-ux) + out_b[1] * (-uy) < 0.55:
                            continue
                        if out_a[0] * out_b[0] + out_a[1] * out_b[1] > -0.35:
                            continue
                        if _already_connected_short(n1, target_node, max_dist=80.0):
                            continue
                        b_props, b_mz = _bridge_props(sp_a["props"], sp_b["props"], min_zoom=min_zoom)
                        if best_bridge is None or tot_len < best_bridge[0]:
                            best_bridge = (tot_len, path_eids, b_props, b_mz)

            if best_bridge is not None:
                _tot_len, path_eids, b_props, b_mz = best_bridge
                if not any(pe in bridged_edge_ids or pe in spans_by_edge for pe in path_eids):
                    bridges_to_add.append((path_eids, b_props, b_mz))
                    bridged_edge_ids.update(path_eids)

    for path_eids, b_props, b_mz in bridges_to_add:
        stats["intersection_gaps_bridged"] += 1
        for beid in path_eids:
            bedge = osm.edges[beid]
            b_edge_props = _enrich_onroad_display_props(dict(b_props), bedge)
            sp_b = {
                "edge_id": beid,
                "s0": 0.0,
                "s1": bedge.length_m,
                "full_edge": True,
                "props": b_edge_props,
                "minzoom": b_mz,
                "bridged": True,
                "max_gis_len": 0.0,
            }
            spans_by_edge[beid].append(sp_b)
            _register_span_endpoints(beid, sp_b)
            stats["bridged_osm_edges"] += 1

    # 4b. Promote 1-edge T-junction OSM connectors (<= 25 m straight ahead from a truly
    #     dangling matched endpoint onto an existing matched bike node — e.g. crosswalks
    #     or median crossovers that complete a T-junction cleanly along OSM geometry!)
    if max_tj_bridge_m > 0.0:
        tj_bridges: list[tuple[int, dict, int]] = []
        tj_added: set[int] = set()
        for n1, end_list in list(node_matched_ends.items()):
            if len(end_list) != 1:
                continue  # already connected to >=2 matched spans
            eid_a, sp_a, out_a = end_list[0]
            if out_a == (0.0, 0.0):
                continue
            edge_a = osm.edges[eid_a]

            best_tj: tuple[float, int, dict, int] | None = None
            for b1_id in osm.node_edges.get(n1, ()):
                if b1_id in spans_by_edge or b1_id in tj_added:
                    continue
                b1 = osm.edges[b1_id]
                if b1.length_m > max_tj_bridge_m or abs(b1.layer - edge_a.layer) > 0:
                    continue
                if b1.way_class == "road" and b1.is_link:
                    continue
                # Off-street paths may use offstreet crossings; roads may use road or offstreet crossings
                if edge_a.way_class == "offstreet" and b1.way_class != "offstreet":
                    continue
                dir_b1 = _edge_dir_from(b1, n1)
                if out_a[0] * dir_b1[0] + out_a[1] * dir_b1[1] < 0.70:
                    continue
                n2 = b1.v if b1.u == n1 else b1.u
                if n2 == n1 or n2 not in node_matched_ends:
                    continue
                if _already_connected_short(n1, n2, max_dist=60.0):
                    continue
                # Inherit approaching corridor's attributes (clearing featured_route unless n2 shares it)
                tj_props = dict(sp_a["props"])
                feat_a = str(tj_props.get("featured_route") or "").strip()
                if feat_a and not any(
                    str(sp_t["props"].get("featured_route") or "").strip() == feat_a
                    for _e, sp_t, _t in node_matched_ends[n2]
                ):
                    tj_props["featured_route"] = ""
                    tj_props["featured_tier"] = ""
                    tj_props["featured_color"] = ""
                tj_props["is_spur"] = False
                if best_tj is None or b1.length_m < best_tj[0]:
                    best_tj = (b1.length_m, b1_id, tj_props, sp_a["minzoom"])

            if best_tj is not None:
                _ln, b1_id, tj_props, tj_mz = best_tj
                if b1_id not in tj_added and b1_id not in spans_by_edge:
                    tj_added.add(b1_id)
                    tj_bridges.append((b1_id, tj_props, tj_mz))

        for beid, tj_props, tj_mz in tj_bridges:
            bedge = osm.edges[beid]
            _enrich_onroad_display_props(tj_props, bedge)
            sp_b = {
                "edge_id": beid,
                "s0": 0.0,
                "s1": bedge.length_m,
                "full_edge": True,
                "props": tj_props,
                "minzoom": tj_mz,
                "bridged": True,
                "max_gis_len": 0.0,
            }
            spans_by_edge[beid].append(sp_b)
            _register_span_endpoints(beid, sp_b)
            stats["tj_osm_bridges"] += 1

        # 4b-i. Complete divided-boulevard separate_cycleway crossings along the same OSM
        #       highway=cycleway way_id (up to 3 hops / 45 m, e.g. 13th St contraflow way 416472796
        #       crossing both carriageways of Canyon Blvd straight in the street).
        cyc_bridges: list[tuple[list[int], dict, int]] = []
        cyc_added: set[int] = set()
        for n1, end_list in list(node_matched_ends.items()):
            cyc_ends = [
                (eid_a, sp_a, out_a)
                for eid_a, sp_a, out_a in end_list
                if osm.edges[eid_a].highway == "cycleway" and sp_a["props"].get("separate_cycleway")
            ]
            if len(cyc_ends) != 1:
                continue
            eid_a, sp_a, out_a = cyc_ends[0]
            if out_a == (0.0, 0.0):
                continue
            edge_a = osm.edges[eid_a]
            # Walk up to 3 unmatched edges strictly along the same OSM cycleway way_id
            cur_n = n1
            cur_dir = out_a
            walk_ids: list[int] = []
            walk_len = 0.0
            reached_matched = False
            for _hop in range(3):
                nxt_eid = None
                nxt_dir = (0.0, 0.0)
                for cand_id in osm.node_class_edges.get(("offstreet", cur_n), ()):
                    if cand_id == eid_a or cand_id in spans_by_edge or cand_id in cyc_added or cand_id in walk_ids:
                        continue
                    ce = osm.edges[cand_id]
                    if ce.way_id != edge_a.way_id or abs(ce.layer - edge_a.layer) > 0:
                        continue
                    cdir = _edge_dir_from(ce, cur_n)
                    if cur_dir[0] * cdir[0] + cur_dir[1] * cdir[1] >= 0.70:
                        nxt_eid = cand_id
                        nxt_dir = cdir
                        break
                if nxt_eid is None:
                    break
                ce = osm.edges[nxt_eid]
                walk_len += ce.length_m
                if walk_len > 45.0:
                    break
                walk_ids.append(nxt_eid)
                cur_n = ce.v if ce.u == cur_n else ce.u
                cur_dir = nxt_dir
                if cur_n in node_matched_ends:
                    reached_matched = True
                    break
            if reached_matched and walk_ids and not any(pe in cyc_added or pe in spans_by_edge for pe in walk_ids):
                c_props = dict(sp_a["props"])
                c_props["is_spur"] = False
                cyc_added.update(walk_ids)
                cyc_bridges.append((walk_ids, c_props, sp_a["minzoom"]))

        for path_ids, c_props, c_mz in cyc_bridges:
            for beid in path_ids:
                bedge = osm.edges[beid]
                sp_b = {
                    "edge_id": beid,
                    "s0": 0.0,
                    "s1": bedge.length_m,
                    "full_edge": True,
                    "props": dict(c_props),
                    "minzoom": c_mz,
                    "bridged": True,
                    "max_gis_len": 0.0,
                }
                spans_by_edge[beid].append(sp_b)
                _register_span_endpoints(beid, sp_b)
                stats["split_bike_crossing_completed"] += 1

        # Helper: check if an existing parallel matched street-level cycleway already crosses
        # within ~15 m of a pedestrian footway=crossing edge so we don't divert bike corridors
        # onto adjacent sidewalk crosswalks (e.g. 13th St & Canyon Blvd).
        def _has_parallel_matched_cycleway(cx_edge) -> bool:
            lon_m = 0.5 * (cx_edge.coords[0][0] + cx_edge.coords[-1][0])
            lat_m = 0.5 * (cx_edge.coords[0][1] + cx_edge.coords[-1][1])
            mx_c = 111320.0 * math.cos(math.radians(lat_m))
            my_c = 110540.0
            dx_c = (cx_edge.coords[-1][0] - cx_edge.coords[0][0]) * mx_c
            dy_c = (cx_edge.coords[-1][1] - cx_edge.coords[0][1]) * my_c
            cl_c = math.hypot(dx_c, dy_c)
            if cl_c < 1.0:
                return False
            ux_c, uy_c = dx_c / cl_c, dy_c / cl_c
            cx_c = int(math.floor(lon_m * osm.inv_cell))
            cy_c = int(math.floor(lat_m * osm.inv_cell))
            off_grid = osm.grids["offstreet"]
            seen_cands: set[int] = set()
            for dx_g in (-1, 0, 1):
                for dy_g in (-1, 0, 1):
                    for item in off_grid.get((cx_c + dx_g, cy_c + dy_g), ()):
                        cand_id = item[0]
                        if cand_id in seen_cands or cand_id not in spans_by_edge:
                            continue
                        seen_cands.add(cand_id)
                        ce = osm.edges[cand_id]
                        if ce.highway != "cycleway" or ce.way_id == cx_edge.way_id:
                            continue
                        if not any(sp["props"].get("separate_cycleway") for sp in spans_by_edge[cand_id]):
                            continue
                        cdx = (ce.coords[-1][0] - ce.coords[0][0]) * mx_c
                        cdy = (ce.coords[-1][1] - ce.coords[0][1]) * my_c
                        cl = math.hypot(cdx, cdy)
                        if cl < 1.0:
                            continue
                        if abs((cdx * ux_c + cdy * uy_c) / cl) < 0.75:
                            continue
                        cm_lon = 0.5 * (ce.coords[0][0] + ce.coords[-1][0])
                        cm_lat = 0.5 * (ce.coords[0][1] + ce.coords[-1][1])
                        if math.hypot((cm_lon - lon_m) * mx_c, (cm_lat - lat_m) * my_c) <= 15.0:
                            return True
            return False

        # 4b-ii. Complete split OSM bike crossings that terminated mid-road (e.g. a footway=crossing
        #        split at a median/arterial node where only one half was claimed by GIS, plus an
        #        optional <=25m bicycle=designated approach ramp into the connecting bike street).
        cx_bridges: list[tuple[list[int], dict, int]] = []
        cx_added: set[int] = set()
        for n1, end_list in list(node_matched_ends.items()):
            offstreet_ends = [
                (eid_a, sp_a, out_a)
                for eid_a, sp_a, out_a in end_list
                if osm.edges[eid_a].way_class == "offstreet"
            ]
            if len(offstreet_ends) != 1:
                continue
            eid_a, sp_a, out_a = offstreet_ends[0]
            if out_a == (0.0, 0.0):
                continue
            edge_a = osm.edges[eid_a]
            if edge_a.footway != "crossing":
                continue
            if _has_parallel_matched_cycleway(edge_a):
                continue

            best_cx: tuple[float, list[int], dict, int] | None = None
            for b1_id in osm.node_class_edges.get(("offstreet", n1), ()):
                if b1_id == eid_a or b1_id in spans_by_edge or b1_id in cx_added:
                    continue
                b1 = osm.edges[b1_id]
                if abs(b1.layer - edge_a.layer) > 0 or b1.length_m > 35.0:
                    continue
                is_same_crossing = (b1.way_id == edge_a.way_id) or (
                    b1.footway == "crossing" and b1.bicycle in ("yes", "designated")
                )
                if not is_same_crossing:
                    continue
                dir_b1 = _edge_dir_from(b1, n1)
                if out_a[0] * dir_b1[0] + out_a[1] * dir_b1[1] < 0.65:
                    continue
                n2 = b1.v if b1.u == n1 else b1.u
                if n2 == n1:
                    continue
                cx_props = dict(sp_a["props"])
                cx_props["is_spur"] = False
                if n2 in node_matched_ends:
                    if best_cx is None or b1.length_m < best_cx[0]:
                        best_cx = (b1.length_m, [b1_id], cx_props, sp_a["minzoom"])
                else:
                    # Check 1-hop bicycle=designated approach ramp into a matched bike route
                    for b2_id in osm.node_class_edges.get(("offstreet", n2), ()):
                        if b2_id == b1_id or b2_id in spans_by_edge or b2_id in cx_added:
                            continue
                        b2 = osm.edges[b2_id]
                        if abs(b2.layer - b1.layer) > 0 or b2.length_m > 25.0:
                            continue
                        if b2.bicycle not in ("yes", "designated") and b2.highway != "cycleway":
                            continue
                        tot = b1.length_m + b2.length_m
                        if tot > 45.0:
                            continue
                        n3 = b2.v if b2.u == n2 else b2.u
                        if n3 in (n1, n2) or n3 not in node_matched_ends:
                            continue
                        if best_cx is None or tot < best_cx[0]:
                            best_cx = (tot, [b1_id, b2_id], cx_props, sp_a["minzoom"])

            if best_cx is not None:
                _tot, path_ids, cx_props, cx_mz = best_cx
                if not any(pe in cx_added or pe in spans_by_edge for pe in path_ids):
                    cx_added.update(path_ids)
                    cx_bridges.append((path_ids, cx_props, cx_mz))

        for path_ids, cx_props, cx_mz in cx_bridges:
            for beid in path_ids:
                bedge = osm.edges[beid]
                sp_b = {
                    "edge_id": beid,
                    "s0": 0.0,
                    "s1": bedge.length_m,
                    "full_edge": True,
                    "props": dict(cx_props),
                    "minzoom": cx_mz,
                    "bridged": True,
                    "max_gis_len": 0.0,
                }
                spans_by_edge[beid].append(sp_b)
                _register_span_endpoints(beid, sp_b)
                stats["split_bike_crossing_completed"] += 1

    # 4c. Prune spurious short (< 32 m) conflation-induced full-edge dangling OSM whiskers
    #     created from grazing matches of much longer (> 60 m) GIS corridors, while preserving
    #     genuine mid-block splits (where the official GIS facility ended mid-block) and any
    #     edge that anchors a continuing unmatched fallback sub-run!
    fb_anchor_inv = 1.0 / 0.0002
    fb_anchor_grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
    for fb_feat, _fb_wclass in fallback_items:
        fb_coords = (fb_feat.get("geometry") or {}).get("coordinates") or []
        if len(fb_coords) >= 2:
            for ep in (fb_coords[0], fb_coords[-1]):
                ex, ey = float(ep[0]), float(ep[1])
                fb_anchor_grid[(int(math.floor(ex * fb_anchor_inv)), int(math.floor(ey * fb_anchor_inv)))].append((ex, ey))

    def _node_anchored_by_fallback(nid: int) -> bool:
        if not fb_anchor_grid:
            return False
        nlon, nlat = osm.nodes[nid]
        ncx = int(math.floor(nlon * fb_anchor_inv))
        ncy = int(math.floor(nlat * fb_anchor_inv))
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for ex, ey in fb_anchor_grid.get((ncx + dcx, ncy + dcy), ()):
                    if point_distance_m(nlon, nlat, ex, ey) <= 5.5:
                        return True
        return False

    def _node_touches_osm_crossing(nid: int) -> bool:
        for oeid in osm.node_edges.get(nid, ()):
            oe = osm.edges[oeid]
            if oe.footway == "crossing" or oe.highway == "crossing":
                return True
        return False

    for eid in list(spans_by_edge.keys()):
        edge = osm.edges[eid]
        kept_list = []
        for sp in spans_by_edge[eid]:
            sp_len = sp["s1"] - sp["s0"]
            if (
                not sp["bridged"]
                and sp["full_edge"]
                and sp_len < 32.0
                and sp["max_gis_len"] > 60.0
                and not str(sp["props"].get("featured_route") or "").strip()
            ):
                # Check if truly dangling at one end and anchored at the other; never prune an
                # off-street crosswalk approach ramp terminating at an OSM crossing!
                deg_start = len(node_matched_ends.get(edge.u, ())) if sp["s0"] <= 1e-3 else 1
                deg_end = len(node_matched_ends.get(edge.v, ())) if (edge.length_m - sp["s1"]) <= 1e-3 else 1
                if deg_start == 1 and sp["s0"] <= 1e-3:
                    if _node_anchored_by_fallback(edge.u) or (
                        edge.way_class == "offstreet" and _node_touches_osm_crossing(edge.u)
                    ):
                        deg_start += 1
                if deg_end == 1 and (edge.length_m - sp["s1"]) <= 1e-3:
                    if _node_anchored_by_fallback(edge.v) or (
                        edge.way_class == "offstreet" and _node_touches_osm_crossing(edge.v)
                    ):
                        deg_end += 1
                if (deg_start == 1 and deg_end >= 2) or (deg_end == 1 and deg_start >= 2):
                    stats["pruned_conflation_whiskers"] += 1
                    continue
            kept_list.append(sp)
        if kept_list:
            spans_by_edge[eid] = kept_list
        else:
            del spans_by_edge[eid]

    # 4c-ii. Suppress duplicate/phantom on-road `lanes` spans on major primary/trunk carriageways
    #        that lack explicit OSM cycleway tags when a parallel matched `separate_cycleway`
    #        (`protected`) already runs alongside within ~18 m (e.g. Diagonal Hwy / SH 119 where
    #        county Bikeable Shoulder claims otherwise paint duplicate blue lanes beside the
    #        physically separated purple protected cycleways).
    off_grid_sep = osm.grids["offstreet"]

    def _pt_paralleled_by_separate_cycleway(
        plon: float,
        plat: float,
        ptx: float,
        pty: float,
        road_oneway: bool,
        max_dist_m: float = 18.0,
        *,
        allow_city_cycleway_path: bool = False,
    ) -> bool:
        if not off_grid_sep:
            return False
        mx_p = scale_x(plat)
        my_p = 110540.0
        cx_p = int(math.floor(plon * osm.inv_cell))
        cy_p = int(math.floor(plat * osm.inv_cell))
        for dgx in (-1, 0, 1):
            for dgy in (-1, 0, 1):
                for x1, y1, x2, y2, ctx, cty, _cs, cslen, cand_id in off_grid_sep.get((cx_p + dgx, cy_p + dgy), ()):
                    if cand_id not in spans_by_edge:
                        continue
                    ce = osm.edges[cand_id]
                    has_sep = any(s["props"].get("separate_cycleway") for s in spans_by_edge[cand_id])
                    has_city_cw = (
                        allow_city_cycleway_path
                        and ce.highway == "cycleway"
                        and any(
                            str(s["props"].get("route_category") or "") == "paths"
                            and str(s["props"].get("source_region") or "").strip().lower() not in ("", "drcog")
                            for s in spans_by_edge[cand_id]
                        )
                    )
                    if not (has_sep or has_city_cw):
                        continue
                    dot = ptx * ctx + pty * cty
                    if road_oneway and ce.oneway:
                        if dot < 0.70:
                            continue
                    else:
                        if abs(dot) < 0.75:
                            continue
                    ax = (x1 - plon) * mx_p
                    ay = (y1 - plat) * my_p
                    dx = (x2 - x1) * mx_p
                    dy = (y2 - y1) * my_p
                    l2 = dx * dx + dy * dy
                    t = 0.0 if l2 <= 1e-6 else max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
                    if math.hypot(ax + t * dx, ay + t * dy) <= max_dist_m:
                        return True
        return False

    def _span_paralleled_by_separate_cycleway(edge: _OsmEdge, sp: dict) -> bool:
        if not off_grid_sep:
            return False
        if edge.way_class != "road":
            return False
        sp_cat = str(sp["props"].get("route_category") or "")
        sp_src = str(sp["props"].get("source_region") or "").strip().lower()
        is_trunk_lane_dup = edge.highway in ("primary", "trunk") and sp_cat == "lanes"
        is_drcog_prot_dup = (
            edge.highway in ("primary", "trunk", "secondary", "tertiary")
            and sp_cat == "protected"
            and sp_src == "drcog"
        )
        if not (is_trunk_lane_dup or is_drcog_prot_dup):
            return False
        if any(
            v in ("lane", "track", "buffered_lane", "opposite_lane", "opposite_track", "shoulder")
            for v in (edge.cycleway, edge.cycleway_left, edge.cycleway_right, edge.cycleway_both)
        ):
            return False
        sub_coords = (
            edge.coords
            if sp["full_edge"]
            else slice_polyline_by_distance(edge.coords, edge.cum_lens, sp["s0"], sp["s1"])
        )
        if len(sub_coords) < 2:
            return False
        sub_cum = polyline_cumulative_lengths(sub_coords)
        sub_len = sub_cum[-1]
        fracs = (0.5,) if sub_len < 20.0 else (0.25, 0.5, 0.75)
        hits = 0
        for fr in fracs:
            target_s = sub_len * fr
            plon, plat = sub_coords[0][0], sub_coords[0][1]
            ptx, pty = 1.0, 0.0
            for idx_s in range(len(sub_coords) - 1):
                if sub_cum[idx_s + 1] >= target_s - 1e-6 or idx_s == len(sub_coords) - 2:
                    seg_span = sub_cum[idx_s + 1] - sub_cum[idx_s]
                    u = 0.0 if seg_span <= 1e-6 else max(0.0, min(1.0, (target_s - sub_cum[idx_s]) / seg_span))
                    a_p, b_p = sub_coords[idx_s], sub_coords[idx_s + 1]
                    plon = a_p[0] + (b_p[0] - a_p[0]) * u
                    plat = a_p[1] + (b_p[1] - a_p[1]) * u
                    mx_s = scale_x(plat)
                    sdx = (b_p[0] - a_p[0]) * mx_s
                    sdy = (b_p[1] - a_p[1]) * 110540.0
                    sd = math.hypot(sdx, sdy)
                    if sd > 1e-6:
                        ptx, pty = sdx / sd, sdy / sd
                    break
            if _pt_paralleled_by_separate_cycleway(
                plon,
                plat,
                ptx,
                pty,
                edge.oneway,
                allow_city_cycleway_path=is_drcog_prot_dup,
            ):
                hits += 1
        return hits >= (1 if len(fracs) == 1 else 2)

    if off_grid_sep:
        for eid in list(spans_by_edge.keys()):
            edge = osm.edges[eid]
            kept_lanes = []
            for sp in spans_by_edge[eid]:
                if _span_paralleled_by_separate_cycleway(edge, sp):
                    stats["suppressed_parallel_cycleway_lanes"] += 1
                    continue
                kept_lanes.append(sp)
            if kept_lanes:
                spans_by_edge[eid] = kept_lanes
            else:
                del spans_by_edge[eid]

    # Rebuild node_matched_ends after whisker pruning
    node_matched_ends = defaultdict(list)
    for eid, sps in spans_by_edge.items():
        edge = osm.edges[eid]
        for sp in sps:
            if sp["s0"] <= 1e-3:
                node_matched_ends[edge.u].append((eid, sp, edge.start_tangent))
            if edge.length_m - sp["s1"] <= 1e-3:
                node_matched_ends[edge.v].append((eid, sp, edge.end_tangent))

    # 4d. Bridge dead-end paved off-street trail endpoints along short (<= 35 m, <= 3 hops)
    #     connected OSM off-street paths/sidewalks directly to the nearest intersection crosswalk
    #     (or existing matched bike node) so trails like 120th Ave Trail never stop in mid-air
    #     a few meters short of the intersection crosswalk.
    trail_bridge_adds: list[tuple[int, dict]] = []
    for nid, ends in list(node_matched_ends.items()):
        if len(ends) != 1 or _node_touches_osm_crossing(nid):
            continue
        src_eid, src_sp, _src_tan = ends[0]
        src_edge = osm.edges[src_eid]
        src_props = src_sp["props"]
        if src_edge.way_class != "offstreet":
            continue
        if str(src_props.get("route_category") or "") != "paths":
            continue
        if str(src_props.get("path_subtype") or "paved") != "paved":
            continue
        # Shortest 1..3 hop path <= 35 m over unclaimed off-street approach edges to a crossing
        best_path: tuple[float, list[int]] | None = None
        stack: list[tuple[int, float, list[int], set[int]]] = [(nid, 0.0, [], {nid})]
        while stack:
            cur_n, cur_d, path_eids, visited_n = stack.pop()
            if path_eids and (
                _node_touches_osm_crossing(cur_n)
                or len(node_matched_ends.get(cur_n, ())) >= 1
                or _node_anchored_by_fallback(cur_n)
            ):
                if best_path is None or cur_d < best_path[0]:
                    best_path = (cur_d, list(path_eids))
                continue
            if len(path_eids) >= 3:
                continue
            for oeid in osm.node_edges.get(cur_n, ()):
                if oeid in spans_by_edge or oeid in path_eids:
                    continue
                oe = osm.edges[oeid]
                if oe.way_class != "offstreet" or oe.layer != src_edge.layer:
                    continue
                if oe.footway == "crossing" or oe.highway not in ("path", "footway", "cycleway"):
                    continue
                nxt_n = oe.v if oe.u == cur_n else oe.u
                if nxt_n in visited_n:
                    continue
                nd = cur_d + oe.length_m
                if nd > 35.0:
                    continue
                if best_path is not None and nd >= best_path[0]:
                    continue
                stack.append((nxt_n, nd, path_eids + [oeid], visited_n | {nxt_n}))
        if best_path is not None:
            for beid in best_path[1]:
                be = osm.edges[beid]
                bprops = dict(src_props)
                bprops["width_m"] = resolve_bike_route_width_m(bprops, osm_width_m=be.osm_width_m)
                trail_bridge_adds.append((beid, {
                    "edge_id": beid,
                    "s0": 0.0,
                    "s1": be.length_m,
                    "props": bprops,
                    "minzoom": src_sp["minzoom"],
                    "bridged": True,
                    "full_edge": True,
                    "max_gis_len": src_sp["max_gis_len"],
                }))

    for beid, bsp in trail_bridge_adds:
        if beid not in spans_by_edge:
            spans_by_edge[beid] = [bsp]
            be = osm.edges[beid]
            node_matched_ends[be.u].append((beid, bsp, be.start_tangent))
            node_matched_ends[be.v].append((beid, bsp, be.end_tangent))
            stats["trail_crosswalk_bridges"] += 1

    # 5. Snap genuinely dangling fallback endpoints (<= 15 m) onto layer-compatible OSM
    #    bike-network nodes (or matched OSM bike segments if no bike node is closer).
    #    Never snap already-connected fallback vertices (e.g. sidewalk/crosswalk boxes
    #    around an intersection), never pull fallbacks onto unmarked non-bike road
    #    intersections, and never snap both ends of one feature to the same target.
    bike_node_ids: set[int] = set(node_matched_ends.keys())
    bike_interior_layers: dict[int, set[int]] = defaultdict(set)
    bike_interior_classes: dict[int, set[str]] = defaultdict(set)
    bike_seg_inv = 1.0 / 0.0004
    bike_seg_grid: dict[tuple[int, int], list[tuple[float, float, float, float, int, str, int]]] = defaultdict(list)

    for eid in spans_by_edge:
        e = osm.edges[eid]
        for nid in e.node_ids:
            bike_node_ids.add(nid)
            bike_interior_layers[nid].add(e.layer)
            bike_interior_classes[nid].add(e.way_class)
        for a, b in zip(e.coords, e.coords[1:]):
            x1, y1, x2, y2 = a[0], a[1], b[0], b[1]
            cx0 = int(math.floor(min(x1, x2) * bike_seg_inv))
            cx1 = int(math.floor(max(x1, x2) * bike_seg_inv))
            cy0 = int(math.floor(min(y1, y2) * bike_seg_inv))
            cy1 = int(math.floor(max(y1, y2) * bike_seg_inv))
            if (cx1 - cx0) <= 20 and (cy1 - cy0) <= 20:
                for cx in range(cx0, cx1 + 1):
                    for cy in range(cy0, cy1 + 1):
                        bike_seg_grid[(cx, cy)].append((x1, y1, x2, y2, e.layer, e.way_class, eid))

    snap_inv = 1.0 / 0.0003
    snap_grid: dict[tuple[int, int], list[tuple[float, float, int, bool]]] = defaultdict(list)

    for nid, (nlon, nlat) in osm.nodes.items():
        is_bike = nid in bike_node_ids
        if not is_bike and osm.node_degree(nid) < 2:
            continue
        snap_grid[(int(math.floor(nlon * snap_inv)), int(math.floor(nlat * snap_inv)))].append(
            (nlon, nlat, nid, is_bike)
        )

    # Index all fallback + passthrough endpoints (with outward tangents) & segments so we can
    # tell which fallback endpoints truly continue/turn into another GIS feature vs two
    # co-directional agency duplicates both dangling at the same dead-end.
    fb_seg_inv = 1.0 / 0.0004
    fb_end_grid: dict[tuple[int, int], list[tuple[float, float, float, float, int]]] = defaultdict(list)
    fb_seg_grid: dict[tuple[int, int], list[tuple[float, float, float, float, float, float, int]]] = defaultdict(list)

    def _walk_segment_cells(x1: float, y1: float, x2: float, y2: float, inv: float) -> set[tuple[int, int]]:
        cx0 = int(math.floor(min(x1, x2) * inv))
        cx1 = int(math.floor(max(x1, x2) * inv))
        cy0 = int(math.floor(min(y1, y2) * inv))
        cy1 = int(math.floor(max(y1, y2) * inv))
        if (cx1 - cx0) <= 20 and (cy1 - cy0) <= 20:
            return {(cx, cy) for cx in range(cx0, cx1 + 1) for cy in range(cy0, cy1 + 1)}
        # Long straight segment (> ~880 m): sample along the segment so every crossed cell is indexed
        steps = max(2, int(max(abs(x2 - x1), abs(y2 - y1)) * inv * 2.0) + 1)
        cells: set[tuple[int, int]] = set()
        for k in range(steps + 1):
            t = k / steps
            px = x1 + (x2 - x1) * t
            py = y1 + (y2 - y1) * t
            cells.add((int(math.floor(px * inv)), int(math.floor(py * inv))))
        return cells

    def _index_gis_feature(geom: dict | None, f_idx: int) -> None:
        if not isinstance(geom, dict):
            return
        gtype = geom.get("type")
        if gtype == "LineString":
            parts = [geom.get("coordinates") or []]
        elif gtype == "MultiLineString":
            parts = [p for p in (geom.get("coordinates") or []) if isinstance(p, (list, tuple))]
        else:
            return
        for f_coords in parts:
            if len(f_coords) < 2:
                continue
            for at_end in (False, True):
                ep = f_coords[-1] if at_end else f_coords[0]
                ex, ey = float(ep[0]), float(ep[1])
                etx, ety = _outward_tangent(f_coords, at_end=at_end)
                fb_end_grid[(int(math.floor(ex * fb_seg_inv)), int(math.floor(ey * fb_seg_inv)))].append(
                    (ex, ey, etx, ety, f_idx)
                )
            for a, b in zip(f_coords, f_coords[1:]):
                x1, y1, x2, y2 = float(a[0]), float(a[1]), float(b[0]), float(b[1])
                sx = scale_x(0.5 * (y1 + y2))
                dx = (x2 - x1) * sx
                dy = (y2 - y1) * 110540.0
                ln = math.hypot(dx, dy)
                if ln <= 1e-4:
                    continue
                stx, sty = dx / ln, dy / ln
                for cell in _walk_segment_cells(x1, y1, x2, y2, fb_seg_inv):
                    fb_seg_grid[cell].append((x1, y1, x2, y2, stx, sty, f_idx))

    for fb_idx, (fb_feat, _fb_wclass) in enumerate(fallback_items):
        _index_gis_feature(fb_feat.get("geometry"), fb_idx)
    for pt_feat in passthrough_features:
        _index_gis_feature(pt_feat.get("geometry"), -1)

    def _endpoint_connected_to_other_gis(
        lon: float,
        lat: float,
        tx: float,
        ty: float,
        self_idx: int,
        tol_m: float = 2.0,
    ) -> bool:
        fcx = int(math.floor(lon * fb_seg_inv))
        fcy = int(math.floor(lat * fb_seg_inv))
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for ex, ey, etx, ety, oidx in fb_end_grid.get((fcx + dcx, fcy + dcy), ()):
                    if oidx == self_idx:
                        continue
                    if point_distance_m(lon, lat, ex, ey) <= tol_m:
                        # Two co-directional agency lines ending at the same dead-end both
                        # point outward in the same direction (dot >= 0.80); a true corner
                        # or continuation has dot < 0.80.
                        if (tx != 0.0 or ty != 0.0) and (etx != 0.0 or ety != 0.0):
                            if tx * etx + ty * ety >= 0.80:
                                continue
                        return True
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for x1, y1, x2, y2, stx, sty, oidx in fb_seg_grid.get((fcx + dcx, fcy + dcy), ()):
                    if oidx == self_idx:
                        continue
                    # Ignore parallel overlapping lines from another agency when checking T-junctions
                    if (tx != 0.0 or ty != 0.0) and abs(tx * stx + ty * sty) >= 0.85:
                        continue
                    d, _t, _clon, _clat = point_to_segment_m(lon, lat, x1, y1, x2, y2)
                    if d <= tol_m:
                        return True
        return False

    pinned_nodes: set[int] = set()
    snapped_fallbacks: list[dict] = []

    for fb_idx, (fb_feat, fb_wclass) in enumerate(fallback_items):
        coords = list(fb_feat["geometry"]["coordinates"])
        if len(coords) < 2:
            continue
        orig_len_m = polyline_length_m(coords)
        is_closed_orig = point_distance_m(
            float(coords[0][0]), float(coords[0][1]), float(coords[-1][0]), float(coords[-1][1])
        ) < 2.0
        fb_layer = _fallback_layer(fb_feat["properties"])

        # Plan candidate snaps for both ends before mutating coords so we can prevent
        # both ends of a segment from snapping onto the same target (closed triangle/starburst).
        planned_snaps: dict[bool, tuple[float, float, int | None, float, bool]] = {}

        if not is_closed_orig:
            for is_end in (False, True):
                pt = coords[-1] if is_end else coords[0]
                lon, lat = float(pt[0]), float(pt[1])
                tx, ty = _outward_tangent(coords, at_end=is_end)
                is_connected = _endpoint_connected_to_other_gis(lon, lat, tx, ty, fb_idx, tol_m=2.0)
                # Connected fallback corners (e.g. crosswalk boxes) only allow a tiny
                # move-only micro-snap (<= 2.5 m) onto an actual OSM bike node/segment so
                # they never get pulled diagonally into a road intersection.
                max_snap_here = 2.5 if is_connected else fallback_snap_m

                cx, cy = int(math.floor(lon * snap_inv)), int(math.floor(lat * snap_inv))
                sx = scale_x(lat)
                best_key = None
                best_target: tuple[float, float, int | None, float] | None = None

                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for nlon, nlat, nid, is_bike in snap_grid.get((cx + dcx, cy + dcy), ()):
                            if not is_bike and is_connected:
                                continue
                            n_layers = osm.node_layers.get(nid) or bike_interior_layers.get(nid, ())
                            if fb_layer not in n_layers:
                                continue
                            d = point_distance_m(lon, lat, nlon, nlat)
                            if d > max_snap_here:
                                continue
                            n_classes = osm.node_classes.get(nid) or bike_interior_classes.get(nid, ())
                            same_cls = fb_wclass in n_classes
                            if not is_bike:
                                # Non-bike OSM intersection nodes are only allowed for truly
                                # dangling endpoints heading straight ahead across an unmarked
                                # street (dot >= 0.60 same-class / >= 0.72 cross-class),
                                # never pulling a sidewalk sideways across a curb.
                                if d > 12.0:
                                    continue
                                if d > 2.0 and (tx != 0.0 or ty != 0.0):
                                    dx = (nlon - lon) * sx
                                    dy = (nlat - lat) * 110540.0
                                    req_dot = 0.60 if same_cls else 0.72
                                    if (tx * dx + ty * dy) / max(d, 1e-6) < req_dot:
                                        continue
                                elif not same_cls and d > 2.0:
                                    continue
                            elif not same_cls and d > 14.0:
                                continue
                            if fb_wclass == "offstreet" and d > 3.5 and (tx != 0.0 or ty != 0.0):
                                if not same_cls:
                                    # Never pull a parallel sidepath sideways into a road bike lane centerline
                                    dx = (nlon - lon) * sx
                                    dy = (nlat - lat) * 110540.0
                                    if (tx * dx + ty * dy) / max(d, 1e-6) < 0.60:
                                        continue
                                elif osm.crosses_parallel_road(lon, lat, nlon, nlat, tx, ty, fb_layer):
                                    continue
                            cand_key = (0 if is_bike else 2, 0 if same_cls else 1, d)
                            if best_key is None or cand_key < best_key:
                                best_key = cand_key
                                best_target = (nlon, nlat, nid, d)

                # Fallback to projecting onto a layer-compatible matched bike segment if no bike node matched
                if best_target is None or best_key[0] > 0:
                    scx, scy = int(math.floor(lon * bike_seg_inv)), int(math.floor(lat * bike_seg_inv))
                    for dcx in (-1, 0, 1):
                        for dcy in (-1, 0, 1):
                            for x1, y1, x2, y2, e_layer, e_cls, _eid in bike_seg_grid.get((scx + dcx, scy + dcy), ()):
                                if e_layer != fb_layer:
                                    continue
                                d, _t, clon, clat = point_to_segment_m(lon, lat, x1, y1, x2, y2)
                                if d > max_snap_here:
                                    continue
                                same_cls = e_cls == fb_wclass
                                if not same_cls and d > 14.0:
                                    continue
                                if fb_wclass == "offstreet" and d > 3.5 and (tx != 0.0 or ty != 0.0):
                                    if not same_cls:
                                        dx = (clon - lon) * sx
                                        dy = (clat - lat) * 110540.0
                                        if (tx * dx + ty * dy) / max(d, 1e-6) < 0.60:
                                            continue
                                    elif osm.crosses_parallel_road(lon, lat, clon, clat, tx, ty, fb_layer):
                                        continue
                                cand_key = (1, 0 if same_cls else 1, d)
                                if best_key is None or cand_key < best_key:
                                    best_key = cand_key
                                    best_target = (clon, clat, None, d)

                if best_target is None:
                    continue
                nlon, nlat, nid, d = best_target
                if d <= 0.05:
                    if nid is not None:
                        pinned_nodes.add(nid)
                    continue

                adj_pt = coords[-2] if is_end else coords[1]
                end_seg_len = point_distance_m(lon, lat, float(adj_pt[0]), float(adj_pt[1]))
                append_mode = (not is_connected) and end_seg_len < 15.0 and d > 4.0

                # Reject sharp hairpin reversals (folding back > ~105° onto the segment)
                # or sideways pulls on very short fallback segments.
                if d > 4.0 and (tx != 0.0 or ty != 0.0):
                    dx = (nlon - lon) * sx
                    dy = (nlat - lat) * 110540.0
                    dot = (tx * dx + ty * dy) / max(d, 1e-6)
                    min_dot = 0.15 if orig_len_m < 25.0 else -0.25
                    if dot < min_dot:
                        continue

                planned_snaps[is_end] = (nlon, nlat, nid, d, append_mode)

        # Prevent both endpoints of the same fallback feature from snapping to the same target
        if False in planned_snaps and True in planned_snaps:
            s_lon, s_lat, _s_nid, s_d, _s_app = planned_snaps[False]
            e_lon, e_lat, _e_nid, e_d, _e_app = planned_snaps[True]
            if point_distance_m(s_lon, s_lat, e_lon, e_lat) < 2.0:
                if orig_len_m < 20.0:
                    planned_snaps.clear()
                elif s_d <= e_d:
                    del planned_snaps[True]
                else:
                    del planned_snaps[False]

        for is_end in (False, True):
            if is_end not in planned_snaps:
                continue
            nlon, nlat, nid, _d, append_mode = planned_snaps[is_end]
            cand_coords = list(coords)
            if append_mode:
                if is_end:
                    cand_coords.append([nlon, nlat])
                else:
                    cand_coords.insert(0, [nlon, nlat])
            else:
                if is_end:
                    cand_coords[-1] = [nlon, nlat]
                else:
                    cand_coords[0] = [nlon, nlat]
            # Never collapse a feature below 2 m or close an open line into a loop
            if polyline_length_m(cand_coords) < 2.0:
                continue
            if point_distance_m(
                float(cand_coords[0][0]),
                float(cand_coords[0][1]),
                float(cand_coords[-1][0]),
                float(cand_coords[-1][1]),
            ) < 2.0:
                continue
            coords = cand_coords
            if nid is not None:
                pinned_nodes.add(nid)
            stats["fallback_endpoints_snapped"] += 1

        fb_feat["geometry"]["coordinates"] = coords
        _enrich_onroad_fallback_props(fb_feat["properties"])
        snapped_fallbacks.append(fb_feat)

    # 5b. Divided-boulevard z15+ dual-carriageway expansion:
    #     For on-street median centerlines preserved by the median guard, keep the single
    #     median spine for z8-z14 (tippecanoe.maxzoom=14) and emit both opposing oneway=yes
    #     OSM carriageways at z15+ (tippecanoe.minzoom=15) strictly forward-oriented so
    #     MapLibre line-offset places dedicated bike lanes cleanly on each outer curb!
    divided_edge_claims: dict[int, list[tuple[float, float, dict, float]]] = defaultdict(list)
    for fb_feat in snapped_fallbacks:
        fb_props = fb_feat["properties"]
        if str(fb_props.get("route_category") or "") not in ONSTREET_CATEGORIES:
            continue
        fb_coords = fb_feat["geometry"]["coordinates"]
        if len(fb_coords) < 2:
            continue
        sub_pts_d, samples_d = _subdivide_gis_line(fb_coords, sample_step_m=sample_step_m)
        if not samples_d:
            continue
        fb_len = sum(s[4] for s in samples_d)
        if fb_len < 12.0:
            continue
        fb_layer = _fallback_layer(fb_props)

        pair_matches: list[tuple[tuple[int, float], tuple[int, float]] | None] = []
        matched_len = 0.0
        for mlon, mlat, tx, ty, slen in samples_d:
            pair = osm.match_divided_pair(
                mlon,
                mlat,
                tx,
                ty,
                max_dist_m=road_radius_m,
                min_alignment=min_alignment,
                expected_layer=fb_layer,
            )
            pair_matches.append(pair)
            if pair is not None:
                matched_len += slen

        if matched_len < 20.0 or (matched_len / fb_len) < 0.50:
            continue

        # Collect per-side runs and record z15+ claims on both opposing carriageways
        claimed_sides = 0
        for side_idx in (0, 1):
            side_runs: list[tuple[int, list[float], int, int]] = []
            i = 0
            n_d = len(pair_matches)
            while i < n_d:
                if pair_matches[i] is None:
                    i += 1
                    continue
                eid_cur = pair_matches[i][side_idx][0]
                s_vals = [pair_matches[i][side_idx][1]]
                j = i + 1
                while j < n_d and pair_matches[j] is not None and pair_matches[j][side_idx][0] == eid_cur:
                    s_vals.append(pair_matches[j][side_idx][1])
                    j += 1
                side_runs.append((eid_cur, s_vals, i, j))
                i = j

            def _expand_existing_partial_span(eid_target: int, edge_target: _OsmEdge, s_lo: float, s_hi: float, src_props: dict) -> bool:
                existing_sps = spans_by_edge.get(eid_target)
                if not existing_sps:
                    return False
                sp_cat = str(src_props.get("route_category") or "")
                same_cat = [
                    es for es in existing_sps
                    if str((es.get("props") or {}).get("route_category") or "") == sp_cat
                ]
                if not same_cat or any(es.get("full_edge") for es in same_cat):
                    return False
                cur_min = min(float(es["s0"]) for es in same_cat)
                cur_max = max(float(es["s1"]) for es in same_cat)
                new_s0 = min(cur_min, s_lo)
                new_s1 = max(cur_max, s_hi)
                if (new_s1 - new_s0) <= (cur_max - cur_min) + 5.0:
                    return False
                base_sp = max(same_cat, key=lambda es: float(es["s1"]) - float(es["s0"]))
                base_sp["s0"] = 0.0 if new_s0 <= 4.0 else new_s0
                base_sp["s1"] = edge_target.length_m if (edge_target.length_m - new_s1) <= 4.0 else new_s1
                base_sp["full_edge"] = (
                    base_sp["s0"] <= 1e-3 and (edge_target.length_m - base_sp["s1"]) <= 1e-3
                )
                spans_by_edge[eid_target] = [es for es in existing_sps if es not in same_cat] + [base_sp]
                return True

            side_added = False
            for r_i, (eid_cur, s_vals, i0, i1) in enumerate(side_runs):
                edge = osm.edges[eid_cur]
                for v_pt in (sub_pts_d[i0], sub_pts_d[i1]):
                    d_v, s_v, _cl, _ct = project_point_onto_polyline(edge.coords, edge.cum_lens, v_pt[0], v_pt[1])
                    if d_v <= road_radius_m + 8.0:
                        s_vals.append(s_v)
                s_min = max(0.0, min(s_vals))
                s_max = min(edge.length_m, max(s_vals))
                if edge.length_m <= 20.0:
                    s_min, s_max = 0.0, edge.length_m
                elif s_max - s_min < 2.0:
                    s_min = max(0.0, s_min - 1.5)
                    s_max = min(edge.length_m, s_max + 1.5)
                if eid_cur in spans_by_edge:
                    _expand_existing_partial_span(eid_cur, edge, s_min, s_max, fb_props)
                    side_added = True
                    continue
                divided_edge_claims[eid_cur].append((s_min, s_max, dict(fb_props), fb_len))
                side_added = True

                # Bridge short 1-2 edge intersection gaps along the same oneway carriageway
                if r_i + 1 < len(side_runs):
                    eid_nxt = side_runs[r_i + 1][0]
                    if eid_nxt != eid_cur:
                        e_cur = osm.edges[eid_cur]
                        e_nxt = osm.edges[eid_nxt]
                        bridge_ids = osm.find_osm_path_within(e_cur, e_nxt, max_dist_m=max_bridge_gap_m)
                        if bridge_ids:
                            for beid in bridge_ids:
                                if beid in spans_by_edge:
                                    continue
                                bedge = osm.edges[beid]
                                if bedge.way_class == "road" and bedge.oneway and not bedge.is_link:
                                    divided_edge_claims[beid].append((0.0, bedge.length_m, dict(fb_props), fb_len))
            if side_added:
                claimed_sides += 1

        if claimed_sides == 2:
            # Overview median spine retires cleanly at z14; z15+ renders the dual carriageways
            tip_fb = dict(fb_feat.get("tippecanoe") or {})
            tip_fb["layer"] = tip_fb.get("layer") or layer_name
            tip_fb["maxzoom"] = 14
            fb_feat["tippecanoe"] = tip_fb
            fb_props["divided_overview"] = True
            stats["divided_boulevard_medians_capped_z14"] += 1

    # 5b-ii. Mirror primary oneway=yes spans on divided boulevards onto their opposing partner
    #        carriageway at z15+ when GIS snapped to only one side of a divided road (e.g. Baseline Rd,
    #        South Boulder Rd, Sheridan Blvd, Erie Pkwy), keeping both carriageways continuous!
    for eid, sps in spans_by_edge.items():
        edge = osm.edges[eid]
        if edge.way_class != "road" or not edge.oneway or edge.is_link:
            continue
        for sp in sps:
            sp_props = sp["props"]
            if str(sp_props.get("route_category") or "") not in ONSTREET_CATEGORIES:
                continue
            sp_coords = (
                edge.coords
                if sp["full_edge"]
                else slice_polyline_by_distance(edge.coords, edge.cum_lens, sp["s0"], sp["s1"])
            )
            if len(sp_coords) < 2:
                continue
            sub_pts_o, samples_o = _subdivide_gis_line(sp_coords, sample_step_m=sample_step_m)
            if not samples_o:
                continue
            opp_hits: list[tuple[int, float] | None] = []
            for mlon, mlat, tx, ty, _slen in samples_o:
                opp_hits.append(
                    osm.match_opposing_carriageway(
                        edge,
                        mlon,
                        mlat,
                        tx,
                        ty,
                        min_perp_m=4.0,
                        max_perp_m=24.0,
                        min_alignment=min_alignment,
                    )
                )
            i = 0
            n_o = len(opp_hits)
            while i < n_o:
                if opp_hits[i] is None:
                    i += 1
                    continue
                oeid = opp_hits[i][0]
                s_vals = [opp_hits[i][1]]
                j = i + 1
                while j < n_o and opp_hits[j] is not None and opp_hits[j][0] == oeid:
                    s_vals.append(opp_hits[j][1])
                    j += 1
                oedge = osm.edges[oeid]
                for v_pt in (sub_pts_o[i], sub_pts_o[j]):
                    d_v, s_v, _cl, _ct = project_point_onto_polyline(oedge.coords, oedge.cum_lens, v_pt[0], v_pt[1])
                    if d_v <= 26.0:
                        s_vals.append(s_v)
                s_min = max(0.0, min(s_vals))
                s_max = min(oedge.length_m, max(s_vals))
                if oedge.length_m <= 20.0:
                    s_min, s_max = 0.0, oedge.length_m
                elif s_max - s_min < 2.0:
                    s_min = max(0.0, s_min - 1.5)
                    s_max = min(oedge.length_m, s_max + 1.5)
                if oeid not in spans_by_edge:
                    divided_edge_claims[oeid].append((s_min, s_max, dict(sp_props), edge.length_m))
                    stats["divided_opposing_mirrors_added"] += 1
                else:
                    # If the opposing carriageway only caught a partial stub (e.g. near a median
                    # nose where the two carriageways converge), expand that same-category span so
                    # the opposing bike lane stays continuous instead of truncating into a stub.
                    existing_sps = spans_by_edge[oeid]
                    sp_cat = str(sp_props.get("route_category") or "")
                    same_cat = [
                        es for es in existing_sps
                        if str((es.get("props") or {}).get("route_category") or "") == sp_cat
                    ]
                    if same_cat and not any(es.get("full_edge") for es in same_cat):
                        cur_min = min(float(es["s0"]) for es in same_cat)
                        cur_max = max(float(es["s1"]) for es in same_cat)
                        new_s0 = min(cur_min, s_min)
                        new_s1 = max(cur_max, s_max)
                        if (new_s1 - new_s0) > (cur_max - cur_min) + 5.0:
                            base_sp = max(same_cat, key=lambda es: float(es["s1"]) - float(es["s0"]))
                            base_sp["s0"] = 0.0 if new_s0 <= 4.0 else new_s0
                            base_sp["s1"] = oedge.length_m if (oedge.length_m - new_s1) <= 4.0 else new_s1
                            base_sp["full_edge"] = (
                                base_sp["s0"] <= 1e-3 and (oedge.length_m - base_sp["s1"]) <= 1e-3
                            )
                            spans_by_edge[oeid] = [
                                es for es in existing_sps if es not in same_cat
                            ] + [base_sp]
                            stats["divided_opposing_mirrors_added"] += 1
                i = j

    divided_detail_features: list[dict] = []
    if divided_edge_claims:
        div_spans_by_edge: dict[int, list[dict]] = defaultdict(list)
        for eid, claims in sorted(divided_edge_claims.items()):
            edge = osm.edges[eid]
            resolved = _resolve_claim_group(eid, edge, claims)
            for sp in resolved:
                sp["props"].pop("divided_overview", None)
                sp["props"]["divided_carriageway"] = True
                sp["minzoom"] = 15
                div_spans_by_edge[eid].append(sp)

        # 5c. Cross-feature forward intersection bridging along oneway=yes carriageways
        #     (up to 3 edges / <= 80 m across wide divided-boulevard intersections & turn bays,
        #     connecting into either another divided carriageway span or an existing primary road span).
        div_start_at: dict[int, list[tuple[int, dict]]] = defaultdict(list)
        div_end_at: dict[int, list[tuple[int, dict]]] = defaultdict(list)
        for eid, sps in div_spans_by_edge.items():
            e = osm.edges[eid]
            for sp in sps:
                if sp["s0"] <= 1e-3:
                    div_start_at[e.u].append((eid, sp))
                if e.length_m - sp["s1"] <= 1e-3:
                    div_end_at[e.v].append((eid, sp))

        # Also index primary road spans (which may touch the divided road where the median ends)
        prim_road_at_node: dict[int, list[tuple[int, dict]]] = defaultdict(list)
        for eid, sps in spans_by_edge.items():
            e = osm.edges[eid]
            if e.way_class != "road":
                continue
            for sp in sps:
                if sp["s0"] <= 1e-3:
                    prim_road_at_node[e.u].append((eid, sp))
                if e.length_m - sp["s1"] <= 1e-3:
                    prim_road_at_node[e.v].append((eid, sp))

        div_bridge_max_m = 80.0
        div_bridge_max_edges = 5
        div_bridges: list[tuple[list[int], dict]] = []
        div_bridged_eids: set[int] = set()

        for n_from, end_items in list(div_end_at.items()):
            if n_from in div_start_at or n_from in prim_road_at_node:
                continue  # already cleanly connected forward
            for eid_a, sp_a in end_items:
                edge_a = osm.edges[eid_a]
                # _outward_tangent(..., at_end=True) points forward along u -> v out of v!
                fwd_a = edge_a.end_tangent
                if fwd_a == (0.0, 0.0):
                    continue
                n_from_lon, n_from_lat = osm.nodes[n_from]
                sx = scale_x(n_from_lat)

                # BFS forward along oneway=yes road edges (u -> v) up to 3 hops / 80 m
                best_path: tuple[float, list[int]] | None = None
                frontier: list[tuple[int, float, list[int], set[int]]] = [(n_from, 0.0, [], {n_from})]
                for _depth in range(div_bridge_max_edges):
                    next_frontier = []
                    for cur_n, cur_len, path_eids, vis_n in frontier:
                        for beid in osm.node_class_edges.get(("road", cur_n), ()):
                            if beid in spans_by_edge or beid in div_spans_by_edge or beid in div_bridged_eids:
                                continue
                            be = osm.edges[beid]
                            if not be.oneway or be.u != cur_n or be.is_link:
                                continue
                            if abs(be.layer - edge_a.layer) > 0:
                                continue
                            # Step forward tangent at u is -start_tangent (since start_tangent points outward/backwards)
                            step_dir = (-be.start_tangent[0], -be.start_tangent[1])
                            if fwd_a[0] * step_dir[0] + fwd_a[1] * step_dir[1] < 0.45:
                                continue
                            tot_len = cur_len + be.length_m
                            if tot_len > div_bridge_max_m:
                                continue
                            nxt_n = be.v
                            if nxt_n in vis_n:
                                continue
                            new_path = path_eids + [beid]

                            # Check if nxt_n lands on a compatible forward divided span or primary road span
                            hit_target = False
                            for _teid, tsp in div_start_at.get(nxt_n, ()):
                                if _spans_compatible_for_bridge(sp_a["props"], tsp["props"]):
                                    te = osm.edges[_teid]
                                    fwd_b = (-te.start_tangent[0], -te.start_tangent[1])
                                    if fwd_a[0] * fwd_b[0] + fwd_a[1] * fwd_b[1] >= 0.50:
                                        hit_target = True
                                        break
                            if not hit_target:
                                for _teid, tsp in prim_road_at_node.get(nxt_n, ()):
                                    if _spans_compatible_for_bridge(sp_a["props"], tsp["props"]):
                                        hit_target = True
                                        break

                            if hit_target:
                                tlon, tlat = osm.nodes[nxt_n]
                                dx = (tlon - n_from_lon) * sx
                                dy = (tlat - n_from_lat) * 110540.0
                                chord = math.hypot(dx, dy)
                                if chord > 1e-4 and (fwd_a[0] * dx + fwd_a[1] * dy) / chord >= 0.55:
                                    if best_path is None or tot_len < best_path[0]:
                                        best_path = (tot_len, new_path)
                            else:
                                next_frontier.append((nxt_n, tot_len, new_path, vis_n | {nxt_n}))
                    frontier = next_frontier
                    if not frontier:
                        break

                if best_path is not None:
                    _blen, path_eids = best_path
                    if not any(pe in div_bridged_eids or pe in div_spans_by_edge or pe in spans_by_edge for pe in path_eids):
                        div_bridges.append((path_eids, dict(sp_a["props"])))
                        div_bridged_eids.update(path_eids)

        # Also bridge backward from dangling divided starts (u) into nearby primary road spans
        for n_to, start_items in list(div_start_at.items()):
            if n_to in div_end_at or n_to in prim_road_at_node:
                continue
            for eid_b, sp_b in start_items:
                edge_b = osm.edges[eid_b]
                back_b = edge_b.start_tangent  # outward/backwards from u
                if back_b == (0.0, 0.0):
                    continue
                n_to_lon, n_to_lat = osm.nodes[n_to]
                sx = scale_x(n_to_lat)
                best_path = None
                frontier = [(n_to, 0.0, [], {n_to})]
                for _depth in range(div_bridge_max_edges):
                    next_frontier = []
                    for cur_n, cur_len, path_eids, vis_n in frontier:
                        for beid in osm.node_class_edges.get(("road", cur_n), ()):
                            if beid in spans_by_edge or beid in div_spans_by_edge or beid in div_bridged_eids:
                                continue
                            be = osm.edges[beid]
                            if not be.oneway or be.v != cur_n or be.is_link:
                                continue
                            if abs(be.layer - edge_b.layer) > 0:
                                continue
                            step_back = (-be.end_tangent[0], -be.end_tangent[1])
                            if back_b[0] * step_back[0] + back_b[1] * step_back[1] < 0.45:
                                continue
                            tot_len = cur_len + be.length_m
                            if tot_len > div_bridge_max_m:
                                continue
                            prev_n = be.u
                            if prev_n in vis_n:
                                continue
                            new_path = path_eids + [beid]
                            hit_target = any(
                                _spans_compatible_for_bridge(sp_b["props"], tsp["props"])
                                for _teid, tsp in prim_road_at_node.get(prev_n, ())
                            )
                            if hit_target:
                                tlon, tlat = osm.nodes[prev_n]
                                dx = (tlon - n_to_lon) * sx
                                dy = (tlat - n_to_lat) * 110540.0
                                chord = math.hypot(dx, dy)
                                if chord > 1e-4 and (back_b[0] * dx + back_b[1] * dy) / chord >= 0.55:
                                    if best_path is None or tot_len < best_path[0]:
                                        best_path = (tot_len, new_path)
                            else:
                                next_frontier.append((prev_n, tot_len, new_path, vis_n | {prev_n}))
                    frontier = next_frontier
                    if not frontier:
                        break
                if best_path is not None:
                    _blen, path_eids = best_path
                    if not any(pe in div_bridged_eids or pe in div_spans_by_edge or pe in spans_by_edge for pe in path_eids):
                        div_bridges.append((path_eids, dict(sp_b["props"])))
                        div_bridged_eids.update(path_eids)

        for path_eids, b_props in div_bridges:
            stats["divided_intersection_gaps_bridged"] += 1
            for beid in path_eids:
                bedge = osm.edges[beid]
                bp = _enrich_onroad_display_props(dict(b_props), bedge)
                bp.pop("divided_overview", None)
                bp["divided_carriageway"] = True
                div_spans_by_edge[beid].append({
                    "edge_id": beid,
                    "s0": 0.0,
                    "s1": bedge.length_m,
                    "full_edge": True,
                    "props": bp,
                    "minzoom": 15,
                    "bridged": True,
                    "max_gis_len": 0.0,
                })

        # Prune isolated short (< 32 m) dangling divided-carriageway grazing whiskers
        div_node_deg: Counter = Counter()
        for eid, sps in div_spans_by_edge.items():
            e = osm.edges[eid]
            for sp in sps:
                if sp["s0"] <= 1e-3:
                    div_node_deg[e.u] += 1
                if e.length_m - sp["s1"] <= 1e-3:
                    div_node_deg[e.v] += 1
        for nid in prim_road_at_node:
            div_node_deg[nid] += 1

        div_full_spans: list[dict] = []
        div_partial_spans: list[dict] = []
        for eid in sorted(div_spans_by_edge.keys()):
            e = osm.edges[eid]
            for sp in div_spans_by_edge[eid]:
                if _span_paralleled_by_separate_cycleway(e, sp):
                    stats["suppressed_parallel_cycleway_lanes"] += 1
                    continue
                sp_len = sp["s1"] - sp["s0"]
                if (
                    not sp["bridged"]
                    and sp["full_edge"]
                    and sp_len < 32.0
                    and sp["max_gis_len"] > 60.0
                    and not str(sp["props"].get("featured_route") or "").strip()
                ):
                    du = div_node_deg.get(e.u, 0) if sp["s0"] <= 1e-3 else 1
                    dv = div_node_deg.get(e.v, 0) if (e.length_m - sp["s1"]) <= 1e-3 else 1
                    if (du <= 1 and dv >= 2) or (dv <= 1 and du >= 2) or (du <= 1 and dv <= 1):
                        stats["divided_whiskers_pruned"] += 1
                        continue
                if sp["full_edge"]:
                    div_full_spans.append(sp)
                else:
                    div_partial_spans.append(sp)

        # Coalesce divided oneway carriageways strictly forward (u -> v) without ever reversing
        div_out_map: dict[int, list[int]] = defaultdict(list)
        div_in_map: dict[int, list[int]] = defaultdict(list)
        for idx, sp in enumerate(div_full_spans):
            e = osm.edges[sp["edge_id"]]
            div_out_map[e.u].append(idx)
            div_in_map[e.v].append(idx)

        div_next: dict[int, int] = {}
        div_has_prev: set[int] = set()
        for nid, in_idxs in div_in_map.items():
            out_idxs = div_out_map.get(nid)
            if len(in_idxs) != 1 or not out_idxs or len(out_idxs) != 1:
                continue
            ia, ib = in_idxs[0], out_idxs[0]
            if ia == ib:
                continue
            spa, spb = div_full_spans[ia], div_full_spans[ib]
            if _display_coalesce_key(spa["props"], spa["minzoom"]) != _display_coalesce_key(spb["props"], spb["minzoom"]):
                continue
            ea, eb = osm.edges[spa["edge_id"]], osm.edges[spb["edge_id"]]
            if {ea.u, ea.v} == {eb.u, eb.v}:
                continue
            if ea.end_tangent[0] * eb.start_tangent[0] + ea.end_tangent[1] * eb.start_tangent[1] <= -0.30:
                div_next[ia] = ib
                div_has_prev.add(ib)

        div_used = [False] * len(div_full_spans)
        for pass_cycles in (False, True):
            for s_idx in range(len(div_full_spans)):
                if div_used[s_idx]:
                    continue
                if not pass_cycles and s_idx in div_has_prev:
                    continue
                div_used[s_idx] = True
                sp0 = div_full_spans[s_idx]
                e0 = osm.edges[sp0["edge_id"]]
                c_coords = list(e0.coords)
                c_len = e0.length_m
                visited_n = {e0.u, e0.v}
                cur_i = s_idx
                while cur_i in div_next:
                    nxt_i = div_next[cur_i]
                    if div_used[nxt_i]:
                        break
                    en = osm.edges[div_full_spans[nxt_i]["edge_id"]]
                    if en.v in visited_n or c_len + en.length_m > max_coalesce_len_m:
                        break
                    div_used[nxt_i] = True
                    c_coords.extend(en.coords[1:])
                    visited_n.add(en.v)
                    c_len += en.length_m
                    cur_i = nxt_i
                cleaned, _nh = gis_hygiene.unfold_hairpins_and_dedupe_vertices(c_coords)
                if len(cleaned) >= 2 and polyline_length_m(cleaned) >= 0.5:
                    divided_detail_features.append({
                        "type": "Feature",
                        "properties": dict(sp0["props"]),
                        "geometry": {"type": "LineString", "coordinates": cleaned},
                        "tippecanoe": {"layer": layer_name, "minzoom": 15},
                    })

        for sp in div_partial_spans:
            edge = osm.edges[sp["edge_id"]]
            sub_coords = slice_polyline_by_distance(edge.coords, edge.cum_lens, sp["s0"], sp["s1"])
            cleaned, _nh = gis_hygiene.unfold_hairpins_and_dedupe_vertices(sub_coords)
            if len(cleaned) >= 2 and polyline_length_m(cleaned) >= 0.5:
                divided_detail_features.append({
                    "type": "Feature",
                    "properties": dict(sp["props"]),
                    "geometry": {"type": "LineString", "coordinates": cleaned},
                    "tippecanoe": {"layer": layer_name, "minzoom": 15},
                })
        stats["divided_carriageway_z15_features"] = len(divided_detail_features)

    # 6. Smooth short (< 80 m) A->B->A paths-subtype flickers across degree-2 bike-network
    #    nodes (e.g. a 25 m paved bridge/crosswalk slab inside a continuous soft trail or
    #    sidepath), then coalesce consecutive full-edge matched spans across degree-2 nodes
    full_spans: list[dict] = []
    partial_spans: list[dict] = []
    for eid in sorted(spans_by_edge.keys()):
        for sp in spans_by_edge[eid]:
            if sp["full_edge"]:
                full_spans.append(sp)
            else:
                partial_spans.append(sp)

    for sp in partial_spans:
        e = osm.edges[sp["edge_id"]]
        if sp["s0"] <= 1e-3:
            pinned_nodes.add(e.u)
        if e.length_m - sp["s1"] <= 1e-3:
            pinned_nodes.add(e.v)

    bike_node_spans: dict[int, list[int]] = defaultdict(list)
    for idx, sp in enumerate(full_spans):
        e = osm.edges[sp["edge_id"]]
        bike_node_spans[e.u].append(idx)
        bike_node_spans[e.v].append(idx)

    # Smooth isolated short (< 80 m) A -> B -> A path_subtype & on-road display attribute flickers
    for idx, sp in enumerate(full_spans):
        props = sp["props"]
        cat = str(props.get("route_category") or "")
        e = osm.edges[sp["edge_id"]]
        if e.length_m >= 80.0:
            continue
        nu_s = [o for o in bike_node_spans.get(e.u, ()) if o != idx]
        nv_s = [o for o in bike_node_spans.get(e.v, ()) if o != idx]
        if len(nu_s) != 1 or len(nv_s) != 1:
            continue
        pa = full_spans[nu_s[0]]["props"]
        pb = full_spans[nv_s[0]]["props"]
        if cat == "paths":
            if (
                str(pa.get("route_category") or "") == "paths"
                and str(pb.get("route_category") or "") == "paths"
                and str(pa.get("path_subtype") or "") == str(pb.get("path_subtype") or "")
                and str(pa.get("path_subtype") or "") != str(props.get("path_subtype") or "")
            ):
                props["path_subtype"] = pa["path_subtype"]
                props["FACILITYTYPE"] = pa.get("FACILITYTYPE", props.get("FACILITYTYPE", ""))
                stats["smoothed_subtype_flickers"] += 1
        elif cat in ONSTREET_CATEGORIES:
            if (
                str(pa.get("route_category") or "") == cat
                and str(pb.get("route_category") or "") == cat
                and bool(pa.get("is_oneway")) == bool(pb.get("is_oneway")) == bool(props.get("is_oneway"))
            ):
                for attr in ("onroad_subtype", "lane_side", "road_class"):
                    va = pa.get(attr)
                    vb = pb.get(attr)
                    if va == vb and va != props.get(attr):
                        props[attr] = va
                        stats["smoothed_onroad_attr_flickers"] += 1

    def _is_directed_span(sp: dict) -> bool:
        p = sp["props"]
        return bool(p.get("is_oneway")) or str(p.get("lane_side") or "") in ("right", "left")

    mergeable_node: dict[int, tuple[int, int]] = {}
    directed_next: dict[int, int] = {}
    directed_has_prev: set[int] = set()
    for nid, sidxs in bike_node_spans.items():
        if len(sidxs) != 2 or nid in pinned_nodes:
            continue
        i_a, i_b = sidxs
        if i_a == i_b:
            continue
        sp_a, sp_b = full_spans[i_a], full_spans[i_b]
        if _display_coalesce_key(sp_a["props"], sp_a["minzoom"]) != _display_coalesce_key(sp_b["props"], sp_b["minzoom"]):
            continue
        ea, eb = osm.edges[sp_a["edge_id"]], osm.edges[sp_b["edge_id"]]
        if {ea.u, ea.v} == {eb.u, eb.v}:
            continue
        ta = ea.start_tangent if ea.u == nid else ea.end_tangent
        tb = eb.start_tangent if eb.u == nid else eb.end_tangent
        if ta[0] * tb[0] + ta[1] * tb[1] <= -0.30:
            if _is_directed_span(sp_a):
                # Preserve forward u -> v vertex order for oneway / single-sided bike lanes
                if ea.v == nid and eb.u == nid:
                    directed_next[i_a] = i_b
                    directed_has_prev.add(i_b)
                elif eb.v == nid and ea.u == nid:
                    directed_next[i_b] = i_a
                    directed_has_prev.add(i_a)
            else:
                mergeable_node[nid] = (i_a, i_b)

    used_full: list[bool] = [False] * len(full_spans)
    conflated_features: list[dict] = []

    def _node_touches_car_road(nid: int | None) -> bool:
        if nid is None:
            return False
        return any(osm.edges[oe].way_class == "road" for oe in osm.node_edges.get(nid, ()))

    def _trim_separate_cycleway_dogleg(
        pts: list[list[float]],
        start_nid: int | None,
        end_nid: int | None,
    ) -> list[list[float]]:
        """Drop short routing-connector doglegs (20-85 deg, <=15 m) where an OSM separate
        cycleway bends diagonally to snap to a car street centerline node (e.g. 13th & Spruce)."""
        out = list(pts)
        # Trim start routing hook if start node sits on a car street
        if len(out) >= 3 and _node_touches_car_road(start_nid):
            p0, p1, p2 = out[0], out[1], out[2]
            sx = scale_x(0.5 * (p0[1] + p1[1]))
            dx_t, dy_t = (p0[0] - p1[0]) * sx, (p0[1] - p1[1]) * 110540.0
            dx_p, dy_p = (p1[0] - p2[0]) * sx, (p1[1] - p2[1]) * 110540.0
            lt, lp = math.hypot(dx_t, dy_t), math.hypot(dx_p, dy_p)
            if 1.0 <= lt <= 15.0 and lp >= 4.0:
                cos_a = max(-1.0, min(1.0, (dx_t * dx_p + dy_t * dy_p) / (lt * lp)))
                bend = math.degrees(math.acos(cos_a))
                if 20.0 <= bend <= 85.0:
                    out = out[1:]
                    stats["separate_cycleway_doglegs_trimmed"] += 1
        # Trim end routing hook if end node sits on a car street
        if len(out) >= 3 and _node_touches_car_road(end_nid):
            p0, p1, p2 = out[-1], out[-2], out[-3]
            sx = scale_x(0.5 * (p0[1] + p1[1]))
            dx_t, dy_t = (p0[0] - p1[0]) * sx, (p0[1] - p1[1]) * 110540.0
            dx_p, dy_p = (p1[0] - p2[0]) * sx, (p1[1] - p2[1]) * 110540.0
            lt, lp = math.hypot(dx_t, dy_t), math.hypot(dx_p, dy_p)
            if 1.0 <= lt <= 15.0 and lp >= 4.0:
                cos_a = max(-1.0, min(1.0, (dx_t * dx_p + dy_t * dy_p) / (lt * lp)))
                bend = math.degrees(math.acos(cos_a))
                if 20.0 <= bend <= 85.0:
                    out = out[:-1]
                    stats["separate_cycleway_doglegs_trimmed"] += 1
        return out

    def _emit_osm_feature(
        coords: list[list[float]],
        props: dict,
        minzoom: int,
        *,
        start_nid: int | None = None,
        end_nid: int | None = None,
    ) -> None:
        cleaned, _n_hp = gis_hygiene.unfold_hairpins_and_dedupe_vertices(coords)
        if props.get("separate_cycleway") and len(cleaned) >= 3:
            cleaned = _trim_separate_cycleway_dogleg(cleaned, start_nid, end_nid)
        if len(cleaned) < 2 or polyline_length_m(cleaned) < 0.5:
            return
        conflated_features.append({
            "type": "Feature",
            "properties": dict(props),
            "geometry": {
                "type": "LineString",
                "coordinates": cleaned,
            },
            "tippecanoe": {
                "layer": layer_name,
                "minzoom": int(minzoom),
            },
        })

    for pass_cycles in (False, True):
        for start_idx in range(len(full_spans)):
            if used_full[start_idx]:
                continue
            sp0 = full_spans[start_idx]
            e0 = osm.edges[sp0["edge_id"]]

            if _is_directed_span(sp0):
                if not pass_cycles and start_idx in directed_has_prev:
                    continue
                used_full[start_idx] = True
                chain_coords = list(e0.coords)
                chain_start_nid = e0.u
                chain_end_nid = e0.v
                visited_nodes = {e0.u, e0.v}
                chain_len = e0.length_m
                cur_idx = start_idx
                while cur_idx in directed_next:
                    nxt_idx = directed_next[cur_idx]
                    if used_full[nxt_idx]:
                        break
                    en = osm.edges[full_spans[nxt_idx]["edge_id"]]
                    if en.v in visited_nodes or chain_len + en.length_m > max_coalesce_len_m:
                        break
                    used_full[nxt_idx] = True
                    chain_coords.extend(en.coords[1:])
                    visited_nodes.add(en.v)
                    chain_end_nid = en.v
                    chain_len += en.length_m
                    cur_idx = nxt_idx
                    stats["coalesced_osm_edges"] += 1
                _emit_osm_feature(
                    chain_coords,
                    sp0["props"],
                    sp0["minzoom"],
                    start_nid=chain_start_nid,
                    end_nid=chain_end_nid,
                )
                continue

            u_m = e0.u in mergeable_node
            v_m = e0.v in mergeable_node
            if not pass_cycles and u_m and v_m:
                continue

            used_full[start_idx] = True
            if u_m and not v_m:
                chain_coords = list(reversed(e0.coords))
                chain_start_nid = e0.v
                cur_node = e0.u
                visited_nodes = {e0.v, e0.u}
            else:
                chain_coords = list(e0.coords)
                chain_start_nid = e0.u
                cur_node = e0.v
                visited_nodes = {e0.u, e0.v}
            chain_len = e0.length_m
            cur_idx = start_idx

            while cur_node in mergeable_node:
                pair = mergeable_node[cur_node]
                nxt_idx = pair[1] if pair[0] == cur_idx else pair[0]
                if used_full[nxt_idx]:
                    break
                en = osm.edges[full_spans[nxt_idx]["edge_id"]]
                nxt_node = en.v if en.u == cur_node else en.u
                if nxt_node in visited_nodes or chain_len + en.length_m > max_coalesce_len_m:
                    break
                used_full[nxt_idx] = True
                if en.u == cur_node:
                    chain_coords.extend(en.coords[1:])
                else:
                    chain_coords.extend(list(reversed(en.coords))[1:])
                cur_node = nxt_node
                visited_nodes.add(cur_node)
                chain_len += en.length_m
                cur_idx = nxt_idx
                stats["coalesced_osm_edges"] += 1

            _emit_osm_feature(
                chain_coords,
                sp0["props"],
                sp0["minzoom"],
                start_nid=chain_start_nid,
                end_nid=cur_node,
            )

    for sp in partial_spans:
        edge = osm.edges[sp["edge_id"]]
        sub_coords = slice_polyline_by_distance(edge.coords, edge.cum_lens, sp["s0"], sp["s1"])
        _emit_osm_feature(sub_coords, sp["props"], sp["minzoom"])

    # 7. Final T-junction closure for any remaining truly-dangling endpoints stopping
    #    5-15.5 m straight ahead of a crossing corridor (same layer, no OSM connector edge).
    #    Never fabricate a road crossing by shooting an off-street path across an unmarked
    #    OSM road onto a sidepath on the far side of the street.
    all_bike_feats = conflated_features + snapped_fallbacks
    if max_tj_direct_snap_m > 0.0 and len(all_bike_feats) >= 2:
        t_inv = 1.0 / 0.0004
        t_seg_grid: dict[tuple[int, int], list[tuple[float, float, float, float, float, float, int, int]]] = defaultdict(list)
        road_seg_grid: dict[tuple[int, int], list[tuple[float, float, float, float, int]]] = defaultdict(list)

        for r_eid, r_edge in enumerate(osm.edges):
            if r_edge.way_class != "road" or r_eid in spans_by_edge:
                continue
            for a, b in zip(r_edge.coords, r_edge.coords[1:]):
                x1, y1, x2, y2 = a[0], a[1], b[0], b[1]
                for cell in _walk_segment_cells(x1, y1, x2, y2, t_inv):
                    road_seg_grid[cell].append((x1, y1, x2, y2, r_edge.layer))

        def _crosses_unmarked_road(lon1: float, lat1: float, lon2: float, lat2: float, layer: int) -> bool:
            cx0 = int(math.floor(min(lon1, lon2) * t_inv)) - 1
            cx1 = int(math.floor(max(lon1, lon2) * t_inv)) + 1
            cy0 = int(math.floor(min(lat1, lat2) * t_inv)) - 1
            cy1 = int(math.floor(max(lat1, lat2) * t_inv)) + 1
            for cx in range(cx0, cx1 + 1):
                for cy in range(cy0, cy1 + 1):
                    for x1, y1, x2, y2, r_layer in road_seg_grid.get((cx, cy), ()):
                        if r_layer != layer:
                            continue
                        if _segs_intersect(lon1, lat1, lon2, lat2, x1, y1, x2, y2):
                            return True
                        d_start, _, _, _ = point_to_segment_m(lon1, lat1, x1, y1, x2, y2)
                        if d_start <= 2.5:
                            return True
            return False

        feat_layers: list[int] = [_fallback_layer(f["properties"]) for f in all_bike_feats]
        for idx, f in enumerate(all_bike_feats):
            coords = f["geometry"]["coordinates"]
            fl = feat_layers[idx]
            for a, b in zip(coords, coords[1:]):
                x1, y1, x2, y2 = a[0], a[1], b[0], b[1]
                sx = scale_x(0.5 * (y1 + y2))
                dx = (x2 - x1) * sx
                dy = (y2 - y1) * 110540.0
                ln = math.hypot(dx, dy)
                if ln <= 1e-4:
                    continue
                stx, sty = dx / ln, dy / ln
                cx0 = int(math.floor(min(x1, x2) * t_inv))
                cx1 = int(math.floor(max(x1, x2) * t_inv))
                cy0 = int(math.floor(min(y1, y2) * t_inv))
                cy1 = int(math.floor(max(y1, y2) * t_inv))
                if (cx1 - cx0) <= 20 and (cy1 - cy0) <= 20:
                    for cx in range(cx0, cx1 + 1):
                        for cy in range(cy0, cy1 + 1):
                            t_seg_grid[(cx, cy)].append((x1, y1, x2, y2, stx, sty, fl, idx))

        for idx, f in enumerate(all_bike_feats):
            coords = f["geometry"]["coordinates"]
            if len(coords) < 2:
                continue
            fl = feat_layers[idx]
            is_offstreet = str((f.get("properties") or {}).get("route_category") or "") == "paths"
            for is_end in (False, True):
                pt = coords[-1] if is_end else coords[0]
                lon, lat = float(pt[0]), float(pt[1])
                tx, ty = _outward_tangent(coords, at_end=is_end)
                if tx == 0.0 and ty == 0.0:
                    continue
                sx = scale_x(lat)
                cx, cy = int(math.floor(lon * t_inv)), int(math.floor(lat * t_inv))

                # First confirm endpoint truly dangles (> 5 m from any other bike feature)
                already_connected = False
                best_hit: tuple[float, float, float] | None = None
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for x1, y1, x2, y2, stx, sty, ofl, oidx in t_seg_grid.get((cx + dcx, cy + dcy), ()):
                            if oidx == idx:
                                continue
                            d, _t, clon, clat = point_to_segment_m(lon, lat, x1, y1, x2, y2)
                            if d <= 5.0:
                                already_connected = True
                                break
                            if d > max_tj_direct_snap_m or ofl != fl:
                                continue
                            # Non-parallel intersecting corridor straight ahead of outward tangent
                            if abs(tx * stx + ty * sty) >= 0.85:
                                continue
                            dx = (clon - lon) * sx
                            dy = (clat - lat) * 110540.0
                            dist = math.hypot(dx, dy)
                            if dist < 5.0:
                                continue
                            if (tx * dx + ty * dy) / dist < 0.72:
                                continue
                            if is_offstreet and _crosses_unmarked_road(lon, lat, clon, clat, fl):
                                continue
                            if best_hit is None or dist < best_hit[0]:
                                best_hit = (dist, clon, clat)
                        if already_connected:
                            break
                    if already_connected:
                        break

                if not already_connected and best_hit is not None:
                    _dist, clon, clat = best_hit
                    if is_end:
                        coords = list(coords) + [[clon, clat]]
                    else:
                        coords = [[clon, clat]] + list(coords)
                    f["geometry"]["coordinates"] = coords
                    stats["tj_direct_closures"] += 1

    loops = [
        f
        for f in passthrough_features
        if str((f.get("properties") or {}).get("source_region") or "").lower() == "official_loop"
        or str((f.get("properties") or {}).get("route_category") or "") == "featured"
    ]
    other_pass = [f for f in passthrough_features if f not in loops]

    raw_out = {
        "type": geojson.get("type", "FeatureCollection"),
        "features": other_pass + all_bike_feats + divided_detail_features + loops,
    }
    if isinstance(geojson.get("metadata"), dict):
        raw_out["metadata"] = dict(geojson["metadata"])

    out_geojson, post_stats = gis_hygiene.run(raw_out)
    for feat in out_geojson.get("features") or ():
        props = feat.get("properties")
        if isinstance(props, dict) and not props.get("width_m"):
            props["width_m"] = resolve_bike_route_width_m(props)
    stats["post_hygiene_dupes_dropped"] = post_stats.get("dropped_exact_duplicates", 0)
    stats["post_hygiene_hairpins_unfolded"] = post_stats.get("hairpins_unfolded", 0)
    stats["post_hygiene_slivers_dropped"] = post_stats.get("dropped_slivers", 0)
    stats["conflated_osm_features"] = len(conflated_features)
    stats["fallback_features"] = len(snapped_fallbacks)
    stats["output_features"] = len(out_geojson.get("features") or [])
    return out_geojson, dict(stats)
