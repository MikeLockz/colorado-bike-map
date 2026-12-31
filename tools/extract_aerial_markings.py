#!/usr/bin/env python3
"""Offline batch extractor: Parametric aerial-guided intersection markings for the Front Range.

Combines:
  1. Pluggable 3-inch leaf-off government orthophoto providers:
     - ``boulder_2024_3in``: City of Boulder 2024 3-inch aerial MapServer (Boulder County:
       Boulder, Gunbarrel, Louisville, Superior, Lafayette, Erie)
     - ``drcog_2024_3in``: DRCOG DRAPP 2024 3-inch ImageServer (full Front Range / Denver Metro:
       Broomfield, Westminster, and eastern Boulder County)
     - ``drapp_2022_3in_s3``: Colorado OIT AWS Open Data ``s3://colorado-public-imagery/DRAPP/DRAPP2022/``
       unsigned 3-inch GeoTIFF fallback via OIT Public Imagery Layer Index
  2. Surveyed DRCOG 2024 edge-of-pavement polygons (backend/drcog_pavement_polygons.json)
  3. Cached Front Range OSM road networks & GIS bike/trail inventories

Writes WGS84 GeoJSON to ``backend/aerial_markings.json`` containing high-precision
parametric intersection markings consumed by ``backend/tile_pipeline/road_markings.py``:
  - ``crosswalk`` (curb-to-curb completed continental crosswalks, split at medians)
  - ``bike_crosswalk`` (full-span green dashed bike zebra crossings across throat)
  - ``bike_merge_zone`` + ``bike_merge_dash`` (dashed green & white car-bike merge zones)
  - ``bike_box`` (true in-road advance green bike boxes ahead of recessed stop bars)
  - ``protected_corner_bikeway`` + ``protected_corner_island`` (Dutch corner sweeps)
  - ``stop_bar`` (full-lane transverse white stop bars on incoming approaches)

Usage:
  python3 tools/extract_aerial_markings.py --all --providers boulder_2024_3in --out backend/aerial_markings.json
  python3 tools/extract_aerial_markings.py --all --out backend/aerial_markings.json
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import concurrent.futures
import datetime
import io
import json
import math
import os
import re
import sys
import threading
import urllib.parse
import urllib.request

import numpy as np
from PIL import Image, ImageDraw
from shapely.geometry import LineString, Point, Polygon, box, shape
from shapely.ops import unary_union

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
for p in (BACKEND_DIR, TOOLS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from aerial_markings_prototype import (
    BOULDER_AERIAL_EXPORT_URL,
    CropProjection,
    angle_diff_rad,
    binary_dilate,
    extract_green_bike_features,
    extract_white_markings,
    image_to_data_uri,
    render_cv_overlay_png,
)
from graph_cache import REGIONS, UNIFIED_GRAPH_CONFIG, UNIFIED_SERVICE_BBOX
from tile_pipeline.pavement import DEFAULT_PAVEMENT_PATH, load_pavement_features
from tile_pipeline.road_markings import build_road_markings_features

DEFAULT_OUT_PATH = os.path.join(BACKEND_DIR, "aerial_markings.json")
DEFAULT_CACHE_DIR = os.path.join(REPO_ROOT, ".cache", "boulder_aerials")

# City of Boulder 2024 3-inch aerial MapServer usable WGS84 envelope (EPSG:2876 fullExtent)
BOULDER_AERIAL_BBOX = (39.960, -105.298, 40.088, -105.182)
BOULDER_2024_SERVER_BBOX = (39.857, -105.711, 40.277, -105.050)

# DRCOG DRAPP 2024 3-inch (0.25 ft) ImageServer — covers entire Denver Metro / Front Range
DRCOG_2024_IMAGESERVER_EXPORT_URL = (
    "https://drcog-data.sanborn.com/arcgis/rest/services/"
    "DRCOG_2024/DRCOG_Final_Ortho_2024/ImageServer/exportImage"
)
DRCOG_2024_SERVER_BBOX = (39.118, -105.932, 40.307, -103.668)

# Colorado OIT Public Imagery Layer Index (layer 6 = DRAPP_2022) -> AWS Open Data S3 GeoTIFFs
OIT_DRAPP2022_INDEX_QUERY_URL = (
    "https://gis.colorado.gov/public/rest/services/OIT/"
    "Public_Imagery_Layer_Index/MapServer/6/query"
)

DEFAULT_PROVIDERS = ("boulder_2024_3in", "drcog_2024_3in", "drapp_2022_3in_s3")
_PROVIDER_LABELS = {
    "boulder_2024_3in": "2024 3-in Boulder Aerial",
    "drcog_2024_3in": "2024 3-in DRCOG DRAPP Aerial",
    "drapp_2022_3in_s3": "2022 3-in DRAPP Open Data (S3)",
}

# Priority corridors get processed first when running with --limit
PRIORITY_CORRIDORS = (
    # Boulder core
    "30th street",
    "folsom street",
    "broadway",
    "arapahoe avenue",
    "colorado avenue",
    "pearl street",
    "baseline road",
    "iris avenue",
    "valmont road",
    "28th street",
    "13th street",
    "canyon boulevard",
    "table mesa drive",
    "moorhead avenue",
    "college avenue",
    "university avenue",
    "spruce street",
    "pine street",
    # Boulder County (Gunbarrel, Louisville, Superior, Lafayette, Erie)
    "lookout road",
    "north 75th street",
    "south boulder road",
    "west south boulder road",
    "via appia way",
    "mccaslin boulevard",
    "south mccaslin boulevard",
    "dillon road",
    "west dillon road",
    "coalton road",
    "east baseline road",
    "south public road",
    "north public road",
    "erie parkway",
    "east county line road",
    # Broomfield & Westminster
    "west 120th avenue",
    "west midway boulevard",
    "east midway boulevard",
    "main street",
    "sheridan boulevard",
    "north sheridan boulevard",
    "west 136th avenue",
    "lowell boulevard",
    "interlocken boulevard",
    "interlocken loop",
    "flatiron crossing drive",
    "west 104th avenue",
    "west 92nd avenue",
    "federal boulevard",
    "wadsworth parkway",
    # Arvada, Golden, Lakewood & Wheat Ridge
    "ralston road",
    "west 64th avenue",
    "west 72nd avenue",
    "west 80th avenue",
    "west 58th avenue",
    "west 44th avenue",
    "west 38th avenue",
    "west 32nd avenue",
    "kipling street",
    "garrison street",
    "wadsworth boulevard",
    "west 20th avenue",
    "west 10th avenue",
    "west 6th avenue",
    "west alameda avenue",
    "west jewell avenue",
    "washington avenue",
    # Denver Metro protected bikeways & neighborhood bikeways
    "14th street",
    "15th street",
    "16th street",
    "17th avenue",
    "18th street",
    "19th street",
    "blake street",
    "larimer street",
    "lawrence street",
    "arapahoe street",
    "stout street",
    "champa street",
    "lincoln street",
    "marion street",
    "downing street",
    "franklin street",
    "lafayette street",
    "gaylord street",
    "bannock street",
    "cherokee street",
    "speer boulevard",
    "east colfax avenue",
    "west colfax avenue",
    "east 12th avenue",
    "east 13th avenue",
    "east 7th avenue",
    "east 1st avenue",
    "east alameda avenue",
    "east evans avenue",
    "east montview boulevard",
    "martin luther king jr boulevard",
    # South Denver Metro (Englewood, Sheridan, Littleton, Greenwood Village, Centennial, Highlands Ranch)
    "south broadway",
    "west belleview avenue",
    "east belleview avenue",
    "west littleton boulevard",
    "west bowles avenue",
    "west mineral avenue",
    "west dry creek road",
    "east dry creek road",
    "east arapahoe road",
    "east orchard road",
    "east county line road",
    "south university boulevard",
    "south colorado boulevard",
    "south holly street",
    "south quebec street",
    "south yosemite street",
    "south peoria street",
    "south windermere street",
    "south prince street",
    "south lowell boulevard",
    "south sheridan boulevard",
    "west oxford avenue",
    "east oxford avenue",
    "west hampden avenue",
    "east hampden avenue",
    "east quincy avenue",
    "highlands ranch parkway",
    "south lucerne boulevard",
    "lucent boulevard",
    "east wildcat reserve parkway",
    "south parker road",
    "east iliff avenue",
    "south havana street",
    "east yale avenue",
    "york street",
    "josephine street",
    "university boulevard",
    "colorado boulevard",
    "monaco parkway",
    "west 23rd avenue",
    "west 29th avenue",
    "east 23rd avenue",
    "east 29th avenue",
    "east 35th avenue",
    "west 13th avenue",
    "west 14th avenue",
    "south broadway",
    "north broadway",
    "washington street",
    # East Denver Metro (Aurora, Thornton, Northglenn, Commerce City, Brighton)
    "east mississippi avenue",
    "east exposition avenue",
    "east alameda parkway",
    "east 6th avenue",
    "east 17th place",
    "east montview boulevard",
    "east smith road",
    "south chambers road",
    "north chambers road",
    "south buckley road",
    "south tower road",
    "south sable boulevard",
    "south peoria street",
    "south havana street",
    "east iliff avenue",
    "east yale avenue",
    "east smoky hill road",
    "east 104th avenue",
    "east 120th avenue",
    "east 128th avenue",
    "east 136th avenue",
    "thornton parkway",
    "washington street",
    "colorado boulevard",
    "holly street",
    "quebec street",
    "east 88th avenue",
    "east 96th avenue",
    "east 104th avenue",
    "bridge street",
    "east bromley lane",
    "south 4th avenue",
    "south main street",
    # North Front Range (Longmont, Lyons, Berthoud, Loveland)
    "main street",
    "ken pratt boulevard",
    "9th avenue",
    "17th avenue",
    "21st avenue",
    "3rd avenue",
    "hover street",
    "sunset street",
    "francis street",
    "pace street",
    "mountain view avenue",
    "nelson road",
    "airport road",
    "mountain avenue",
    "west eisenhower boulevard",
    "east eisenhower boulevard",
    "north lincoln avenue",
    "north cleveland avenue",
    "taft avenue",
    "north wilson avenue",
    "east 1st street",
    "west 1st street",
    "east 29th street",
    "west 29th street",
    "east 37th street",
    "boise avenue",
    "madison avenue",
    "st. louis avenue",
    "sherman street",
    "grant street",
    "logan street",
    "stuart street",
    "tennyson street",
    "pecos street",
    "zuni street",
    "kalamath street",
    "santa fe drive",
)

_ARTERIAL_HIGHWAYS = frozenset({
    "trunk",
    "primary",
    "secondary",
    "tertiary",
    "unclassified",
})

_OSM_BIKE_LANE_VALUES = frozenset({
    "lane",
    "track",
    "opposite_lane",
    "opposite_track",
    "buffered_lane",
})

_DIR_PREFIX_RE = re.compile(r"^(?:north|south|east|west|n|s|e|w)\s+", re.IGNORECASE)


def _normalize_street_base(name: str) -> str:
    """Strip leading cardinal direction so 'East Midway Blvd' == 'West Midway Blvd'."""
    s = re.sub(r"\s+", " ", name.strip().lower())
    s = _DIR_PREFIX_RE.sub("", s)
    return s


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:64]


def _in_bbox(lat: float, lon: float, bbox: tuple[float, float, float, float]) -> bool:
    return bbox[0] <= lat <= bbox[2] and bbox[1] <= lon <= bbox[3]


def classify_area(lat: float, lon: float) -> str:
    """Tag an intersection with its Front Range sub-area for reporting and QC."""
    if _in_bbox(lat, lon, BOULDER_AERIAL_BBOX):
        return "boulder"
    for area in (
        "superior",
        "louisville_lafayette",
        "erie",
        "westminster",
        "broomfield",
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
        if area in REGIONS and _in_bbox(lat, lon, REGIONS[area]["bbox"]):
            return area
    if lon <= -105.12 and lat >= 40.02:
        return "gunbarrel_boco"
    return "front_range"


def _grid_cells(min_lon: float, min_lat: float, max_lon: float, max_lat: float, cell: float = 0.002):
    x0 = int(math.floor(min_lon / cell))
    x1 = int(math.floor(max_lon / cell))
    y0 = int(math.floor(min_lat / cell))
    y1 = int(math.floor(max_lat / cell))
    for gx in range(x0, x1 + 1):
        for gy in range(y0, y1 + 1):
            yield (gx, gy)


class SpatialIndex:
    """Simple lon/lat grid index over Shapely geometries for fast batch crops."""

    def __init__(self, cell: float = 0.002):
        self.cell = cell
        self.items: list[tuple[object, dict]] = []
        self.grid: dict[tuple[int, int], list[int]] = defaultdict(list)

    def add(self, geom_obj, payload: dict) -> None:
        if geom_obj is None or geom_obj.is_empty:
            return
        idx = len(self.items)
        self.items.append((geom_obj, payload))
        minx, miny, maxx, maxy = geom_obj.bounds
        for key in _grid_cells(minx, miny, maxx, maxy, self.cell):
            self.grid[key].append(idx)

    def query_bbox(self, min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> list[tuple[object, dict]]:
        seen: set[int] = set()
        out: list[tuple[object, dict]] = []
        qbox = box(min_lon, min_lat, max_lon, max_lat)
        for key in _grid_cells(min_lon, min_lat, max_lon, max_lat, self.cell):
            for idx in self.grid.get(key, ()):
                if idx in seen:
                    continue
                seen.add(idx)
                g, payload = self.items[idx]
                if g.intersects(qbox):
                    out.append((g, payload))
        return out


def _import_bike_routing_core():
    """Import compiled Rust PyO3 extension (auto-discovering repo venv site-packages for abi3)."""
    try:
        import bike_routing_core  # type: ignore
        return bike_routing_core
    except ImportError:
        import glob as _glob
        for sp in sorted(_glob.glob(os.path.join(REPO_ROOT, "venv", "lib", "python*", "site-packages"))):
            if sp not in sys.path:
                sys.path.insert(0, sp)
        try:
            import bike_routing_core  # type: ignore
            return bike_routing_core
        except ImportError:
            return None


def load_merged_osm_network(
    osm_paths: list[str],
    bbox: tuple[float, float, float, float] = UNIFIED_SERVICE_BBOX,
) -> tuple[dict[int, tuple[float, float]], list[dict]]:
    """Load and deduplicate OSM nodes (as (lat, lon)) and ways across cached Front Range files.

    Prefers the compiled Rust `rust_load_filtered_osm_files` loader so native `.osm.pbf`
    and `.json` sources stream fast with minimal memory.
    """
    min_lat, min_lon, max_lat, max_lon = bbox
    existing_paths = [p for p in osm_paths if p and os.path.isfile(p)]
    if existing_paths:
        rust_mod = _import_bike_routing_core()
        if rust_mod is not None and hasattr(rust_mod, "rust_load_filtered_osm_files"):
            raw_nodes, _nt, raw_ways = rust_mod.rust_load_filtered_osm_files(existing_paths, False)
            nodes: dict[int, tuple[float, float]] = {}
            for nid, (lon, lat) in raw_nodes.items():
                if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                    nodes[int(nid)] = (float(lat), float(lon))
            return nodes, raw_ways

    nodes = {}
    ways_by_id: dict[int, dict] = {}
    for path in existing_paths:
        if path.lower().endswith(".pbf"):
            raise RuntimeError(
                f"Cannot parse {path} without compiled bike_routing_core extension; "
                "build Rust core (`cargo build --release --features python`) first."
            )
        with open(path, "r", encoding="utf-8") as handle:
            osm = json.load(handle)
        for el in osm.get("elements", []):
            etype = el.get("type")
            if etype == "node" and "lat" in el and "lon" in el:
                lat, lon = float(el["lat"]), float(el["lon"])
                if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                    nodes[int(el["id"])] = (lat, lon)
            elif etype == "way":
                wid = el.get("id")
                if wid is not None and int(wid) not in ways_by_id:
                    ways_by_id[int(wid)] = el
    return nodes, list(ways_by_id.values())


def build_pavement_index(
    pavement_features: list[dict],
    bbox: tuple[float, float, float, float] = UNIFIED_SERVICE_BBOX,
) -> SpatialIndex:
    idx = SpatialIndex(cell=0.002)
    min_lat, min_lon, max_lat, max_lon = bbox
    region_box = box(min_lon - 0.01, min_lat - 0.01, max_lon + 0.01, max_lat + 0.01)
    for feat in pavement_features:
        geom = feat.get("geometry")
        if not geom:
            continue
        props = feat.get("properties") or {}
        pave_kind = str(props.get("pave_kind") or "corridor")
        if pave_kind == "corridor_unpaved":
            continue
        shp = shape(geom)
        if not shp.intersects(region_box):
            continue
        idx.add(shp, {"pave_kind": pave_kind})
    return idx


def build_bike_lane_index(
    stress_paths: str | list[str],
    *,
    osm_nodes: dict[int, tuple[float, float]] | None = None,
    osm_ways: list[dict] | None = None,
    offstreet_paths: list[str] | None = None,
) -> tuple[SpatialIndex, SpatialIndex]:
    """Build (onroad_bike_idx, corridor_discovery_idx) across all cached GIS & OSM bike layers.

    ``onroad_bike_idx`` holds GIS/OSM on-road bike lanes & protected bikeways (used for
    protected-corner qualification). ``corridor_discovery_idx`` additionally includes
    OSM cycleways and paved regional off-street bikeways (e.g. US 36 Bikeway, Broomfield Trail)
    so major trail-arterial intersections are discovered too.
    """
    if isinstance(stress_paths, str):
        stress_paths = [stress_paths]

    onroad_idx = SpatialIndex(cell=0.002)
    discovery_idx = SpatialIndex(cell=0.002)

    for stress_path in stress_paths:
        if not os.path.isfile(stress_path):
            continue
        with open(stress_path, "r", encoding="utf-8") as handle:
            feats = json.load(handle).get("features", [])
        for feat in feats:
            geom = feat.get("geometry")
            if not geom:
                continue
            props = feat.get("properties") or {}
            ftype = str(props.get("FACILITYTYPE") or "")
            low = ftype.lower()
            if not any(tok in low for tok in ("bike lane", "protected", "separated", "contra")):
                continue
            shp = shape(geom)
            meta = {
                "street": str(props.get("STREETNAME") or props.get("NAME") or ""),
                "facility": ftype,
                "protected": ("protected" in low or "separated" in low),
            }
            onroad_idx.add(shp, meta)
            discovery_idx.add(shp, meta)

    if osm_nodes and osm_ways:
        for el in osm_ways:
            tags = el.get("tags") or {}
            hw = str(tags.get("highway") or "").strip().lower()
            is_cycleway = (hw == "cycleway")
            is_lane = False
            is_prot = False
            if not is_cycleway and hw in _ARTERIAL_HIGHWAYS:
                for key in ("cycleway", "cycleway:left", "cycleway:right", "cycleway:both"):
                    val = str(tags.get(key) or "").strip().lower()
                    if val in _OSM_BIKE_LANE_VALUES:
                        is_lane = True
                        if val in ("track", "opposite_track"):
                            is_prot = True
            if not (is_cycleway or is_lane):
                continue
            pts = [(osm_nodes[n][1], osm_nodes[n][0]) for n in (el.get("nodes") or ()) if n in osm_nodes]
            if len(pts) < 2:
                continue
            ls = LineString(pts)
            meta = {
                "street": str(tags.get("name") or ""),
                "facility": "osm_cycleway" if is_cycleway else "osm_bike_lane",
                "protected": is_prot,
            }
            discovery_idx.add(ls, meta)
            if is_lane:
                onroad_idx.add(ls, meta)

    for off_path in (offstreet_paths or ()):
        if not os.path.isfile(off_path):
            continue
        with open(off_path, "r", encoding="utf-8") as handle:
            feats = json.load(handle).get("features", [])
        for feat in feats:
            geom = feat.get("geometry")
            if not geom:
                continue
            props = feat.get("properties") or {}
            desc = " ".join(
                str(props.get(k) or "")
                for k in ("FACILITYTYPE", "TRAILTYPE", "SURFACE", "SOURCE_CLASS")
            ).lower()
            if any(bad in desc for bad in ("soft", "dirt", "gravel", "natural", "unpaved", "crusher", "singletrack")):
                continue
            shp = shape(geom)
            discovery_idx.add(shp, {
                "street": str(props.get("NAME") or props.get("TRAILNAME") or ""),
                "facility": "offstreet_paved_path",
                "protected": False,
            })

    return onroad_idx, discovery_idx


def build_osm_crosswalk_index(osm_markings: list[dict]) -> SpatialIndex:
    idx = SpatialIndex(cell=0.002)
    for feat in osm_markings:
        props = feat.get("properties") or {}
        if props.get("mark_kind") != "crosswalk":
            continue
        geom = feat.get("geometry")
        if not geom or geom.get("type") != "LineString":
            continue
        idx.add(shape(geom), props)
    return idx


def build_osm_oneway_index(
    osm_nodes: dict[int, tuple[float, float]],
    osm_ways: list[dict],
) -> SpatialIndex:
    """Index OSM car roadways with explicit oneway direction (ENU unit vector) for stop-bar checks."""
    idx = SpatialIndex(cell=0.002)
    car_hw = _ARTERIAL_HIGHWAYS | {"residential", "living_street", "primary_link", "secondary_link", "tertiary_link"}
    for el in osm_ways:
        tags = el.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        if hw not in car_hw:
            continue
        ow_raw = str(tags.get("oneway") or "").strip().lower()
        is_oneway = ow_raw in ("yes", "1", "true", "-1")
        nids = [int(n) for n in (el.get("nodes") or ()) if int(n) in osm_nodes]
        if len(nids) < 2:
            continue
        if ow_raw == "-1":
            nids = list(reversed(nids))
        for n0, n1 in zip(nids, nids[1:]):
            lat0, lon0 = osm_nodes[n0]
            lat1, lon1 = osm_nodes[n1]
            mx = 111320.0 * math.cos(math.radians(0.5 * (lat0 + lat1)))
            my = 110540.0
            dx = (lon1 - lon0) * mx
            dy = (lat1 - lat0) * my
            L = math.hypot(dx, dy)
            if L < 1.0:
                continue
            idx.add(
                LineString([(lon0, lat0), (lon1, lat1)]),
                {"oneway": is_oneway, "ux": dx / L, "uy": dy / L},
            )
    return idx


def discover_front_range_bike_intersections(
    osm_nodes: dict[int, tuple[float, float]],
    osm_ways: list[dict],
    discovery_bike_idx: SpatialIndex,
    onroad_bike_idx: SpatialIndex,
    pave_idx: SpatialIndex,
    *,
    bbox: tuple[float, float, float, float] = UNIFIED_SERVICE_BBOX,
) -> list[dict]:
    """Find and cluster real arterial/collector intersections touching Front Range bike corridors."""
    min_lat, min_lon, max_lat, max_lon = bbox
    node_streets: dict[int, set[str]] = defaultdict(set)
    node_hw_rank: dict[int, int] = defaultdict(lambda: 99)
    hw_ranks = {"trunk": 1, "primary": 2, "secondary": 3, "tertiary": 4, "unclassified": 5}

    for el in osm_ways:
        tags = el.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        is_bike_residential = (
            hw == "residential"
            and (
                str(tags.get("bicycle") or "").strip().lower() == "designated"
                or bool(tags.get("cycleway") or tags.get("cycleway:left") or tags.get("cycleway:right") or tags.get("cycleway:both"))
                or bool(tags.get("bike_route_network"))
            )
        )
        if hw not in _ARTERIAL_HIGHWAYS and not is_bike_residential:
            continue
        name = str(tags.get("name") or "").strip()
        if not name:
            continue
        r = hw_ranks.get(hw, 6 if is_bike_residential else 5)
        for nid in el.get("nodes") or ():
            nid_i = int(nid)
            pt = osm_nodes.get(nid_i)
            if pt is not None and min_lat <= pt[0] <= max_lat and min_lon <= pt[1] <= max_lon:
                node_streets[nid_i].add(name)
                if r < node_hw_rank[nid_i]:
                    node_hw_rank[nid_i] = r

    # Raw candidate nodes where >= 2 distinct base-named streets meet (residential bike routes
    # only qualify when crossing a real trunk/primary/secondary/tertiary arterial, rank <= 4).
    raw_pts: list[dict] = []
    for nid, streets in node_streets.items():
        if node_hw_rank[nid] > 5:
            continue
        base_names = {_normalize_street_base(s) for s in streets}
        if len(base_names) < 2:
            continue
        lat, lon = osm_nodes[nid]
        # Must touch a bike lane/protected bikeway/paved trail within ~35 m AND DRCOG pavement
        d_deg = 0.00035
        if not discovery_bike_idx.query_bbox(lon - d_deg, lat - d_deg, lon + d_deg, lat + d_deg):
            continue
        if not pave_idx.query_bbox(lon - d_deg, lat - d_deg, lon + d_deg, lat + d_deg):
            continue
        raw_pts.append({
            "lat": lat,
            "lon": lon,
            "streets": streets,
            "hw_rank": node_hw_rank[nid],
        })

    # Cluster nearby nodes (<= 32 m) using a spatial grid (O(N)) to collapse divided-boulevard
    # 4-node boxes to 1 center without quadratic blowup across Denver Metro.
    used = [False] * len(raw_pts)
    clusters: list[dict] = []
    mx = 111320.0 * math.cos(math.radians(39.85))
    my = 110540.0
    cluster_cell = 0.00045  # ~40-50 m (> 32 m threshold)
    pt_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx_p, p in enumerate(raw_pts):
        gx = int(math.floor(p["lon"] / cluster_cell))
        gy = int(math.floor(p["lat"] / cluster_cell))
        pt_grid[(gx, gy)].append(idx_p)

    for i, pi in enumerate(raw_pts):
        if used[i]:
            continue
        used[i] = True
        grp = [pi]
        streets_all = set(pi["streets"])
        queue = [pi]
        while queue:
            cur = queue.pop()
            cgx = int(math.floor(cur["lon"] / cluster_cell))
            cgy = int(math.floor(cur["lat"] / cluster_cell))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in pt_grid.get((cgx + dx, cgy + dy), ()):
                        if used[j]:
                            continue
                        pj = raw_pts[j]
                        if math.hypot((pj["lon"] - cur["lon"]) * mx, (pj["lat"] - cur["lat"]) * my) <= 32.0:
                            used[j] = True
                            grp.append(pj)
                            streets_all.update(pj["streets"])
                            queue.append(pj)

        c_lat = sum(g["lat"] for g in grp) / len(grp)
        c_lon = sum(g["lon"] for g in grp) / len(grp)
        # Pick representative street names with distinct normalized base names
        sorted_st = sorted(streets_all)
        distinct_st: list[str] = []
        seen_bases: set[str] = set()
        for st in sorted_st:
            b = _normalize_street_base(st)
            if b not in seen_bases:
                seen_bases.add(b)
                distinct_st.append(st)
        if len(distinct_st) < 2:
            continue
        name = " & ".join(distinct_st[:2])
        best_hw = min(g["hw_rank"] for g in grp)
        prio_hits = sum(1 for st in distinct_st if st.lower() in PRIORITY_CORRIDORS or _normalize_street_base(st) in PRIORITY_CORRIDORS)
        prio_idx = min(
            (
                PRIORITY_CORRIDORS.index(st.lower())
                if st.lower() in PRIORITY_CORRIDORS
                else PRIORITY_CORRIDORS.index(_normalize_street_base(st))
                for st in distinct_st
                if st.lower() in PRIORITY_CORRIDORS or _normalize_street_base(st) in PRIORITY_CORRIDORS
            ),
            default=99,
        )
        near_bikes = onroad_bike_idx.query_bbox(c_lon - 0.0004, c_lat - 0.00035, c_lon + 0.0004, c_lat + 0.00035)
        has_prot = any(p["protected"] for _, p in near_bikes)
        area = classify_area(c_lat, c_lon)

        clusters.append({
            "slug": _slugify(name),
            "name": name,
            "area": area,
            "lat": round(c_lat, 6),
            "lon": round(c_lon, 6),
            "streets": distinct_st,
            "has_protected": has_prot,
            "sort_key": (
                0 if has_prot and prio_hits >= 2 else (1 if prio_hits >= 2 else (2 if has_prot else 3)),
                prio_idx,
                best_hw,
                area,
                name,
            ),
        })

    clusters.sort(key=lambda c: c["sort_key"])
    # Ensure unique slugs
    seen_slugs: dict[str, int] = defaultdict(int)
    for c in clusters:
        s = c["slug"]
        seen_slugs[s] += 1
        if seen_slugs[s] > 1:
            c["slug"] = f"{s}_{seen_slugs[s]}"
        c.pop("sort_key", None)
    return clusters


# Backward-compatible alias
discover_boulder_bike_intersections = discover_front_range_bike_intersections


# --- Pluggable aerial orthophoto providers ---

_DRAPP2022_INDEX_LOCK = threading.Lock()
_DRAPP2022_TILE_INDEX_BY_KEY: dict[tuple[str, str], list[tuple[tuple[float, float, float, float], str]]] = {}


def _drapp2022_bbox_key(bbox: tuple[float, float, float, float] = UNIFIED_SERVICE_BBOX) -> str:
    raw = ",".join(f"{float(v):.6f}" for v in bbox)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]


def _load_drapp2022_tile_index(
    cache_dir: str,
    bbox: tuple[float, float, float, float] = UNIFIED_SERVICE_BBOX,
) -> list[tuple[tuple[float, float, float, float], str]]:
    """Load/cache the Colorado OIT DRAPP 2022 GeoTIFF tile footprint index keyed by service bbox."""
    bbox_key = _drapp2022_bbox_key(bbox)
    mem_key = (os.path.abspath(cache_dir), bbox_key)
    cached = _DRAPP2022_TILE_INDEX_BY_KEY.get(mem_key)
    if cached is not None:
        return cached
    with _DRAPP2022_INDEX_LOCK:
        cached = _DRAPP2022_TILE_INDEX_BY_KEY.get(mem_key)
        if cached is not None:
            return cached
        os.makedirs(cache_dir, exist_ok=True)
        idx_path = os.path.join(cache_dir, f"drapp2022_tile_index_{bbox_key}.json")
        if os.path.isfile(idx_path):
            with open(idx_path, "r", encoding="utf-8") as handle:
                raw_tiles = json.load(handle)
        else:
            min_lat, min_lon, max_lat, max_lon = bbox
            raw_tiles = []
            offset = 0
            page_size = 1000
            while True:
                params = urllib.parse.urlencode({
                    "geometry": f"{min_lon},{min_lat},{max_lon},{max_lat}",
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                    "outFields": "tile,path",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "resultOffset": str(offset),
                    "resultRecordCount": str(page_size),
                    "f": "json",
                })
                req = urllib.request.Request(
                    f"{OIT_DRAPP2022_INDEX_QUERY_URL}?{params}",
                    headers={"User-Agent": "ColoradoBikeMapBatchExtractor/1.0"},
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if "error" in data:
                    raise RuntimeError(f"OIT DRAPP2022 tile index query error: {data['error']}")
                feats = data.get("features") or []
                for feat in feats:
                    attrs = feat.get("attributes") or {}
                    path_url = str(attrs.get("path") or "").strip()
                    rings = (feat.get("geometry") or {}).get("rings") or []
                    if not path_url or not rings:
                        continue
                    xs = [float(pt[0]) for ring in rings for pt in ring]
                    ys = [float(pt[1]) for ring in rings for pt in ring]
                    raw_tiles.append({
                        "bbox": [min(xs), min(ys), max(xs), max(ys)],
                        "path": path_url,
                    })
                if not data.get("exceededTransferLimit") or not feats:
                    break
                offset += len(feats)
            if not raw_tiles:
                raise RuntimeError("OIT DRAPP2022 tile index query returned 0 tiles")
            tmp_path = idx_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(raw_tiles, handle, separators=(",", ":"))
            os.replace(tmp_path, idx_path)
        tiles_parsed = [(tuple(t["bbox"]), t["path"]) for t in raw_tiles]
        _DRAPP2022_TILE_INDEX_BY_KEY[mem_key] = tiles_parsed
        return tiles_parsed


def _fetch_drapp2022_s3_crop(proj: CropProjection, cache_dir: str) -> Image.Image | None:
    """Crop & reproject 3-inch DRAPP 2022 GeoTIFF(s) from unsigned AWS Open Data S3 into EPSG:3857.

    Raises RuntimeError on missing optional dependencies (``rasterio``/``pyproj``) or transient
    S3/GDAL read failures so callers treat them as retryable rather than caching ``.blank``.
    Returns ``None`` only when the tile index genuinely has no coverage or clean reads are blank.
    """
    try:
        import rasterio
        from rasterio.warp import Resampling, reproject
        from pyproj import Transformer
    except ImportError as exc:
        raise RuntimeError(
            "drapp_2022_3in_s3 provider requires optional packages 'rasterio' and 'pyproj'"
        ) from exc

    tiles = _load_drapp2022_tile_index(cache_dir)
    matching_urls = [
        url for (minx, miny, maxx, maxy), url in tiles
        if not (maxx < proj.min_lon or minx > proj.max_lon or maxy < proj.min_lat or miny > proj.max_lat)
    ]
    if not matching_urls:
        return None

    dst = np.zeros((3, proj.img_size, proj.img_size), dtype=np.uint8)
    filled = np.zeros((proj.img_size, proj.img_size), dtype=np.bool_)
    dst_transform = rasterio.transform.from_bounds(
        proj.min_x, proj.min_y, proj.max_x, proj.max_y, proj.img_size, proj.img_size
    )
    read_errors: list[str] = []

    with rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        AWS_NO_SIGN_REQUEST="YES",
        CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
    ):
        for tif_url in matching_urls:
            try:
                with rasterio.open(tif_url) as src:
                    tr = Transformer.from_crs("EPSG:3857", src.crs, always_xy=True)
                    xs, ys = tr.transform(
                        [proj.min_x, proj.max_x, proj.min_x, proj.max_x],
                        [proj.min_y, proj.min_y, proj.max_y, proj.max_y],
                    )
                    win = rasterio.windows.from_bounds(
                        min(xs) - 10.0, min(ys) - 10.0, max(xs) + 10.0, max(ys) + 10.0, src.transform
                    )
                    win = win.round_offsets().round_lengths().intersection(
                        rasterio.windows.Window(0, 0, src.width, src.height)
                    )
                    if win.width < 16 or win.height < 16:
                        continue
                    data = src.read([1, 2, 3], window=win)
                    part = np.zeros_like(dst)
                    reproject(
                        source=data,
                        destination=part,
                        src_transform=src.window_transform(win),
                        src_crs=src.crs,
                        dst_transform=dst_transform,
                        dst_crs="EPSG:3857",
                        resampling=Resampling.bilinear,
                    )
                    valid = (part[0] > 0) | (part[1] > 0) | (part[2] > 0)
                    write_mask = valid & (~filled)
                    if np.any(write_mask):
                        dst[:, write_mask] = part[:, write_mask]
                        filled |= write_mask
            except Exception as exc:
                read_errors.append(f"{tif_url}: {exc}")
                continue

    if float(filled.mean()) < 0.80:
        if read_errors:
            raise RuntimeError(f"Transient DRAPP2022 S3 read failure(s): {'; '.join(read_errors)}")
        return None
    rgb = np.transpose(dst, (1, 2, 0))
    if float(rgb.std()) < 8.0:
        return None
    return Image.fromarray(rgb, mode="RGB")


def _fetch_arcgis_export_crop(
    base_url: str,
    proj: CropProjection,
    timeout: int = 25,
) -> Image.Image | None:
    url = (
        f"{base_url}"
        f"?bbox={proj.bbox_3857_str()}&bboxSR=3857&imageSR=3857"
        f"&size={proj.img_size},{proj.img_size}&format=png&f=image"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMapBatchExtractor/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    img = Image.open(io.BytesIO(data)).convert("RGB")
    arr = np.array(img)
    if float(arr.std()) < 8.0:
        return None
    return img


def fetch_or_load_cached_aerial(
    slug: str,
    proj: CropProjection,
    cache_dir: str,
    providers: tuple[str, ...] = DEFAULT_PROVIDERS,
) -> tuple[Image.Image | None, str | None]:
    """Fetch a 768x768 0.10 m/px aerial crop through the pluggable imagery-provider chain.

    Returns ``(image, aerial_source)`` or ``(None, None)`` when no configured provider covers
    the intersection with valid non-blank imagery.
    """
    os.makedirs(cache_dir, exist_ok=True)
    lat, lon = proj.center_lat, proj.center_lon
    coord_key = f"{lat:.5f}_{lon:.5f}".replace("-", "m").replace(".", "p")

    for provider in providers:
        # Fast spatial pre-filter to avoid useless HTTP calls outside known service extents
        if provider == "boulder_2024_3in" and not _in_bbox(lat, lon, BOULDER_2024_SERVER_BBOX):
            continue
        if provider == "drcog_2024_3in" and not _in_bbox(lat, lon, DRCOG_2024_SERVER_BBOX):
            continue

        # Key cache files by coordinates + provider so same-named intersections in different towns
        # can never collide; only reuse legacy Boulder {slug}.png inside BOULDER_AERIAL_BBOX.
        legacy_path = (
            os.path.join(cache_dir, f"{slug}.png")
            if (provider == "boulder_2024_3in" and _in_bbox(lat, lon, BOULDER_AERIAL_BBOX))
            else None
        )
        prov_path = os.path.join(cache_dir, f"{slug}__{coord_key}__{provider}.png")
        blank_suffix = f"{provider}_{_drapp2022_bbox_key()}" if provider == "drapp_2022_3in_s3" else provider
        blank_path = os.path.join(cache_dir, f"{slug}__{coord_key}__{blank_suffix}.blank")

        if os.path.isfile(blank_path):
            continue

        cached_path = prov_path if os.path.isfile(prov_path) else (
            legacy_path if (legacy_path and os.path.isfile(legacy_path)) else None
        )
        if cached_path:
            try:
                img = Image.open(cached_path).convert("RGB")
                if float(np.array(img).std()) >= 8.0:
                    return img, provider
                # Mark cached blank PNG so we skip it cleanly next time
                open(blank_path, "wb").close()
                continue
            except Exception:
                pass

        # Fetch live from provider
        img: Image.Image | None = None
        try:
            if provider == "boulder_2024_3in":
                img = _fetch_arcgis_export_crop(BOULDER_AERIAL_EXPORT_URL, proj)
            elif provider == "drcog_2024_3in":
                img = _fetch_arcgis_export_crop(DRCOG_2024_IMAGESERVER_EXPORT_URL, proj)
            elif provider == "drapp_2022_3in_s3":
                img = _fetch_drapp2022_s3_crop(proj, cache_dir)
            else:
                raise ValueError(f"Unknown aerial imagery provider: {provider}")
        except Exception:
            # Transient error or unavailable optional dependency: never write a blank sentinel
            continue

        if img is None:
            open(blank_path, "wb").close()
            continue

        img.save(prov_path, format="PNG")
        return img, provider

    return None, None


def rasterize_crop_pavement(
    pave_idx: SpatialIndex,
    proj: CropProjection,
) -> tuple[np.ndarray, np.ndarray, Polygon | None, Polygon | None, list[dict]]:
    clip_box = box(proj.min_lon - 0.0002, proj.min_lat - 0.0002, proj.max_lon + 0.0002, proj.max_lat + 0.0002)
    hits = pave_idx.query_bbox(proj.min_lon - 0.0002, proj.min_lat - 0.0002, proj.max_lon + 0.0002, proj.max_lat + 0.0002)
    corridor_img = Image.new("L", (proj.img_size, proj.img_size), 0)
    median_img = Image.new("L", (proj.img_size, proj.img_size), 0)
    draw_corr = ImageDraw.Draw(corridor_img)
    draw_med = ImageDraw.Draw(median_img)
    corr_polys_px = []
    med_polys_px = []
    local_polys: list[dict] = []

    for shp, payload in hits:
        pave_kind = payload["pave_kind"]
        clipped = shp.intersection(clip_box)
        if clipped.is_empty:
            continue
        geoms = [clipped] if clipped.geom_type == "Polygon" else (
            [g for g in clipped.geoms if g.geom_type == "Polygon"]
            if clipped.geom_type in ("MultiPolygon", "GeometryCollection")
            else []
        )
        for pg in geoms:
            if pg.is_empty:
                continue
            ext = [proj.lonlat_to_px(lon, lat) for lon, lat in pg.exterior.coords]
            holes = [
                [proj.lonlat_to_px(lon, lat) for lon, lat in ring.coords]
                for ring in pg.interiors
            ]
            target_draw = draw_med if pave_kind in ("median", "median_green", "island") else draw_corr
            target_draw.polygon(ext, fill=255)
            for h in holes:
                target_draw.polygon(h, fill=0)
            px_pg = Polygon(ext, holes)
            if not px_pg.is_valid:
                px_pg = px_pg.buffer(0)
            if not px_pg.is_empty:
                if pave_kind in ("median", "median_green", "island"):
                    med_polys_px.append(px_pg)
                else:
                    corr_polys_px.append(px_pg)
            local_polys.append({
                "kind": pave_kind,
                "ext": [round(v, 1) for pt in ext for v in pt],
                "holes": [[round(v, 1) for pt in h for v in pt] for h in holes],
            })

    corr_mask = np.array(corridor_img) > 0
    med_mask = np.array(median_img) > 0
    pavement_mask = binary_dilate(corr_mask, 6) & (~med_mask)
    apron_mask = binary_dilate(corr_mask, 32) & (~med_mask)
    corr_u = unary_union(corr_polys_px) if corr_polys_px else None
    med_u = unary_union(med_polys_px) if med_polys_px else None
    return pavement_mask, apron_mask, corr_u, med_u, local_polys


def _clip_ray_px(
    mx: float,
    my: float,
    ux: float,
    uy: float,
    corridor_u,
    inset_px: float = 8.0,
    max_half_px: float = 175.0,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    if corridor_u is None:
        return None
    ray = LineString([
        (mx - max_half_px * ux, my - max_half_px * uy),
        (mx + max_half_px * ux, my + max_half_px * uy),
    ])
    inter = ray.intersection(corridor_u.buffer(1.5))
    if inter.is_empty:
        return None
    segs = [inter] if inter.geom_type == "LineString" else (
        [g for g in inter.geoms if g.geom_type == "LineString"]
        if inter.geom_type in ("MultiLineString", "GeometryCollection")
        else []
    )
    if not segs:
        return None
    mp = Point(mx, my)
    best = min(segs, key=lambda s: s.distance(mp))
    if best.distance(mp) > 35.0 or best.length < 30.0:
        return None
    c0, c1 = best.coords[0], best.coords[-1]
    if (c1[0] - c0[0]) * ux + (c1[1] - c0[1]) * uy < 0:
        c0, c1 = c1, c0
    L = math.hypot(c1[0] - c0[0], c1[1] - c0[1])
    if L <= 2.0 * inset_px + 15.0:
        return (c0, c1)
    dx, dy = (c1[0] - c0[0]) / L, (c1[1] - c0[1]) / L
    return (
        (c0[0] + dx * inset_px, c0[1] + dy * inset_px),
        (c1[0] - dx * inset_px, c1[1] - dy * inset_px),
    )


def _extract_linestrings_geom(geom) -> list[LineString]:
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "LineString":
        return [geom] if len(geom.coords) >= 2 else []
    if geom.geom_type in ("MultiLineString", "GeometryCollection"):
        return [g for g in geom.geoms if g.geom_type == "LineString" and len(g.coords) >= 2]
    return []


def _split_line_by_median(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    median_u,
    min_seg_px: float = 18.0,
) -> list[list[list[float]]]:
    cw_line = LineString([(x0, y0), (x1, y1)])
    if median_u is not None and cw_line.intersects(median_u):
        diff = cw_line.difference(median_u.buffer(4.0))
        parts = _extract_linestrings_geom(diff)
        segs = [
            [[round(s.coords[0][0], 1), round(s.coords[0][1], 1)],
             [round(s.coords[-1][0], 1), round(s.coords[-1][1], 1)]]
            for s in parts if s.length >= min_seg_px
        ]
        if segs:
            return segs
    return [[[round(x0, 1), round(y0, 1)], [round(x1, 1), round(y1, 1)]]]


def _clip_crosswalk_ray_bounded(
    mx: float,
    my: float,
    ux: float,
    uy: float,
    t_det_min: float,
    t_det_max: float,
    corridor_u,
    median_u,
    osm_cws_px: list[list[list[float]]],
    bar_candidates_px: list[dict],
    mean_bar_ang: float | None,
    m_per_px: float,
    inset_px: float = 8.0,
) -> tuple[tuple[float, float], tuple[float, float], list[list[list[float]]]] | None:
    """Clip a detected crosswalk ray to DRCOG curbs with bounded extension & median bridging.

    Unlike an unbounded ±25 m ray shoot, this:
      1) Only starts from pavement intervals that actually overlap the observed zebra bars,
      2) Bridges across a narrow raised center median (<= 6.5 m) ONLY when white bar
         candidates or a collinear OSM crosswalk confirm the far carriageway (preserving
         divided-boulevard crossings while never shooting across slip-lane corner islands),
      3) Clamps runaway empty tails (> 10.5 m past the outermost observed bar without OSM
         confirmation) so skewed/curved crosswalks never slash through an open intersection.
    """
    if corridor_u is None:
        return None
    ang = math.atan2(uy, ux) % math.pi

    # Find matching collinear OSM crosswalk span (if any) to validate long car-occluded spans
    osm_t_lo: float | None = None
    osm_t_hi: float | None = None
    for opts in osm_cws_px:
        if len(opts) < 2:
            continue
        o_ang = math.atan2(opts[-1][1] - opts[0][1], opts[-1][0] - opts[0][0]) % math.pi
        if angle_diff_rad(ang, o_ang) > math.radians(22.0):
            continue
        omx = 0.5 * (opts[0][0] + opts[-1][0])
        omy = 0.5 * (opts[0][1] + opts[-1][1])
        perp_m = abs((omx - mx) * (-uy) + (omy - my) * ux) * m_per_px
        if perp_m > 3.5:
            continue
        ots = [(p[0] - mx) * ux + (p[1] - my) * uy for p in opts]
        o_lo, o_hi = min(ots), max(ots)
        # Must overlap or sit near the detected bar span (within 10 m)
        if o_hi < t_det_min - 100.0 or o_lo > t_det_max + 100.0:
            continue
        osm_t_lo = o_lo if osm_t_lo is None else min(osm_t_lo, o_lo)
        osm_t_hi = o_hi if osm_t_hi is None else max(osm_t_hi, o_hi)

    ray_lo = min(t_det_min - 135.0, (osm_t_lo - 25.0) if osm_t_lo is not None else (t_det_min - 135.0))
    ray_hi = max(t_det_max + 135.0, (osm_t_hi + 25.0) if osm_t_hi is not None else (t_det_max + 135.0))
    ray = LineString([
        (mx + ray_lo * ux, my + ray_lo * uy),
        (mx + ray_hi * ux, my + ray_hi * uy),
    ])
    inter = ray.intersection(corridor_u.buffer(1.5))
    segs = _extract_linestrings_geom(inter)
    if not segs:
        return None

    intervals: list[tuple[float, float]] = []
    for s in segs:
        c0, c1 = s.coords[0], s.coords[-1]
        a = (c0[0] - mx) * ux + (c0[1] - my) * uy
        b = (c1[0] - mx) * ux + (c1[1] - my) * uy
        if a > b:
            a, b = b, a
        if b - a >= 18.0:
            intervals.append((a, b))
    if not intervals:
        return None
    intervals.sort()

    # Keep intervals overlapping the observed bar span
    kept_idx: set[int] = set()
    for idx_iv, (a, b) in enumerate(intervals):
        if b >= t_det_min - 12.0 and a <= t_det_max + 12.0:
            kept_idx.add(idx_iv)
    if not kept_idx:
        # Fallback: nearest interval within 3.0 m of detected bar span
        best_i = min(
            range(len(intervals)),
            key=lambda k: max(0.0, intervals[k][0] - t_det_max, t_det_min - intervals[k][1]),
        )
        gap_near = max(0.0, intervals[best_i][0] - t_det_max, t_det_min - intervals[best_i][1])
        if gap_near > 30.0:
            return None
        kept_idx.add(best_i)

    def _has_far_evidence(iv_a: float, iv_b: float) -> bool:
        if osm_t_lo is not None and osm_t_hi is not None:
            overlap = min(iv_b, osm_t_hi) - max(iv_a, osm_t_lo)
            if overlap >= 20.0:
                return True
        if bar_candidates_px and mean_bar_ang is not None:
            for bc in bar_candidates_px:
                if angle_diff_rad(bc["angle"], mean_bar_ang) > math.radians(18.0):
                    continue
                perp_m = abs((bc["cx"] - mx) * (-uy) + (bc["cy"] - my) * ux) * m_per_px
                if perp_m > 2.4:
                    continue
                tb = (bc["cx"] - mx) * ux + (bc["cy"] - my) * uy
                if iv_a - 10.0 <= tb <= iv_b + 10.0:
                    return True
        return False

    # Bridge across narrow raised center medians (<= 6.5 m) when far carriageway has evidence
    changed = True
    while changed:
        changed = False
        cur_lo = min(intervals[k][0] for k in kept_idx)
        cur_hi = max(intervals[k][1] for k in kept_idx)
        for idx_iv, (a, b) in enumerate(intervals):
            if idx_iv in kept_idx:
                continue
            if b <= cur_lo:
                gap_px = cur_lo - b
                gap_line = LineString([(mx + b * ux, my + b * uy), (mx + cur_lo * ux, my + cur_lo * uy)])
            elif a >= cur_hi:
                gap_px = a - cur_hi
                gap_line = LineString([(mx + cur_hi * ux, my + cur_hi * uy), (mx + a * ux, my + a * uy)])
            else:
                kept_idx.add(idx_iv)
                changed = True
                continue
            gap_m = gap_px * m_per_px
            if gap_m <= 6.5 and (max(cur_hi, b) - min(cur_lo, a)) * m_per_px <= 38.0:
                is_median_gap = (median_u is not None and gap_line.intersects(median_u.buffer(3.0))) or gap_m <= 2.5
                if is_median_gap and _has_far_evidence(a, b):
                    kept_idx.add(idx_iv)
                    changed = True

    selected = [intervals[k] for k in sorted(kept_idx)]
    cur_lo = selected[0][0]
    cur_hi = selected[-1][1]

    # Guard against runaway empty tails shooting past a curb corner into open intersection / cross-street.
    # Allow up to 10.5 m unverified curb completion (covers 2-3 stopped cars/trucks), or further when
    # corroborated by a collinear OSM crosswalk or across-median bar evidence.
    eff_det_lo = t_det_min
    eff_det_hi = t_det_max
    if bar_candidates_px and mean_bar_ang is not None:
        for bc in bar_candidates_px:
            if angle_diff_rad(bc["angle"], mean_bar_ang) <= math.radians(18.0):
                if abs((bc["cx"] - mx) * (-uy) + (bc["cy"] - my) * ux) * m_per_px <= 2.4:
                    tb = (bc["cx"] - mx) * ux + (bc["cy"] - my) * uy
                    if cur_lo - 10.0 <= tb <= cur_hi + 10.0:
                        eff_det_lo = min(eff_det_lo, tb - 6.0)
                        eff_det_hi = max(eff_det_hi, tb + 6.0)

    max_ext_lo_m = 10.5
    max_ext_hi_m = 10.5
    if osm_t_lo is not None:
        max_ext_lo_m = max(max_ext_lo_m, (eff_det_lo - osm_t_lo) * m_per_px + 2.0)
    if osm_t_hi is not None:
        max_ext_hi_m = max(max_ext_hi_m, (osm_t_hi - eff_det_hi) * m_per_px + 2.0)

    clamp_lo = cur_lo
    clamp_hi = cur_hi
    clipped_lo_at_curb = True
    clipped_hi_at_curb = True
    if (eff_det_lo - cur_lo) * m_per_px > max_ext_lo_m:
        # Ray missed curb corner and shot into open intersection: stop cleanly just past real bars!
        clamp_lo = eff_det_lo - 12.0
        clipped_lo_at_curb = False
    if (cur_hi - eff_det_hi) * m_per_px > max_ext_hi_m:
        clamp_hi = eff_det_hi + 12.0
        clipped_hi_at_curb = False

    if clamp_hi - clamp_lo < 22.0:
        return None

    # Build final clipped segments across the kept pavement intervals, applying curb inset at curbs only
    final_segs: list[list[list[float]]] = []
    for iv_idx, (a, b) in enumerate(selected):
        sa = max(a, clamp_lo)
        sb = min(b, clamp_hi)
        if sb - sa < 18.0:
            continue
        in_a = inset_px if (iv_idx > 0 or (clipped_lo_at_curb and abs(sa - a) < 1.0)) else 0.0
        in_b = inset_px if (iv_idx < len(selected) - 1 or (clipped_hi_at_curb and abs(sb - b) < 1.0)) else 0.0
        if sb - sa > in_a + in_b + 15.0:
            sa += in_a
            sb -= in_b
        xa, ya = mx + sa * ux, my + sa * uy
        xb, yb = mx + sb * ux, my + sb * uy
        final_segs.extend(_split_line_by_median(xa, ya, xb, yb, median_u, min_seg_px=18.0))

    if not final_segs:
        return None
    p0 = (final_segs[0][0][0], final_segs[0][0][1])
    p1 = (final_segs[-1][-1][0], final_segs[-1][-1][1])
    if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) * m_per_px < 2.2:
        return None
    return p0, p1, final_segs


def _clip_osm_crosswalk_bounded(
    pts: list[list[float]],
    corridor_u,
    median_u,
    m_per_px: float,
    pad_px: float = 25.0,
    inset_px: float = 7.0,
) -> tuple[tuple[float, float], tuple[float, float], list[list[list[float]]]] | None:
    """Clip an OSM fallback crosswalk to DRCOG curbs without shooting past its real endpoints."""
    if corridor_u is None or len(pts) < 2:
        return None
    dx = pts[-1][0] - pts[0][0]
    dy = pts[-1][1] - pts[0][1]
    L = math.hypot(dx, dy)
    if L < 22.0:
        return None
    ux, uy = dx / L, dy / L
    mx, my = 0.5 * (pts[0][0] + pts[-1][0]), 0.5 * (pts[0][1] + pts[-1][1])
    half = 0.5 * L
    ray = LineString([
        (mx - (half + pad_px) * ux, my - (half + pad_px) * uy),
        (mx + (half + pad_px) * ux, my + (half + pad_px) * uy),
    ])
    segs = _extract_linestrings_geom(ray.intersection(corridor_u.buffer(1.5)))
    if not segs:
        return None
    intervals: list[tuple[float, float]] = []
    for s in segs:
        c0, c1 = s.coords[0], s.coords[-1]
        a = (c0[0] - mx) * ux + (c0[1] - my) * uy
        b = (c1[0] - mx) * ux + (c1[1] - my) * uy
        if a > b:
            a, b = b, a
        # Only keep pavement segments that actually overlap the OSM crosswalk span!
        if b >= -half + 5.0 and a <= half - 5.0 and (b - a) >= 18.0:
            intervals.append((max(a, -half - pad_px), min(b, half + pad_px)))
    if not intervals:
        return None
    intervals.sort()
    final_segs: list[list[list[float]]] = []
    for a, b in intervals:
        sa, sb = a, b
        if sb - sa > 2.0 * inset_px + 15.0:
            sa += inset_px
            sb -= inset_px
        xa, ya = mx + sa * ux, my + sa * uy
        xb, yb = mx + sb * ux, my + sb * uy
        final_segs.extend(_split_line_by_median(xa, ya, xb, yb, median_u, min_seg_px=18.0))
    if not final_segs:
        return None
    p0 = (final_segs[0][0][0], final_segs[0][0][1])
    p1 = (final_segs[-1][-1][0], final_segs[-1][-1][1])
    if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) * m_per_px > 42.0:
        return None
    return p0, p1, final_segs


def _trim_cw_segs_to_interval(cw: dict, new_lo: float, new_hi: float, m_per_px: float) -> bool:
    """Trim a crosswalk dict's endpoints & median-split segments to [new_lo, new_hi] along (ux, uy)."""
    if new_hi - new_lo < 22.0:
        return False
    ux, uy = cw["ux"], cw["uy"]
    ox, oy = cw["origin_px"]
    clipped_segs: list[list[list[float]]] = []
    for seg in cw["segs_px"]:
        a = (seg[0][0] - ox) * ux + (seg[0][1] - oy) * uy
        b = (seg[-1][0] - ox) * ux + (seg[-1][1] - oy) * uy
        if a > b:
            a, b = b, a
        sa = max(a, new_lo)
        sb = min(b, new_hi)
        if sb - sa >= 18.0:
            clipped_segs.append([
                [round(ox + sa * ux, 1), round(oy + sa * uy, 1)],
                [round(ox + sb * ux, 1), round(oy + sb * uy, 1)],
            ])
    if not clipped_segs:
        return False
    p0 = clipped_segs[0][0]
    p1 = clipped_segs[-1][-1]
    cw["p0_px"] = list(p0)
    cw["p1_px"] = list(p1)
    cw["mid_px"] = [round(0.5 * (p0[0] + p1[0]), 1), round(0.5 * (p0[1] + p1[1]), 1)]
    cw["length_m"] = round(math.hypot(p1[0] - p0[0], p1[1] - p0[1]) * m_per_px, 1)
    cw["segs_px"] = clipped_segs
    cw["span_lo"] = (p0[0] - ox) * ux + (p0[1] - oy) * uy
    cw["span_hi"] = (p1[0] - ox) * ux + (p1[1] - oy) * uy
    if cw["span_lo"] > cw["span_hi"]:
        cw["span_lo"], cw["span_hi"] = cw["span_hi"], cw["span_lo"]
    return cw["length_m"] >= 2.2


def _sanitize_intersection_crosswalks(
    merged_cws: list[dict],
    img_c: float,
    m_per_px: float,
) -> list[dict]:
    """Deduplicate parallel overlaps, drop through-center phantoms, and de-cross transverse crosswalks."""
    if not merged_cws:
        return []

    # 1. Deduplicate nearly-parallel overlapping crosswalks, keeping strongest CV evidence first
    ordered = sorted(
        merged_cws,
        key=lambda cw: (
            1 if cw.get("source") == "aerial_completed" else 0,
            cw.get("bars", 0),
            cw.get("det_len_m", 0.0),
            cw.get("length_m", 0.0),
        ),
        reverse=True,
    )
    kept: list[dict] = []
    for cw in ordered:
        dup = False
        ux, uy = cw["ux"], cw["uy"]
        ox, oy = cw["origin_px"]
        lo_a, hi_a = cw["span_lo"], cw["span_hi"]
        for prev in kept:
            if angle_diff_rad(cw["angle"], prev["angle"]) > math.radians(22.0):
                continue
            perp_m = abs((prev["mid_px"][0] - cw["mid_px"][0]) * (-uy) + (prev["mid_px"][1] - cw["mid_px"][1]) * ux) * m_per_px
            if perp_m >= 4.5:
                continue
            pb0 = (prev["p0_px"][0] - ox) * ux + (prev["p0_px"][1] - oy) * uy
            pb1 = (prev["p1_px"][0] - ox) * ux + (prev["p1_px"][1] - oy) * uy
            lo_b, hi_b = min(pb0, pb1), max(pb0, pb1)
            if min(hi_a, hi_b) - max(lo_a, lo_b) > -20.0:
                dup = True
                break
        if not dup:
            kept.append(cw)

    # 2. Drop phantom diagonals slashing straight through the intersection center across >= 2 other crosswalks
    if len(kept) >= 3:
        center_pt = Point(img_c, img_c)
        filtered: list[dict] = []
        for idx_a, ca in enumerate(kept):
            la = LineString([ca["p0_px"], ca["p1_px"]])
            d_center_m = la.distance(center_pt) * m_per_px
            if d_center_m < 4.0 and ca["length_m"] > 14.0:
                deep_hits = 0
                for idx_b, cb in enumerate(kept):
                    if idx_b == idx_a:
                        continue
                    lb = LineString([cb["p0_px"], cb["p1_px"]])
                    inter = la.intersection(lb)
                    if inter.geom_type == "Point":
                        da = min(inter.distance(Point(ca["p0_px"])), inter.distance(Point(ca["p1_px"]))) * m_per_px
                        db = min(inter.distance(Point(cb["p0_px"])), inter.distance(Point(cb["p1_px"]))) * m_per_px
                        if max(da, db) > 2.5:
                            deep_hits += 1
                if deep_hits >= 2:
                    continue
            filtered.append(ca)
        kept = filtered

    # 3. De-cross transverse crosswalks & trim corner tip overlaps cleanly
    alive = [True] * len(kept)
    for _pass in range(2):
        for i in range(len(kept)):
            if not alive[i]:
                continue
            for j in range(i + 1, len(kept)):
                if not alive[j]:
                    continue
                ca, cb = kept[i], kept[j]
                if angle_diff_rad(ca["angle"], cb["angle"]) < math.radians(20.0):
                    continue
                # Solve line-line intersection in pixel coordinates
                a_ox, a_oy = ca["origin_px"]
                b_ox, b_oy = cb["origin_px"]
                aux, auy = ca["ux"], ca["uy"]
                bux, buy = cb["ux"], cb["uy"]
                denom = aux * buy - auy * bux
                if abs(denom) < 1e-4:
                    continue
                rx, ry = b_ox - a_ox, b_oy - a_oy
                ta = (rx * buy - ry * bux) / denom
                tb = (rx * auy - ry * aux) / denom
                # Check if intersection falls inside (or within bar half-width of) BOTH crosswalk spans
                pad_a = 0.5 * cb["bar_depth_m"] / m_per_px + 2.0
                pad_b = 0.5 * ca["bar_depth_m"] / m_per_px + 2.0
                in_a = (ca["span_lo"] - pad_a) <= ta <= (ca["span_hi"] + pad_a)
                in_b = (cb["span_lo"] - pad_b) <= tb <= (cb["span_hi"] + pad_b)
                if not (in_a and in_b):
                    continue

                # Determine whether intersection sits in an extrapolated tail vs observed bar core
                a_in_tail = ta < ca["det_lo"] - 5.0 or ta > ca["det_hi"] + 5.0
                b_in_tail = tb < cb["det_lo"] - 5.0 or tb > cb["det_hi"] + 5.0
                a_end_dist = min(abs(ta - ca["span_lo"]), abs(ca["span_hi"] - ta)) * m_per_px
                b_end_dist = min(abs(tb - cb["span_lo"]), abs(cb["span_hi"] - tb)) * m_per_px

                # Pick which crosswalk to trim: prefer trimming an extrapolated tail, else shorter corner tip
                trim_a = False
                trim_b = False
                if a_in_tail and not b_in_tail:
                    trim_a = True
                elif b_in_tail and not a_in_tail:
                    trim_b = True
                elif a_end_dist <= b_end_dist and a_end_dist <= 6.5:
                    trim_a = True
                elif b_end_dist <= 6.5:
                    trim_b = True
                elif a_in_tail and b_in_tail:
                    if ca["bars"] <= cb["bars"]:
                        trim_a = True
                    else:
                        trim_b = True
                else:
                    # Deep conflict between two detections: trim lower-evidence one on the side farther from its bars
                    if ca["bars"] < cb["bars"]:
                        trim_a = True
                    else:
                        trim_b = True

                def _apply_trim(cw_t: dict, t_hit: float, other_cw: dict) -> bool:
                    # Keep the side of t_hit that holds the detected bars (or longer span)
                    det_mid = 0.5 * (cw_t["det_lo"] + cw_t["det_hi"])
                    # Account for acute crossing angle so zebra bar corners don't clip into each other
                    sin_th = max(0.35, abs(aux * buy - auy * bux))
                    margin_px = (0.5 * other_cw["bar_depth_m"] / m_per_px + 6.0) / sin_th
                    margin_px = min(margin_px, 42.0)
                    if t_hit <= det_mid:
                        return _trim_cw_segs_to_interval(cw_t, max(cw_t["span_lo"], t_hit + margin_px), cw_t["span_hi"], m_per_px)
                    return _trim_cw_segs_to_interval(cw_t, cw_t["span_lo"], min(cw_t["span_hi"], t_hit - margin_px), m_per_px)

                if trim_a:
                    if not _apply_trim(ca, ta, cb):
                        alive[i] = False
                elif trim_b:
                    if not _apply_trim(cb, tb, ca):
                        alive[j] = False

    return [cw for cw, ok in zip(kept, alive) if ok]


def _line_px_to_lonlat(pts_px: list[list[float]], proj: CropProjection) -> list[list[float]]:
    out = []
    for x, y in pts_px:
        lon, lat = proj.px_to_lonlat(x, y)
        out.append([round(lon, 6), round(lat, 6)])
    return out


def _poly_px_to_lonlat(ring_px: list[list[float]], proj: CropProjection) -> list[list[float]]:
    coords = _line_px_to_lonlat(ring_px, proj)
    if coords and coords[0] != coords[-1]:
        coords.append(list(coords[0]))
    return coords


def extract_intersection_geojson(
    inter: dict,
    pave_idx: SpatialIndex,
    bike_idx: SpatialIndex,
    osm_cw_idx: SpatialIndex,
    cache_dir: str,
    *,
    osm_oneway_idx: SpatialIndex | None = None,
    providers: tuple[str, ...] = DEFAULT_PROVIDERS,
    qc_out_dir: str | None = None,
) -> dict | None:
    """Extract parametric aerial-guided WGS84 GeoJSON features for a single Front Range intersection."""
    slug = inter["slug"]
    proj = CropProjection(inter["lat"], inter["lon"], ground_size_m=76.8, img_size=768)
    aerial_img, aerial_source = fetch_or_load_cached_aerial(slug, proj, cache_dir, providers=providers)
    if aerial_img is None or aerial_source is None:
        return None
    rgb = np.array(aerial_img)

    pavement_mask, apron_mask, corridor_u, median_u, local_polys = rasterize_crop_pavement(pave_idx, proj)
    if corridor_u is None or float(pavement_mask.mean()) < 0.08:
        return None

    green_res = extract_green_bike_features(
        rgb,
        pavement_mask,
        apron_mask,
        proj.m_per_px,
        strict_green=(aerial_source != "boulder_2024_3in"),
    )
    white_res = extract_white_markings(rgb, pavement_mask, green_res["green_pixel_mask"], proj.m_per_px)

    # Evidence gate: require real aerial markings (either >=2 crosswalks OR >=1 green bike feature)
    raw_cw_count = len(white_res["crosswalks"])
    raw_green_count = len(green_res["bike_crossings"]) + len(green_res["bike_boxes"])
    if raw_cw_count < 2 and raw_green_count < 1:
        return None

    img_size = proj.img_size
    img_c = img_size * 0.5
    m_per_px = proj.m_per_px

    # Local bike lines in pixel coords
    clip_box = box(proj.min_lon - 0.0002, proj.min_lat - 0.0002, proj.max_lon + 0.0002, proj.max_lat + 0.0002)
    bike_lines: list[dict] = []
    for shp, payload in bike_idx.query_bbox(proj.min_lon - 0.0002, proj.min_lat - 0.0002, proj.max_lon + 0.0002, proj.max_lat + 0.0002):
        clipped = shp.intersection(clip_box)
        lines = [clipped] if clipped.geom_type == "LineString" else (
            [g for g in clipped.geoms if g.geom_type == "LineString"]
            if clipped.geom_type in ("MultiLineString", "GeometryCollection")
            else []
        )
        for ls in lines:
            if len(ls.coords) < 2:
                continue
            pts = [proj.lonlat_to_px(lon, lat) for lon, lat in ls.coords]
            dx, dy = pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]
            if math.hypot(dx, dy) < 10.0:
                continue
            bike_lines.append({
                "protected": payload["protected"],
                "angle": math.atan2(dy, dx) % math.pi,
                "line": LineString(pts),
            })

    # Local OSM crosswalks for car-occluded leg fallback
    osm_cws_px: list[list[list[float]]] = []
    for shp, _p in osm_cw_idx.query_bbox(proj.min_lon, proj.min_lat, proj.max_lon, proj.max_lat):
        clipped = shp.intersection(clip_box)
        if clipped.geom_type == "LineString" and len(clipped.coords) >= 2:
            osm_cws_px.append([[round(x, 1), round(y, 1)] for lon, lat in clipped.coords for x, y in [proj.lonlat_to_px(lon, lat)]])

    # --- 1. Curb-to-curb crosswalk completion ---
    raw_cws = list(white_res["crosswalks"])
    bar_cands_px = list(white_res.get("bar_candidates_px") or ())
    used_cw = [False] * len(raw_cws)
    merged_cws: list[dict] = []

    for i in range(len(raw_cws)):
        if used_cw[i]:
            continue
        used_cw[i] = True
        ci = raw_cws[i]
        ang = ci["cross_angle"]
        ux, uy = math.cos(ang), math.sin(ang)
        pts = [ci["p0_px"], ci["p1_px"]]
        centroids: list[list[float]] = list(ci.get("bar_centroids_px") or [ci["p0_px"], ci["p1_px"]])
        bar_angs: list[float] = [ci["bar_angle"]] if "bar_angle" in ci else []
        depths = [ci["bar_depth_m"]]
        bars = ci["bar_count"]
        mi_x, mi_y = 0.5 * (ci["p0_px"][0] + ci["p1_px"][0]), 0.5 * (ci["p0_px"][1] + ci["p1_px"][1])
        ti_vals = [(p[0] - mi_x) * ux + (p[1] - mi_y) * uy for p in (ci["p0_px"], ci["p1_px"])]
        ti_lo, ti_hi = min(ti_vals), max(ti_vals)

        for j in range(i + 1, len(raw_cws)):
            if used_cw[j]:
                continue
            cj = raw_cws[j]
            if angle_diff_rad(ang, cj["cross_angle"]) > math.radians(18.0):
                continue
            mj_x, mj_y = 0.5 * (cj["p0_px"][0] + cj["p1_px"][0]), 0.5 * (cj["p0_px"][1] + cj["p1_px"][1])
            perp_m = abs((mj_x - mi_x) * (-uy) + (mj_y - mi_y) * ux) * m_per_px
            if perp_m > 2.6:
                continue
            # Both endpoints of cj must lie near ci's line so angled fragments don't get merged
            ep_perp_max = max(
                abs((p[0] - mi_x) * (-uy) + (p[1] - mi_y) * ux) * m_per_px
                for p in (cj["p0_px"], cj["p1_px"])
            )
            if ep_perp_max > 3.5:
                continue
            tj_vals = [(p[0] - mi_x) * ux + (p[1] - mi_y) * uy for p in (cj["p0_px"], cj["p1_px"])]
            tj_lo, tj_hi = min(tj_vals), max(tj_vals)
            # Longitudinal gap guard: bridge a center median / 2-3 occluded lanes (<= 16 m),
            # NEVER merge opposite-corner slip-lane crosswalks 35-50 m apart!
            gap_m = max(0.0, tj_lo - ti_hi, ti_lo - tj_hi) * m_per_px
            comb_span_m = (max(ti_hi, tj_hi) - min(ti_lo, tj_lo)) * m_per_px
            if gap_m > 16.0 or comb_span_m > 38.0:
                continue
            if gap_m > 7.5:
                gap_t = 0.5 * (ti_hi + tj_lo) if tj_lo > ti_hi else 0.5 * (tj_hi + ti_lo)
                gx, gy = mi_x + gap_t * ux, mi_y + gap_t * uy
                if math.hypot(gx - img_c, gy - img_c) * m_per_px < 5.0:
                    continue
            used_cw[j] = True
            pts.extend([cj["p0_px"], cj["p1_px"]])
            centroids.extend(cj.get("bar_centroids_px") or [cj["p0_px"], cj["p1_px"]])
            if "bar_angle" in cj:
                bar_angs.append(cj["bar_angle"])
            depths.append(cj["bar_depth_m"])
            bars += cj["bar_count"]
            ti_lo = min(ti_lo, tj_lo)
            ti_hi = max(ti_hi, tj_hi)

        mean_bar_ang: float | None = None
        if bar_angs:
            s2_b = sum(math.sin(2.0 * a) for a in bar_angs)
            c2_b = sum(math.cos(2.0 * a) for a in bar_angs)
            mean_bar_ang = (0.5 * math.atan2(s2_b, c2_b)) % math.pi

        # Pick up 1-2 orphan white crosswalk bars across a center median (e.g. Folsom & Walnut
        # east carriageway where 2 bars survived pavement masking) so PCA spans both carriageways!
        mx = sum(p[0] for p in centroids) / len(centroids)
        my = sum(p[1] for p in centroids) / len(centroids)
        t_c_vals = [(p[0] - mx) * ux + (p[1] - my) * uy for p in centroids]
        t_c_lo, t_c_hi = min(t_c_vals), max(t_c_vals)
        if bar_cands_px and mean_bar_ang is not None:
            perp_tol_m = 2.4 if bars <= 4 else 1.8
            for bc in bar_cands_px:
                if angle_diff_rad(bc["angle"], mean_bar_ang) > math.radians(16.0):
                    continue
                perp_m = abs((bc["cx"] - mx) * (-uy) + (bc["cy"] - my) * ux) * m_per_px
                if perp_m > perp_tol_m:
                    continue
                tb = (bc["cx"] - mx) * ux + (bc["cy"] - my) * uy
                if t_c_lo - 5.0 <= tb <= t_c_hi + 5.0:
                    continue
                gap_b_m = max(0.0, tb - t_c_hi, t_c_lo - tb) * m_per_px
                if gap_b_m > 12.0:
                    continue
                if gap_b_m > 5.5:
                    g_t = 0.5 * (t_c_hi + tb) if tb > t_c_hi else 0.5 * (t_c_lo + tb)
                    if math.hypot(mx + g_t * ux - img_c, my + g_t * uy - img_c) * m_per_px < 5.0:
                        continue
                centroids.append([bc["cx"], bc["cy"]])
                pts.append([bc["cx"], bc["cy"]])

        # Refit true crosswalk axis via exact 2D PCA over all merged bar centroids
        mx = sum(p[0] for p in centroids) / len(centroids)
        my = sum(p[1] for p in centroids) / len(centroids)
        if len(centroids) >= 3:
            sxx = sum((p[0] - mx) ** 2 for p in centroids)
            sxy = sum((p[0] - mx) * (p[1] - my) for p in centroids)
            syy = sum((p[1] - my) ** 2 for p in centroids)
            pca_ang = (0.5 * math.atan2(2.0 * sxy, sxx - syy)) % math.pi
            if mean_bar_ang is None or angle_diff_rad(pca_ang, (mean_bar_ang + math.pi * 0.5) % math.pi) <= math.radians(38.0):
                ang = pca_ang
                ux, uy = math.cos(ang), math.sin(ang)

        if math.hypot(mx - img_c, my - img_c) * m_per_px > 26.5:
            continue

        ts_det = [(p[0] - mx) * ux + (p[1] - my) * uy for p in pts]
        t_det_min, t_det_max = min(ts_det), max(ts_det)
        det_len_m = (t_det_max - t_det_min) * m_per_px

        clipped = _clip_crosswalk_ray_bounded(
            mx, my, ux, uy, t_det_min, t_det_max,
            corridor_u, median_u, osm_cws_px, bar_cands_px, mean_bar_ang, m_per_px,
            inset_px=8.0,
        )
        if clipped is None:
            continue
        (x0, y0), (x1, y1), segs_px = clipped

        nx, ny = -uy, ux
        mid_x, mid_y = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        if (mid_x - img_c) * nx + (mid_y - img_c) * ny < 0:
            nx, ny = -nx, -ny

        s0 = (x0 - mx) * ux + (y0 - my) * uy
        s1 = (x1 - mx) * ux + (y1 - my) * uy
        span_lo, span_hi = (s0, s1) if s0 <= s1 else (s1, s0)

        merged_cws.append({
            "p0_px": [round(x0, 1), round(y0, 1)],
            "p1_px": [round(x1, 1), round(y1, 1)],
            "mid_px": [round(mid_x, 1), round(mid_y, 1)],
            "origin_px": [mx, my],
            "ux": ux,
            "uy": uy,
            "nx": nx,
            "ny": ny,
            "angle": ang,
            "span_lo": span_lo,
            "span_hi": span_hi,
            "det_lo": t_det_min,
            "det_hi": t_det_max,
            "det_len_m": round(det_len_m, 1),
            "bar_depth_m": round(max(2.2, min(3.1, float(np.median(depths)))), 2),
            "length_m": round(math.hypot(x1 - x0, y1 - y0) * m_per_px, 1),
            "segs_px": segs_px,
            "bars": bars,
            "source": "aerial_completed",
        })

    # OSM fallback for car-occluded legs (2-3 aerial legs) OR brick/stamped-crosswalk intersections
    # that have strong aerial green bike-crossride markings (e.g. 13th St & Canyon Blvd).
    has_green_crossings = bool(green_res.get("bike_crossings"))
    if (2 <= len(merged_cws) <= 3) or (len(merged_cws) < 2 and has_green_crossings and len(osm_cws_px) >= 2):
        for pts in osm_cws_px:
            if len(merged_cws) >= 4:
                break
            mx = 0.5 * (pts[0][0] + pts[-1][0])
            my = 0.5 * (pts[0][1] + pts[-1][1])
            mid_d_m = math.hypot(mx - img_c, my - img_c) * m_per_px
            if mid_d_m > 24.0:
                continue
            ang = math.atan2(pts[-1][1] - pts[0][1], pts[-1][0] - pts[0][0]) % math.pi
            osm_ls = LineString(pts)
            # Never synthesize a phantom OSM fallback crosswalk slicing through the dead center
            # of an intersection (e.g. diagonal OSM footway shortcut at 17th & Arapahoe).
            if len(merged_cws) >= 2 and osm_ls.distance(Point(img_c, img_c)) * m_per_px < 5.5:
                continue
            ux, uy = math.cos(ang), math.sin(ang)
            already = any(
                angle_diff_rad(ang, cw["angle"]) <= math.radians(26.0)
                and osm_ls.distance(LineString([cw["p0_px"], cw["p1_px"]])) * m_per_px < 6.5
                for cw in merged_cws
            )
            if already:
                continue
            clipped = _clip_osm_crosswalk_bounded(pts, corridor_u, median_u, m_per_px, pad_px=25.0, inset_px=7.0)
            if clipped is None:
                continue
            (x0, y0), (x1, y1), segs_px = clipped
            nx, ny = -uy, ux
            mid_x, mid_y = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
            if (mid_x - img_c) * nx + (mid_y - img_c) * ny < 0:
                nx, ny = -nx, -ny
            s0 = (x0 - mx) * ux + (y0 - my) * uy
            s1 = (x1 - mx) * ux + (y1 - my) * uy
            span_lo, span_hi = (s0, s1) if s0 <= s1 else (s1, s0)
            merged_cws.append({
                "p0_px": [round(x0, 1), round(y0, 1)],
                "p1_px": [round(x1, 1), round(y1, 1)],
                "mid_px": [round(mid_x, 1), round(mid_y, 1)],
                "origin_px": [mx, my],
                "ux": ux,
                "uy": uy,
                "nx": nx,
                "ny": ny,
                "angle": ang,
                "span_lo": span_lo,
                "span_hi": span_hi,
                "det_lo": span_lo,
                "det_hi": span_hi,
                "det_len_m": round(math.hypot(x1 - x0, y1 - y0) * m_per_px, 1),
                "bar_depth_m": 2.5,
                "length_m": round(math.hypot(x1 - x0, y1 - y0) * m_per_px, 1),
                "segs_px": segs_px,
                "bars": 0,
                "source": "osm_curb_snapped",
            })

    merged_cws = _sanitize_intersection_crosswalks(merged_cws, img_c, m_per_px)
    if not merged_cws:
        return None

    # --- 2. Classify aerial green patches: Dutch Corner Sweeps vs True In-Road Advance Bike Boxes ---
    corner_sweeps: list[dict] = []
    approach_boxes: list[dict] = []
    for bb in green_res["bike_boxes"]:
        poly = Polygon(bb["poly_px"])
        if not poly.is_valid:
            poly = poly.buffer(0)
        area_m2 = poly.area * (m_per_px ** 2)
        if area_m2 < 4.0 or area_m2 > 36.0:
            continue
        in_frac = poly.intersection(corridor_u).area / max(1.0, poly.area)
        if in_frac < 0.55:
            c_pt = poly.centroid
            corner_sweeps.append({"cx_px": c_pt.x, "cy_px": c_pt.y, "poly": poly})
        elif area_m2 <= 28.0:
            # Strict in-road advance bike box guard: must sit immediately upstream (1-8m) of a crosswalk
            best_cw = min(
                merged_cws,
                key=lambda cw: math.hypot(bb["cx_px"] - cw["mid_px"][0], bb["cy_px"] - cw["mid_px"][1]),
            )
            ux, uy = best_cw["ux"], best_cw["uy"]
            nx, ny = best_cw["nx"], best_cw["ny"]
            signed_out_m = ((bb["cx_px"] - best_cw["mid_px"][0]) * nx + (bb["cy_px"] - best_cw["mid_px"][1]) * ny) * m_per_px
            if not (1.0 <= signed_out_m <= 8.5):
                continue
            pts = bb["poly_px"]
            us = [(p[0] - best_cw["mid_px"][0]) * ux + (p[1] - best_cw["mid_px"][1]) * uy for p in pts]
            u_min, u_max = min(us), max(us)
            if (u_max - u_min) * m_per_px < 3.2:
                mid_u = 0.5 * (u_min + u_max)
                u_min, u_max = mid_u - 17.0, mid_u + 17.0
            d0 = (best_cw["bar_depth_m"] * 0.5 + 0.9) / m_per_px
            d1 = d0 + 4.2 / m_per_px
            rect = [
                [round(best_cw["mid_px"][0] + u_min * ux + d0 * nx, 1), round(best_cw["mid_px"][1] + u_min * uy + d0 * ny, 1)],
                [round(best_cw["mid_px"][0] + u_max * ux + d0 * nx, 1), round(best_cw["mid_px"][1] + u_max * uy + d0 * ny, 1)],
                [round(best_cw["mid_px"][0] + u_max * ux + d1 * nx, 1), round(best_cw["mid_px"][1] + u_max * uy + d1 * ny, 1)],
                [round(best_cw["mid_px"][0] + u_min * ux + d1 * nx, 1), round(best_cw["mid_px"][1] + u_min * uy + d1 * ny, 1)],
            ]
            rpoly = Polygon(rect)
            if median_u is not None and rpoly.intersects(median_u):
                rpoly = rpoly.difference(median_u.buffer(2.0))
                if rpoly.geom_type != "Polygon" or rpoly.area * (m_per_px ** 2) < 4.0:
                    continue
                rect = [[round(x, 1), round(y, 1)] for x, y in rpoly.exterior.coords[:-1]]
            rc = rpoly.centroid
            # Travel bearing pointing toward crosswalk (-nx, -ny)
            bearing_deg = (math.degrees(math.atan2(-nx, ny)) + 360.0) % 360.0
            approach_boxes.append({
                "cx_px": round(rc.x, 1),
                "cy_px": round(rc.y, 1),
                "bearing_deg": round(bearing_deg, 1),
                "poly_px": rect,
                "cw_idx": merged_cws.index(best_cw),
                "depth_end_px": d1,
            })

    # --- 3. Full-span Intersection Bike Zebra Crossings vs Approach Merge Zones ---
    throat_bcs: list[dict] = []
    merge_zones: list[dict] = []
    crop_poly = box(4, 4, img_size - 4, img_size - 4)
    # Build convex intersection throat polygon from crosswalk endpoints so we know cleanly
    # whether an unmatched green dash run lies INSIDE the intersection vs on an approach leg.
    cw_hull_pts = [pt for cw in merged_cws for pt in (cw["p0_px"], cw["p1_px"])]
    cw_throat_hull = Polygon(cw_hull_pts).convex_hull if len(cw_hull_pts) >= 3 else None
    if cw_throat_hull is not None and not cw_throat_hull.is_valid:
        cw_throat_hull = cw_throat_hull.buffer(0)

    def _clip_bc_to_pavement(
        sx0: float,
        sy0: float,
        sx1: float,
        sy1: float,
        ref_x: float,
        ref_y: float,
    ) -> tuple[float, float, float, float] | None:
        bc_line = LineString([(sx0, sy0), (sx1, sy1)])
        clipped = bc_line.intersection(corridor_u.buffer(1.0).intersection(crop_poly))
        if median_u is not None and not clipped.is_empty and clipped.intersects(median_u):
            clipped = clipped.difference(median_u.buffer(2.0))
        segs = _extract_linestrings_geom(clipped)
        if not segs:
            return None
        best = min(segs, key=lambda s: s.distance(Point(ref_x, ref_y)))
        if best.length * m_per_px < 3.5:
            return None
        c0, c1 = best.coords[0], best.coords[-1]
        return float(c0[0]), float(c0[1]), float(c1[0]), float(c1[1])

    for bc in green_res["bike_crossings"]:
        p0, p1 = bc["p0_px"], bc["p1_px"]
        mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
        ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0]) % math.pi
        ux, uy = math.cos(ang), math.sin(ang)

        matched_cw = None
        best_perp = 999.0
        for cw in merged_cws:
            if angle_diff_rad(ang, cw["angle"]) <= math.radians(22.0):
                signed_out_m = ((mx - cw["mid_px"][0]) * cw["nx"] + (my - cw["mid_px"][1]) * cw["ny"]) * m_per_px
                along_m = abs((mx - cw["mid_px"][0]) * cw["ux"] + (my - cw["mid_px"][1]) * cw["uy"]) * m_per_px
                if -15.5 <= signed_out_m <= 1.5 and along_m <= 0.5 * cw["length_m"] + 3.5 and abs(signed_out_m) < best_perp:
                    best_perp = abs(signed_out_m)
                    matched_cw = cw

        if matched_cw is not None:
            cw_ang_diff = angle_diff_rad(ang, matched_cw["angle"])
            is_diagonal_cv = (
                int(bc.get("dash_count") or 0) >= 4
                and float(bc.get("length_m") or 0.0) >= 7.0
                and math.radians(6.0) <= cw_ang_diff <= math.radians(28.0)
            )
            if is_diagonal_cv:
                # Preserve true diagonal bike-crossing bearing (e.g. 13th & Spruce SB shifting
                # from interior bike lane back to west-of-median contraflow lane).
                c_ux, c_uy = ux, uy
                base_x, base_y = mx, my
                eff_ang = ang
            else:
                c_ux, c_uy = matched_cw["ux"], matched_cw["uy"]
                in_off_px = max(22.0, min(145.0, (mx - matched_cw["mid_px"][0]) * (-matched_cw["nx"]) + (my - matched_cw["mid_px"][1]) * (-matched_cw["ny"])))
                base_x = matched_cw["mid_px"][0] - matched_cw["nx"] * in_off_px
                base_y = matched_cw["mid_px"][1] - matched_cw["ny"] * in_off_px
                eff_ang = matched_cw["angle"]

            # Deduplicate parallel bike crossrides by lateral separation (< 2.5 m) rather than cw_ref
            # so dual parallel crossrides (e.g. contraflow SB + NB 13th & Spruce) are both preserved.
            if any(
                angle_diff_rad(math.atan2(c_uy, c_ux) % math.pi, math.atan2(t["uy"], t["ux"]) % math.pi) <= math.radians(26.0)
                and abs(
                    (base_x - 0.5 * (t["p0_px"][0] + t["p1_px"][0])) * (-c_uy)
                    + (base_y - 0.5 * (t["p0_px"][1] + t["p1_px"][1])) * c_ux
                ) * m_per_px < 2.5
                for t in throat_bcs
            ):
                continue

            if is_diagonal_cv:
                t0 = (p0[0] - base_x) * c_ux + (p0[1] - base_y) * c_uy
                t1 = (p1[0] - base_x) * c_ux + (p1[1] - base_y) * c_uy
            else:
                t0 = (matched_cw["p0_px"][0] - base_x) * c_ux + (matched_cw["p0_px"][1] - base_y) * c_uy
                t1 = (matched_cw["p1_px"][0] - base_x) * c_ux + (matched_cw["p1_px"][1] - base_y) * c_uy
            if t0 > t1:
                t0, t1 = t1, t0

            perp_ts: list[float] = []
            for ocw in merged_cws:
                if ocw is matched_cw:
                    continue
                if angle_diff_rad(eff_ang, ocw["angle"]) >= math.radians(50.0):
                    ou_x, ou_y = ocw["ux"], ocw["uy"]
                    det = c_ux * (-ou_y) - c_uy * (-ou_x)
                    if abs(det) > 1e-4:
                        t_hit = ((ocw["mid_px"][0] - base_x) * (-ou_y) - (ocw["mid_px"][1] - base_y) * (-ou_x)) / det
                        if abs(t_hit) < 260.0:
                            perp_ts.append(t_hit)
            if len(perp_ts) >= 2:
                p_lo, p_hi = min(perp_ts) + 18.5, max(perp_ts) - 18.5
                if p_hi - p_lo >= 75.0:
                    if is_diagonal_cv:
                        # Anchor diagonal crossing cleanly toward inner crosswalk edges without
                        # ever extrapolating > 4.5 m past observed green dashes (prevents dogleg
                        # bike crossrides like Folsom & Walnut from shooting over the curbs!).
                        t0 = max(t0 - 45.0, p_lo) if p_lo < t0 else min(t1 - 35.0, max(t0, p_lo))
                        t1 = min(t1 + 45.0, p_hi) if p_hi > t1 else max(t0 + 35.0, min(t1, p_hi))
                    else:
                        t0 = max(t0 - 15.0, p_lo)
                        t1 = min(t1 + 15.0, p_hi)

            sx0, sy0 = base_x + t0 * c_ux, base_y + t0 * c_uy
            sx1, sy1 = base_x + t1 * c_ux, base_y + t1 * c_uy
            clipped_bc = _clip_bc_to_pavement(sx0, sy0, sx1, sy1, mx, my)
            if clipped_bc is None:
                continue
            sx0, sy0, sx1, sy1 = clipped_bc
            throat_bcs.append({
                "p0_px": [round(sx0, 1), round(sy0, 1)],
                "p1_px": [round(sx1, 1), round(sy1, 1)],
                "ux": c_ux,
                "uy": c_uy,
                "width_m": 1.6,
                "length_m": round(math.hypot(sx1 - sx0, sy1 - sy0) * m_per_px, 1),
                "cw_ref": matched_cw,
            })
        else:
            # Distinguish interior angled/dogleg bike crossings (e.g. Folsom & Walnut, 13th & Alpine)
            # from true approach-leg car-bike merge zones OUTSIDE the intersection crosswalk hull!
            in_throat = (
                cw_throat_hull is not None
                and not cw_throat_hull.is_empty
                and cw_throat_hull.buffer(12.0).contains(Point(mx, my))
            ) or (math.hypot(mx - img_c, my - img_c) * m_per_px < 13.5)
            if in_throat:
                clipped_bc = _clip_bc_to_pavement(p0[0], p0[1], p1[0], p1[1], mx, my)
                if clipped_bc is not None:
                    sx0, sy0, sx1, sy1 = clipped_bc
                    throat_bcs.append({
                        "p0_px": [round(sx0, 1), round(sy0, 1)],
                        "p1_px": [round(sx1, 1), round(sy1, 1)],
                        "ux": ux,
                        "uy": uy,
                        "width_m": 1.6,
                        "length_m": round(math.hypot(sx1 - sx0, sy1 - sy0) * m_per_px, 1),
                        "cw_ref": None,
                    })
                continue

            # Approach-leg aerial green conflict dashes -> dashed green & white car-bike merge zone!
            out_dx, out_dy = ux, uy
            if (mx - img_c) * out_dx + (my - img_c) * out_dy < 0:
                out_dx, out_dy = -out_dx, -out_dy
            t_vals = [(p0[0] - mx) * out_dx + (p0[1] - my) * out_dy, (p1[0] - mx) * out_dx + (p1[1] - my) * out_dy]
            # Snap inner end cleanly behind nearest perpendicular crosswalk (so it never overlaps crosswalk bars!)
            t_in = min(t_vals) - 12.0
            t_out = max(t_vals) + 45.0
            raw_line = LineString([(mx + t_in * out_dx, my + t_in * out_dy), (mx + t_out * out_dx, my + t_out * out_dy)])
            clipped = raw_line.intersection(corridor_u.intersection(crop_poly))
            if cw_throat_hull is not None and not cw_throat_hull.is_empty:
                clipped = clipped.difference(cw_throat_hull.buffer(18.0))
            segs = _extract_linestrings_geom(clipped)
            if segs:
                best = min(segs, key=lambda s: s.distance(Point(mx, my)))
                if best.length * m_per_px >= 5.0:
                    c0, c1 = best.coords[0], best.coords[-1]
                    merge_zones.append({
                        "p0_px": [round(c0[0], 1), round(c0[1], 1)],
                        "p1_px": [round(c1[0], 1), round(c1[1], 1)],
                        "width_m": 1.6,
                    })

    # --- 4. Dutch Protected Corner Sweeps & Refuge Islands (only on Protected Bike Lane intersections) ---
    protected_corners: list[dict] = []
    has_protected = any(bl["protected"] for bl in bike_lines)
    if has_protected and len(corner_sweeps) >= 2 and len(throat_bcs) >= 2:
        for i in range(len(throat_bcs)):
            for j in range(i + 1, len(throat_bcs)):
                bi, bj = throat_bcs[i], throat_bcs[j]
                if angle_diff_rad(math.atan2(bi["uy"], bi["ux"]) % math.pi, math.atan2(bj["uy"], bj["ux"]) % math.pi) < math.radians(55.0):
                    continue
                best_pair = None
                best_d = 999.0
                for ei_idx, pi in enumerate([bi["p0_px"], bi["p1_px"]]):
                    for ej_idx, pj in enumerate([bj["p0_px"], bj["p1_px"]]):
                        d_m = math.hypot(pi[0] - pj[0], pi[1] - pj[1]) * m_per_px
                        if d_m < best_d:
                            best_d = d_m
                            best_pair = (pi, pj, ei_idx, ej_idx)
                if best_pair is None or best_d > 14.0:
                    continue
                pi, pj, ei_idx, ej_idx = best_pair
                mid_c = (0.5 * (pi[0] + pj[0]), 0.5 * (pi[1] + pj[1]))
                if not any(math.hypot(cs["cx_px"] - mid_c[0], cs["cy_px"] - mid_c[1]) * m_per_px < 10.0 for cs in corner_sweeps):
                    continue
                di = (-bi["ux"], -bi["uy"]) if ei_idx == 0 else (bi["ux"], bi["uy"])
                dj = (-bj["ux"], -bj["uy"]) if ej_idx == 0 else (bj["ux"], bj["uy"])
                det = di[0] * (-dj[1]) - di[1] * (-dj[0])
                if abs(det) < 1e-4:
                    continue
                t_val = ((pj[0] - pi[0]) * (-dj[1]) - (pj[1] - pi[1]) * (-dj[0])) / det
                apex_x, apex_y = pi[0] + t_val * di[0], pi[1] + t_val * di[1]
                curve_pts = []
                for k in range(9):
                    u = k / 8.0
                    om = 1.0 - u
                    curve_pts.append([
                        round(om * om * pi[0] + 2.0 * om * u * apex_x + u * u * pj[0], 1),
                        round(om * om * pi[1] + 2.0 * om * u * apex_y + u * u * pj[1], 1),
                    ])
                in_vx, in_vy = img_c - apex_x, img_c - apex_y
                in_len = max(1.0, math.hypot(in_vx, in_vy))
                in_ux, in_uy = in_vx / in_len, in_vy / in_len
                in_pt = (mid_c[0] + in_ux * 22.0, mid_c[1] + in_uy * 22.0)
                isl = Polygon([
                    (pi[0] + in_ux * 10.0, pi[1] + in_uy * 10.0),
                    (pj[0] + in_ux * 10.0, pj[1] + in_uy * 10.0),
                    in_pt,
                ]).buffer(8.0, join_style=1).simplify(1.5).difference(corridor_u.buffer(-16.0))
                isl_pts = [[round(x, 1), round(y, 1)] for x, y in isl.exterior.coords[:-1]] if (isl.geom_type == "Polygon" and not isl.is_empty) else []
                protected_corners.append({"curve_px": curve_pts, "island_px": isl_pts})

    # --- 5. Full-Lane Transverse Stop Bars ---
    param_stop_bars: list[dict] = []
    for idx_cw, cw in enumerate(merged_cws):
        ux, uy = cw["ux"], cw["uy"]
        nx, ny = cw["nx"], cw["ny"]
        rx_in, ry_in = ny, -nx
        r_ux, r_uy = (ux, uy) if (ux * rx_in + uy * ry_in >= 0) else (-ux, -uy)

        adv_box = next((ab for ab in approach_boxes if ab["cw_idx"] == idx_cw), None)
        setback_px: float | None = None
        if adv_box is not None:
            setback_px = adv_box["depth_end_px"] + 4.0
        else:
            cw_line = LineString([cw["p0_px"], cw["p1_px"]])
            best_sb_d: float | None = None
            for sb in white_res["stop_bars"]:
                sb_ang = math.atan2(sb["p1_px"][1] - sb["p0_px"][1], sb["p1_px"][0] - sb["p0_px"][0]) % math.pi
                if angle_diff_rad(sb_ang, cw["angle"]) > math.radians(22.0):
                    continue
                sbl = LineString([sb["p0_px"], sb["p1_px"]])
                d_px = cw_line.distance(sbl)
                if 14.0 <= d_px <= 70.0:
                    sb_mx = 0.5 * (sb["p0_px"][0] + sb["p1_px"][0])
                    sb_my = 0.5 * (sb["p0_px"][1] + sb["p1_px"][1])
                    if (sb_mx - cw["mid_px"][0]) * nx + (sb_my - cw["mid_px"][1]) * ny > 8.0:
                        if best_sb_d is None or d_px < best_sb_d:
                            best_sb_d = d_px
            setback_px = best_sb_d

        # Only emit a stop bar when aerial CV detected a real painted stop bar (or advance bike box)
        # on this leg — never fabricate one where only traffic-signal mast-arm poles exist.
        if setback_px is None:
            continue

        sb_mid_x = cw["mid_px"][0] + nx * setback_px
        sb_mid_y = cw["mid_px"][1] + ny * setback_px

        full_span = _clip_ray_px(sb_mid_x, sb_mid_y, r_ux, r_uy, corridor_u, inset_px=6.0, max_half_px=250.0)
        if full_span is None:
            continue
        (fx0, fy0), (fx1, fy1) = full_span

        # Check OSM one-way direction across the FULL width of this leg so we:
        #   1) NEVER fabricate a stop bar on an outgoing one-way leg,
        #   2) span full width on a true one-way approach, and
        #   3) on wide divided boulevards (separate inward & outward oneway=yes ways, e.g. 120th Ave),
        #      NEVER misclassify the entire boulevard as oneway_in — bound the stop bar to the
        #      incoming carriageway only!
        leg_oneway_mode = "twoway"
        divided_split_frac: float | None = None
        if osm_oneway_idx is not None:
            f0_lon, f0_lat = proj.px_to_lonlat(fx0, fy0)
            f1_lon, f1_lat = proj.px_to_lonlat(fx1, fy1)
            span_ll = LineString([(f0_lon, f0_lat), (f1_lon, f1_lat)])
            # Pixel (nx, ny) points outward from center; geographic ENU inward direction is (-nx, +ny)
            in_ex, in_ey = -nx, ny
            min_slon, min_slat, max_slon, max_slat = span_ll.bounds
            pad_deg = 0.00010
            saw_twoway = False
            saw_inward = False
            saw_outward = False
            inward_ts: list[float] = []
            outward_ts: list[float] = []
            span_px_len = max(1.0, math.hypot(fx1 - fx0, fy1 - fy0))
            for r_shp, r_meta in osm_oneway_idx.query_bbox(
                min_slon - pad_deg, min_slat - pad_deg, max_slon + pad_deg, max_slat + pad_deg
            ):
                if r_shp.distance(span_ll) * 100000.0 > 7.5:
                    continue
                dot_in = r_meta["ux"] * in_ex + r_meta["uy"] * in_ey
                if abs(dot_in) < 0.72:
                    continue
                # Project hit location onto full_span [0..1] (0 = left/outgoing curb, 1 = right/incoming curb)
                c_pt = r_shp.interpolate(r_shp.project(span_ll.centroid))
                c_px = proj.lonlat_to_px(c_pt.x, c_pt.y)
                frac = ((c_px[0] - fx0) * r_ux + (c_px[1] - fy0) * r_uy) / span_px_len
                if not r_meta["oneway"]:
                    saw_twoway = True
                elif dot_in > 0.0:
                    saw_inward = True
                    inward_ts.append(frac)
                else:
                    saw_outward = True
                    outward_ts.append(frac)
            if not saw_twoway and saw_outward and not saw_inward:
                continue  # Outgoing one-way leg: no stop bar!
            if not saw_twoway and saw_inward and not saw_outward:
                leg_oneway_mode = "oneway_in"
            elif saw_inward and saw_outward and inward_ts and outward_ts:
                # Divided boulevard: split stop bar cleanly between incoming and outgoing carriageways!
                in_f = min(inward_ts)
                out_f = max(outward_ts)
                if in_f > out_f:
                    divided_split_frac = max(0.25, min(0.75, 0.5 * (in_f + out_f)))

        if leg_oneway_mode == "oneway_in":
            sb_half = LineString([(fx0, fy0), (fx1, fy1)])
        else:
            split_f = divided_split_frac if divided_split_frac is not None else 0.5
            sx = fx0 + (fx1 - fx0) * split_f
            sy = fy0 + (fy1 - fy0) * split_f
            sb_half = LineString([(sx, sy), (fx1, fy1)])
        if median_u is not None and sb_half.intersects(median_u):
            diff = sb_half.difference(median_u.buffer(3.0))
            parts = [diff] if diff.geom_type == "LineString" else (
                [g for g in diff.geoms if g.geom_type == "LineString"]
                if diff.geom_type in ("MultiLineString", "GeometryCollection")
                else []
            )
            if parts:
                # On a median-divided leg (e.g. 13th St south of Spruce with contraflow bikeway on west),
                # pick the right-side (incoming car) carriageway part!
                sb_half = max(parts, key=lambda g: (
                    (0.5 * (g.coords[0][0] + g.coords[-1][0]) - sb_mid_x) * r_ux
                    + (0.5 * (g.coords[0][1] + g.coords[-1][1]) - sb_mid_y) * r_uy
                    if leg_oneway_mode == "oneway_in"
                    else g.length
                ))
        if sb_half.length * m_per_px >= 3.2:
            param_stop_bars.append({
                "p0_px": [round(sb_half.coords[0][0], 1), round(sb_half.coords[0][1], 1)],
                "p1_px": [round(sb_half.coords[-1][0], 1), round(sb_half.coords[-1][1], 1)],
                "width_m": 0.45,
            })

    # --- 6. Project all reconstructed markings to WGS84 GeoJSON ---
    features: list[dict] = []

    def _add_feat(mark_kind: str, geom: dict, **extra_props):
        props = {
            "mark_kind": mark_kind,
            "intersection_id": slug,
            "aerial_source": aerial_source,
        }
        props.update(extra_props)
        features.append({"type": "Feature", "properties": props, "geometry": geom})

    for cw in merged_cws:
        for seg in cw["segs_px"]:
            _add_feat(
                "crosswalk",
                {"type": "LineString", "coordinates": _line_px_to_lonlat(seg, proj)},
                width_m=cw["bar_depth_m"],
            )

    for bc in throat_bcs:
        _add_feat(
            "bike_crosswalk",
            {"type": "LineString", "coordinates": _line_px_to_lonlat([bc["p0_px"], bc["p1_px"]], proj)},
            width_m=bc["width_m"],
        )

    for mz in merge_zones:
        p0, p1 = mz["p0_px"], mz["p1_px"]
        _add_feat(
            "bike_merge_zone",
            {"type": "LineString", "coordinates": _line_px_to_lonlat([p0, p1], proj)},
            width_m=mz["width_m"],
        )
        # Emit flanking dashed white car-bike merge borders offset +/- 0.52 * width_m!
        dx, dy = p1[0] - p0[0], p1[1] - p0[1]
        L = math.hypot(dx, dy)
        if L > 10.0:
            nx_m, ny_m = -dy / L, dx / L
            off_px = (0.52 * mz["width_m"]) / m_per_px
            for side in (-1.0, 1.0):
                b0 = [p0[0] + side * nx_m * off_px, p0[1] + side * ny_m * off_px]
                b1 = [p1[0] + side * nx_m * off_px, p1[1] + side * ny_m * off_px]
                _add_feat(
                    "bike_merge_dash",
                    {"type": "LineString", "coordinates": _line_px_to_lonlat([b0, b1], proj)},
                    width_m=0.18,
                )

    for bb in approach_boxes:
        ring = _poly_px_to_lonlat(bb["poly_px"], proj)
        if len(ring) >= 4:
            _add_feat("bike_box", {"type": "Polygon", "coordinates": [ring]})
            lon_c, lat_c = proj.px_to_lonlat(bb["cx_px"], bb["cy_px"])
            _add_feat(
                "bike_box_icon",
                {"type": "Point", "coordinates": [round(lon_c, 6), round(lat_c, 6)]},
                bearing=bb["bearing_deg"],
            )

    for pc in protected_corners:
        if len(pc["curve_px"]) >= 2:
            _add_feat(
                "protected_corner_bikeway",
                {"type": "LineString", "coordinates": _line_px_to_lonlat(pc["curve_px"], proj)},
                width_m=1.85,
            )
        if len(pc["island_px"]) >= 3:
            ring = _poly_px_to_lonlat(pc["island_px"], proj)
            if len(ring) >= 4:
                _add_feat("protected_corner_island", {"type": "Polygon", "coordinates": [ring]})

    for sb in param_stop_bars:
        _add_feat(
            "stop_bar",
            {"type": "LineString", "coordinates": _line_px_to_lonlat([sb["p0_px"], sb["p1_px"]], proj)},
            width_m=sb["width_m"],
        )

    counts = {
        "crosswalk": len(merged_cws),
        "bike_crosswalk": len(throat_bcs),
        "bike_merge_zone": len(merge_zones),
        "bike_box": len(approach_boxes),
        "protected_corner": len(protected_corners),
        "stop_bar": len(param_stop_bars),
    }
    confidence = round(min(1.0, 0.35 + 0.12 * min(4, raw_cw_count) + 0.10 * min(4, len(throat_bcs) + len(approach_boxes))), 2)

    qc_card = None
    if qc_out_dir:
        os.makedirs(qc_out_dir, exist_ok=True)
        ov_path = os.path.join(qc_out_dir, f"{slug}_cv.png")
        render_cv_overlay_png(aerial_img, pavement_mask, green_res, white_res, ov_path)
        qc_card = {
            "slug": slug,
            "name": inter["name"],
            "area": inter.get("area", classify_area(inter["lat"], inter["lon"])),
            "aerial_source": aerial_source,
            "lat": inter["lat"],
            "lon": inter["lon"],
            "confidence": confidence,
            "counts": counts,
            "aerial_uri": image_to_data_uri(aerial_img, max_size=320, quality=76),
            "cv_uri": image_to_data_uri(Image.open(ov_path), max_size=320, quality=78),
            "pavement_polys": local_polys,
            "recon_px": {
                "crosswalks": [cw["segs_px"] for cw in merged_cws],
                "bike_crossings": [[bc["p0_px"], bc["p1_px"]] for bc in throat_bcs],
                "merge_zones": [[mz["p0_px"], mz["p1_px"]] for mz in merge_zones],
                "bike_boxes": [bb["poly_px"] for bb in approach_boxes],
                "protected_corners": protected_corners,
                "stop_bars": [[sb["p0_px"], sb["p1_px"]] for sb in param_stop_bars],
            },
        }

    return {
        "intersection": {
            "id": slug,
            "name": inter["name"],
            "area": inter.get("area", classify_area(inter["lat"], inter["lon"])),
            "aerial_source": aerial_source,
            "lat": inter["lat"],
            "lon": inter["lon"],
            "radius_m": 28.0,
            "confidence": confidence,
            "counts": counts,
        },
        "features": features,
        "qc_card": qc_card,
    }


def write_qc_html(qc_cards: list[dict], out_path: str) -> None:
    """Write a compact, T3-themed visual QC gallery for the extracted Boulder batch."""
    data_json = json.dumps(qc_cards, separators=(",", ":"))
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Boulder Aerial Batch Extraction QC</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0; background: transparent;
    color: var(--foreground, #e5e7eb);
    font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif);
    font-size: 12.5px; line-height: 1.4;
  }}
  .wrap {{ display: flex; flex-direction: column; gap: 10px; width: 100%; }}
  .stats {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); gap: 8px;
  }}
  .stat {{
    background: var(--card, rgba(30,41,59,0.5));
    border: 1px solid var(--border, rgba(148,163,184,0.22));
    border-radius: var(--radius, 8px); padding: 8px 10px;
  }}
  .stat-val {{ font-size: 18px; font-weight: 700; font-family: var(--font-mono, monospace); color: var(--foreground, #f8fafc); }}
  .stat-val.green {{ color: var(--success, #10b981); }}
  .stat-lbl {{ font-size: 10.5px; color: var(--muted-foreground, #94a3b8); }}
  .bar {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }}
  .sel {{
    background: var(--card, rgba(30,41,59,0.7)); color: var(--foreground, #f8fafc);
    border: 1px solid var(--border, rgba(148,163,184,0.3));
    border-radius: var(--radius, 8px); padding: 5px 9px; font-size: 12px; max-width: 100%;
  }}
  .pill-group {{ display: inline-flex; border: 1px solid var(--border, rgba(148,163,184,0.28)); border-radius: var(--radius, 8px); overflow: hidden; }}
  .pill {{ appearance: none; border: 0; background: transparent; color: var(--muted-foreground, #94a3b8); padding: 4px 8px; font-size: 11px; cursor: pointer; }}
  .pill.active {{ background: var(--secondary, rgba(148,163,184,0.2)); color: var(--foreground, #f8fafc); }}
  .viewer {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 10px; }}
  .card {{
    background: var(--card, rgba(30,41,59,0.48));
    border: 1px solid var(--border, rgba(148,163,184,0.22));
    border-radius: var(--radius, 8px); padding: 10px; display: flex; flex-direction: column; gap: 6px;
  }}
  .card-head {{ display: flex; justify-content: space-between; align-items: center; font-weight: 600; font-size: 12px; }}
  .box {{ width: 100%; aspect-ratio: 1 / 1; border-radius: 6px; overflow: hidden; background: #11161f; border: 1px solid var(--border, rgba(148,163,184,0.18)); }}
  .box img, .box canvas {{ width: 100%; height: 100%; display: block; object-fit: cover; }}
  .chips {{ display: flex; flex-wrap: wrap; gap: 5px; font-size: 10.5px; color: var(--muted-foreground, #94a3b8); }}
  .chip {{ padding: 2px 7px; border-radius: 999px; background: var(--secondary, rgba(15,23,42,0.5)); border: 1px solid var(--border, rgba(148,163,184,0.2)); color: var(--foreground, #e2e8f0); }}
  .strip {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: 6px; }}
  .mini {{
    background: var(--card, rgba(30,41,59,0.45)); border: 1px solid var(--border, rgba(148,163,184,0.2));
    border-radius: 6px; padding: 5px; cursor: pointer; text-align: left; color: var(--foreground, #e2e8f0);
  }}
  .mini.active {{ border-color: var(--primary, #10b981); box-shadow: 0 0 0 1px var(--primary, #10b981); }}
  .mini-name {{ font-size: 10.5px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .mini-meta {{ font-size: 9.5px; color: var(--muted-foreground, #94a3b8); font-family: var(--font-mono, monospace); }}
</style>
</head>
<body>
<div class="wrap">
  <div class="stats" id="stats"></div>
  <div class="bar">
    <select class="sel" id="picker"></select>
    <div class="pill-group">
      <button class="pill active" id="btnCv">CV Overlay</button>
      <button class="pill" id="btnRaw">Raw 2024 Aerial</button>
    </div>
  </div>
  <div class="viewer">
    <div class="card">
      <div class="card-head"><span id="leftTitle">2024 3-in Boulder Aerial</span><span id="confTag" style="color:var(--success,#10b981)"></span></div>
      <div class="box"><img id="aerialImg" alt="aerial" /></div>
    </div>
    <div class="card">
      <div class="card-head"><span>Reconstructed Vector Markings (WGS84)</span><span style="font-size:10.5px;color:var(--muted-foreground,#94a3b8)">road_markings layer</span></div>
      <div class="box"><canvas id="reconCanvas" width="768" height="768"></canvas></div>
      <div class="chips" id="chips"></div>
    </div>
  </div>
  <div class="strip" id="strip"></div>
</div>
<script>
const CARDS = {data_json};
let idx = 0;
let showCv = true;

const tot = CARDS.reduce((a, c) => {{
  a.n++;
  for (const k of Object.keys(c.counts)) a[k] = (a[k] || 0) + c.counts[k];
  return a;
}}, {{ n: 0 }});

  document.getElementById("stats").innerHTML = [
  [tot.n, "Front Range Intersections", ""],
  [tot.crosswalk || 0, "Curb-to-Curb Crosswalks", ""],
  [tot.bike_crosswalk || 0, "Green Bike Zebras", "green"],
  [tot.bike_merge_zone || 0, "Car-Bike Merge Zones", "green"],
  [tot.bike_box || 0, "In-Road Bike Boxes", "green"],
  [tot.stop_bar || 0, "Measured Stop Bars", ""],
].map(([v, l, cls]) => `<div class="stat"><div class="stat-val ${{cls}}">${{v}}</div><div class="stat-lbl">${{l}}</div></div>`).join("");

const picker = document.getElementById("picker");
CARDS.forEach((c, i) => {{
  const o = document.createElement("option");
  o.value = i;
  o.textContent = `${{i + 1}}. [${{c.area || "front_range"}}] ${{c.name}} (${{c.aerial_source || "aerial"}} · cw:${{c.counts.crosswalk}}, bz:${{c.counts.bike_crosswalk}}, sb:${{c.counts.stop_bar}})`;
  picker.appendChild(o);
}});
picker.onchange = () => {{ idx = Number(picker.value); render(); }};

function renderRecon(c) {{
  const canvas = document.getElementById("reconCanvas");
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#11161f";
  ctx.fillRect(0, 0, 768, 768);
  for (const pass of ["corridor", "median"]) {{
    for (const poly of c.pavement_polys) {{
      const isMed = (poly.kind === "median" || poly.kind === "median_green" || poly.kind === "island");
      if ((pass === "median") !== isMed) continue;
      ctx.beginPath();
      for (let i = 0; i < poly.ext.length; i += 2) {{
        if (i === 0) ctx.moveTo(poly.ext[i], poly.ext[i + 1]); else ctx.lineTo(poly.ext[i], poly.ext[i + 1]);
      }}
      ctx.closePath();
      for (const h of poly.holes) {{
        for (let i = 0; i < h.length; i += 2) {{
          if (i === 0) ctx.moveTo(h[i], h[i + 1]); else ctx.lineTo(h[i], h[i + 1]);
        }}
        ctx.closePath();
      }}
      ctx.fillStyle = isMed ? "#2b313c" : "#1e222a";
      ctx.fill("evenodd");
      ctx.strokeStyle = isMed ? "#4b5563" : "#454e5e";
      ctx.lineWidth = 3;
      ctx.stroke();
    }}
  }}
  const R = c.recon_px;
  for (const mz of R.merge_zones) {{
    ctx.save();
    ctx.strokeStyle = "#10b981"; ctx.globalAlpha = 0.25; ctx.lineWidth = 16;
    ctx.beginPath(); ctx.moveTo(mz[0][0], mz[0][1]); ctx.lineTo(mz[1][0], mz[1][1]); ctx.stroke();
    ctx.globalAlpha = 0.88; ctx.lineWidth = 11; ctx.setLineDash([12, 10]); ctx.stroke();
    const dx = mz[1][0] - mz[0][0], dy = mz[1][1] - mz[0][1], L = Math.hypot(dx, dy) || 1;
    const nx = -dy / L, ny = dx / L;
    ctx.strokeStyle = "#f1f5f9"; ctx.lineWidth = 2.4; ctx.setLineDash([8, 9]);
    for (const s of [-1, 1]) {{
      ctx.beginPath();
      ctx.moveTo(mz[0][0] + s * nx * 8.5, mz[0][1] + s * ny * 8.5);
      ctx.lineTo(mz[1][0] + s * nx * 8.5, mz[1][1] + s * ny * 8.5);
      ctx.stroke();
    }}
    ctx.restore();
  }}
  for (const pc of R.protected_corners) {{
    if (pc.curve_px.length >= 2) {{
      ctx.save(); ctx.strokeStyle = "#10b981"; ctx.globalAlpha = 0.55; ctx.lineWidth = 19; ctx.lineCap = "round";
      ctx.beginPath(); pc.curve_px.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); ctx.stroke();
      ctx.restore();
    }}
    if (pc.island_px.length >= 3) {{
      ctx.save(); ctx.fillStyle = "#2b313c"; ctx.strokeStyle = "#64748b"; ctx.lineWidth = 2.4;
      ctx.beginPath(); pc.island_px.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); ctx.closePath(); ctx.fill(); ctx.stroke();
      ctx.restore();
    }}
  }}
  for (const bb of R.bike_boxes) {{
    ctx.save(); ctx.fillStyle = "rgba(16,185,129,0.45)"; ctx.strokeStyle = "#34d399"; ctx.lineWidth = 3;
    ctx.beginPath(); bb.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); ctx.closePath(); ctx.fill(); ctx.stroke();
    ctx.restore();
  }}
  for (const segs of R.crosswalks) {{
    ctx.save(); ctx.strokeStyle = "#e2e8f0"; ctx.globalAlpha = 0.88; ctx.lineWidth = 22; ctx.setLineDash([6.5, 8.5]);
    for (const seg of segs) {{ ctx.beginPath(); ctx.moveTo(seg[0][0], seg[0][1]); ctx.lineTo(seg[1][0], seg[1][1]); ctx.stroke(); }}
    ctx.restore();
  }}
  for (const bc of R.bike_crossings) {{
    ctx.save(); ctx.strokeStyle = "#10b981"; ctx.globalAlpha = 0.22; ctx.lineWidth = 16;
    ctx.beginPath(); ctx.moveTo(bc[0][0], bc[0][1]); ctx.lineTo(bc[1][0], bc[1][1]); ctx.stroke();
    ctx.globalAlpha = 0.94; ctx.lineWidth = 14; ctx.setLineDash([9, 9]); ctx.stroke();
    ctx.restore();
  }}
  for (const sb of R.stop_bars) {{
    ctx.save(); ctx.strokeStyle = "#f1f5f9"; ctx.lineWidth = 5.5;
    ctx.beginPath(); ctx.moveTo(sb[0][0], sb[0][1]); ctx.lineTo(sb[1][0], sb[1][1]); ctx.stroke();
    ctx.restore();
  }}
}}

function render() {{
  const c = CARDS[idx];
  picker.value = idx;
  document.getElementById("leftTitle").textContent = `${{c.name}} (${{c.area || "front_range"}})`;
  document.getElementById("confTag").textContent = `${{c.aerial_source || "aerial"}} · conf ${{Math.round(c.confidence * 100)}}%`;
  document.getElementById("aerialImg").src = showCv ? c.cv_uri : c.aerial_uri;
  document.getElementById("chips").innerHTML =
    `<span class="chip">${{c.aerial_source || "aerial"}}</span>` +
    `<span class="chip">CW ${{c.counts.crosswalk}}</span>` +
    `<span class="chip">Bike Zebra ${{c.counts.bike_crosswalk}}</span>` +
    `<span class="chip">Merge ${{c.counts.bike_merge_zone}}</span>` +
    `<span class="chip">Box ${{c.counts.bike_box}}</span>` +
    `<span class="chip">Stop Bar ${{c.counts.stop_bar}}</span>`;
  renderRecon(c);

  const strip = document.getElementById("strip");
  strip.innerHTML = "";
  CARDS.forEach((it, i) => {{
    const btn = document.createElement("button");
    btn.className = "mini" + (i === idx ? " active" : "");
    btn.innerHTML = `<div class="mini-name">${{it.name}}</div><div class="mini-meta">${{it.area || ""}} · cw:${{it.counts.crosswalk}} bz:${{it.counts.bike_crosswalk}}</div>`;
    btn.onclick = () => {{ idx = i; render(); }};
    strip.appendChild(btn);
  }});
}}

document.getElementById("btnCv").onclick = () => {{ showCv = true; btnCv.classList.add("active"); btnRaw.classList.remove("active"); render(); }};
document.getElementById("btnRaw").onclick = () => {{ showCv = false; btnRaw.classList.add("active"); btnCv.classList.remove("active"); render(); }};
render();
</script>
</body>
</html>
"""
    with open(out_path, "w", encoding="utf-8") as handle:
        handle.write(html)


def _feat_midpoint(geom: dict) -> tuple[float, float] | None:
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return None
    if gtype == "Point":
        return (float(coords[0]), float(coords[1]))
    if gtype == "LineString":
        return (0.5 * (float(coords[0][0]) + float(coords[-1][0])), 0.5 * (float(coords[0][1]) + float(coords[-1][1])))
    if gtype == "Polygon" and coords[0]:
        ring = coords[0]
        return (sum(float(p[0]) for p in ring) / len(ring), sum(float(p[1]) for p in ring) / len(ring))
    return None


def _load_existing_boulder_baseline(path: str | None) -> tuple[list[dict], dict[str, list[dict]]]:
    """Load existing high-confidence extracted intersections keyed by intersection_id."""
    if not path or not os.path.isfile(path):
        return [], {}
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    inters = data.get("intersections") or []
    feats_by_id: dict[str, list[dict]] = defaultdict(list)
    for feat in data.get("features") or []:
        props = dict(feat.get("properties") or {})
        iid = str(props.get("intersection_id") or "")
        if not iid:
            continue
        props.setdefault("aerial_source", "boulder_2024_3in")
        feats_by_id[iid].append({"type": "Feature", "properties": props, "geometry": feat["geometry"]})
    cleaned_inters: list[dict] = []
    for inter in inters:
        rec = dict(inter)
        rec.setdefault("aerial_source", "boulder_2024_3in")
        rec.setdefault("area", classify_area(float(rec["lat"]), float(rec["lon"])))
        cleaned_inters.append(rec)
    return cleaned_inters, feats_by_id


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch extract Front Range aerial intersection markings")
    parser.add_argument("--limit", type=int, default=25, help="Max intersections to process (0 = all)")
    parser.add_argument("--all", action="store_true", help="Process all discovered Front Range bike intersections")
    parser.add_argument("--out", default=DEFAULT_OUT_PATH, help="Output GeoJSON path (default: backend/aerial_markings.json)")
    parser.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR, help="Local cache dir for fetched aerial PNGs")
    parser.add_argument(
        "--providers",
        default=",".join(DEFAULT_PROVIDERS),
        help="Comma-separated ordered aerial providers (default: boulder_2024_3in,drcog_2024_3in,drapp_2022_3in_s3)",
    )
    parser.add_argument(
        "--areas",
        default=None,
        help="Optional comma-separated area filter (e.g. boulder,gunbarrel_boco,louisville_lafayette,superior,erie,broomfield,westminster)",
    )
    parser.add_argument(
        "--preserve-existing",
        default=None,
        help="Optional existing aerial_markings.json whose high-confidence intersections are preserved/merged when not replaced",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip candidates within 22 m of an already-extracted intersection in --preserve-existing before fetching imagery",
    )
    parser.add_argument(
        "--discover-only",
        action="store_true",
        help="Only discover and summarize candidate intersections by area, then exit without fetching imagery",
    )
    parser.add_argument("--workers", type=int, default=4, help="Parallel worker threads for aerial crop fetch & CV (default: 4)")
    parser.add_argument("--qc-html", default=None, help="Optional path to write interactive visual QC HTML sheet")
    parser.add_argument("--qc-areas", default=None, help="Optional comma-separated area filter for QC cards written to --qc-html")
    parser.add_argument("--qc-max", type=int, default=40, help="Max cards to embed in --qc-html (default: 40)")
    args = parser.parse_args()

    providers = tuple(p.strip() for p in args.providers.split(",") if p.strip())
    area_filter = {a.strip() for a in args.areas.split(",") if a.strip()} if args.areas else None
    qc_area_filter = {a.strip() for a in args.qc_areas.split(",") if a.strip()} if args.qc_areas else None

    osm_paths = [p for p in UNIFIED_GRAPH_CONFIG["osm_cache_files"] if os.path.isfile(p)]
    stress_paths = [p for p in UNIFIED_GRAPH_CONFIG["stress_cache_files"] if os.path.isfile(p)]
    offstreet_paths = [p for p in UNIFIED_GRAPH_CONFIG["offstreet_cache_files"] if os.path.isfile(p)]

    print(f"Loading DRCOG 2024 pavement polygons + {len(osm_paths)} OSM files + {len(stress_paths)} GIS bike-lane layers...")
    pavement_features = load_pavement_features(DEFAULT_PAVEMENT_PATH)
    pave_idx = build_pavement_index(pavement_features, bbox=UNIFIED_SERVICE_BBOX)
    osm_nodes, osm_ways = load_merged_osm_network(osm_paths, bbox=UNIFIED_SERVICE_BBOX)
    onroad_bike_idx, discovery_bike_idx = build_bike_lane_index(
        stress_paths,
        osm_nodes=osm_nodes,
        osm_ways=osm_ways,
        offstreet_paths=offstreet_paths,
    )

    candidates = discover_front_range_bike_intersections(
        osm_nodes,
        osm_ways,
        discovery_bike_idx,
        onroad_bike_idx,
        pave_idx,
        bbox=UNIFIED_SERVICE_BBOX,
    )
    if area_filter:
        candidates = [c for c in candidates if c["area"] in area_filter]
    if args.skip_existing and args.preserve_existing:
        prev_inters_skip, prev_feats_skip = _load_existing_boulder_baseline(args.preserve_existing)
        if prev_inters_skip:
            mx_s = 111320.0 * math.cos(math.radians(39.85))
            my_s = 110540.0
            skip_cell = 0.0005
            skip_grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
            for pi in prev_inters_skip:
                if not prev_feats_skip.get(pi.get("id")):
                    continue
                plon, plat = float(pi["lon"]), float(pi["lat"])
                skip_grid[(int(math.floor(plon / skip_cell)), int(math.floor(plat / skip_cell)))].append((plon, plat))
            kept_cands = []
            skipped_existing = 0
            for c in candidates:
                clon, clat = float(c["lon"]), float(c["lat"])
                gx, gy = int(math.floor(clon / skip_cell)), int(math.floor(clat / skip_cell))
                near = False
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for plon, plat in skip_grid.get((gx + dx, gy + dy), ()):
                            if math.hypot((clon - plon) * mx_s, (clat - plat) * my_s) < 22.0:
                                near = True
                                break
                        if near:
                            break
                    if near:
                        break
                if near:
                    skipped_existing += 1
                else:
                    kept_cands.append(c)
            candidates = kept_cands
            print(f"Skipped {skipped_existing} candidates already present in {args.preserve_existing}")

    area_cand_counts = Counter(c["area"] for c in candidates)
    prot_counts = Counter(c["area"] for c in candidates if c.get("has_protected"))
    print(f"Discovered {len(candidates)} Front Range bike-corridor intersections: {dict(sorted(area_cand_counts.items()))}")
    if prot_counts:
        print(f"  With protected bikeway: {dict(sorted(prot_counts.items()))}")
    if args.discover_only:
        return 0

    print("Building Front Range OSM crosswalk & one-way indices...")
    osm_markings, _ = build_road_markings_features(pavement_features, osm_paths=osm_paths, aerial_markings_path=None)
    osm_cw_idx = build_osm_crosswalk_index(osm_markings)
    osm_oneway_idx = build_osm_oneway_index(osm_nodes, osm_ways)

    limit = 0 if args.all else int(args.limit)
    batch = candidates if limit <= 0 else candidates[:limit]
    print(f"Extracting {len(batch)} intersections with providers={list(providers)} (workers={args.workers}, cache={args.cache_dir})...")

    qc_dir = os.path.join(os.path.dirname(os.path.abspath(args.qc_html)), "qc_overlays") if args.qc_html else None

    # Pre-fetch & extract concurrently (while keeping deterministic candidate ordering for merge/dedupe)
    def _run_one(inter: dict) -> tuple[dict, dict | None, str | None]:
        want_qc = bool(qc_dir and (qc_area_filter is None or inter["area"] in qc_area_filter))
        try:
            res = extract_intersection_geojson(
                inter,
                pave_idx,
                onroad_bike_idx,
                osm_cw_idx,
                args.cache_dir,
                osm_oneway_idx=osm_oneway_idx,
                providers=providers,
                qc_out_dir=qc_dir if want_qc else None,
            )
            return inter, res, None
        except Exception as exc:
            return inter, None, str(exc)

    raw_results: list[tuple[dict, dict | None, str | None]] = [None] * len(batch)  # type: ignore[list-item]
    if args.workers > 1 and len(batch) > 1:
        done_count = 0
        ok_live = 0
        err_live = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            fut_to_idx = {pool.submit(_run_one, inter): idx for idx, inter in enumerate(batch)}
            for fut in concurrent.futures.as_completed(fut_to_idx):
                idx = fut_to_idx[fut]
                item = fut.result()
                raw_results[idx] = item
                done_count += 1
                if item[2] is not None:
                    err_live += 1
                elif item[1] is not None:
                    ok_live += 1
                if done_count % 50 == 0 or done_count == len(batch):
                    print(
                        f"  [progress] {done_count}/{len(batch)} processed (extracted={ok_live}, errors={err_live})",
                        flush=True,
                    )
    else:
        raw_results = [_run_one(inter) for inter in batch]

    intersections_out: list[dict] = []
    features_out: list[dict] = []
    qc_cards: list[dict] = []
    # Cross-intersection dedupe indices
    seen_midpoints: dict[str, list[tuple[float, float]]] = defaultdict(list)
    seen_centers: list[tuple[float, float]] = []
    seen_ids: set[str] = set()
    mx_dedupe = 111320.0 * math.cos(math.radians(39.98))
    my_dedupe = 110540.0

    def _accept_record(meta: dict, feats: list[dict], qc_card: dict | None = None) -> bool:
        lat, lon = float(meta["lat"]), float(meta["lon"])
        # Prevent duplicate/overlapping intersection records within 22 m
        if any(math.hypot((lon - olon) * mx_dedupe, (lat - olat) * my_dedupe) < 22.0 for olon, olat in seen_centers):
            return False
        deduped_feats: list[dict] = []
        new_midpoints: list[tuple[str, tuple[float, float]]] = []
        for feat in feats:
            mk = str((feat.get("properties") or {}).get("mark_kind") or "")
            mp = _feat_midpoint(feat["geometry"])
            if mp is not None and mk in ("crosswalk", "bike_crosswalk", "stop_bar", "bike_merge_zone", "bike_box"):
                # Only deduplicate against PREVIOUS intersections so parallel dual markings
                # inside the SAME intersection (e.g. dual N-S crossrides at 13th & Spruce) survive!
                if any(
                    math.hypot((mp[0] - olon) * mx_dedupe, (mp[1] - olat) * my_dedupe) < 4.5
                    for olon, olat in seen_midpoints[mk]
                ):
                    continue
                new_midpoints.append((mk, mp))
            deduped_feats.append(feat)
        if not deduped_feats:
            return False
        # Ensure unique intersection ID
        iid = str(meta["id"])
        if iid in seen_ids:
            suffix = 2
            while f"{iid}_{suffix}" in seen_ids:
                suffix += 1
            iid = f"{iid}_{suffix}"
            meta = dict(meta, id=iid)
            for feat in deduped_feats:
                feat["properties"]["intersection_id"] = iid
        seen_ids.add(iid)
        seen_centers.append((lon, lat))
        for mk, mp in new_midpoints:
            seen_midpoints[mk].append(mp)
        intersections_out.append(meta)
        features_out.extend(deduped_feats)
        if qc_card is not None:
            qc_cards.append(qc_card)
        return True

    ok_count = 0
    for i, (inter, res, err) in enumerate(raw_results, start=1):
        if err is not None:
            print(f"  [{i}/{len(batch)}] ERR  {inter['name']}: {err}")
            continue
        if res is None:
            continue
        meta = res["intersection"]
        if _accept_record(meta, res["features"], res["qc_card"]):
            ok_count += 1
            c = meta["counts"]
            print(
                f"  [{i}/{len(batch)}] OK   [{meta['area']:18s}] {inter['name']:36s} "
                f"src={meta['aerial_source']:16s} cw={c['crosswalk']} bz={c['bike_crosswalk']} "
                f"mz={c['bike_merge_zone']} box={c['bike_box']} pc={c['protected_corner']} sb={c['stop_bar']} (conf={meta['confidence']})"
            )

    # Preserve/merge any existing high-confidence intersections not replaced by this run
    preserved_count = 0
    if args.preserve_existing:
        prev_inters, prev_feats_by_id = _load_existing_boulder_baseline(args.preserve_existing)
        for prev in prev_inters:
            pfeats = prev_feats_by_id.get(prev["id"], [])
            if not pfeats:
                continue
            if _accept_record(prev, pfeats, None):
                preserved_count += 1
        if preserved_count:
            print(f"Preserved {preserved_count} existing baseline intersections from {args.preserve_existing}")

    source_counts = Counter(it.get("aerial_source", "unknown") for it in intersections_out)
    area_counts = Counter(it.get("area", "front_range") for it in intersections_out)

    payload = {
        "type": "FeatureCollection",
        "metadata": {
            "version": 2,
            "source": "front_range_aerial_orthophotos",
            "providers": list(providers),
            "source_counts": dict(sorted(source_counts.items())),
            "area_counts": dict(sorted(area_counts.items())),
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "intersections_processed": len(batch),
            "intersections_extracted": len(intersections_out),
            "feature_count": len(features_out),
        },
        "intersections": intersections_out,
        "features": features_out,
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, separators=(",", ":"))
    size_kb = os.path.getsize(args.out) / 1024.0
    print(f"\nWrote {args.out} ({size_kb:.1f} KB, {len(intersections_out)} intersections, {len(features_out)} features)")
    print(f"  By source: {dict(sorted(source_counts.items()))}")
    print(f"  By area  : {dict(sorted(area_counts.items()))}")

    if args.qc_html and qc_cards:
        # Sort QC cards to showcase highest-feature / highest-confidence intersections first
        qc_sorted = sorted(
            qc_cards,
            key=lambda c: (
                -(c["counts"]["bike_crosswalk"] * 3 + c["counts"]["bike_box"] * 3 + c["counts"]["bike_merge_zone"] * 2 + c["counts"]["crosswalk"]),
                -c["confidence"],
                c["name"],
            ),
        )
        if args.qc_max > 0:
            qc_sorted = qc_sorted[: args.qc_max]
        write_qc_html(qc_sorted, args.qc_html)
        print(f"Wrote visual QC sheet: {args.qc_html} ({len(qc_sorted)} of {len(qc_cards)} intersections)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
