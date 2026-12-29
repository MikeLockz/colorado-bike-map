#!/usr/bin/env python3
"""Offline batch extractor: Parametric aerial-guided intersection markings for Boulder.

Combines:
  1. City of Boulder 2024 3-inch aerial orthophotos (public MapServer /export, leaf-off)
  2. Surveyed DRCOG 2024 edge-of-pavement polygons (backend/drcog_pavement_polygons.json)
  3. Cached Boulder OSM road network & Boulder GIS bike inventory

Writes WGS84 GeoJSON to ``backend/aerial_markings.json`` containing high-precision
parametric intersection markings consumed by ``backend/tile_pipeline/road_markings.py``:
  - ``crosswalk`` (curb-to-curb completed continental crosswalks, split at medians)
  - ``bike_crosswalk`` (full-span green dashed bike zebra crossings across throat)
  - ``bike_merge_zone`` + ``bike_merge_dash`` (dashed green & white car-bike merge zones)
  - ``bike_box`` (true in-road advance green bike boxes ahead of recessed stop bars)
  - ``protected_corner_bikeway`` + ``protected_corner_island`` (Dutch corner sweeps)
  - ``stop_bar`` (full-lane transverse white stop bars on incoming approaches)

Usage:
  python3 tools/extract_aerial_markings.py --limit 25 --out backend/aerial_markings.json
  python3 tools/extract_aerial_markings.py --all --out backend/aerial_markings.json
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import datetime
import json
import math
import os
import re
import sys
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
from tile_pipeline.pavement import DEFAULT_PAVEMENT_PATH, load_pavement_features
from tile_pipeline.road_markings import build_road_markings_features

DEFAULT_OUT_PATH = os.path.join(BACKEND_DIR, "aerial_markings.json")
DEFAULT_CACHE_DIR = os.path.join(REPO_ROOT, ".cache", "boulder_aerials")

# City of Boulder 2024 3-inch aerial usable coverage envelope (WGS84)
BOULDER_AERIAL_BBOX = (39.960, -105.298, 40.088, -105.182)

# Priority corridors get processed first when running with --limit
PRIORITY_CORRIDORS = (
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
)

_ARTERIAL_HIGHWAYS = frozenset({
    "trunk",
    "primary",
    "secondary",
    "tertiary",
    "unclassified",
})


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:64]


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


def build_pavement_index(pavement_features: list[dict]) -> SpatialIndex:
    idx = SpatialIndex(cell=0.002)
    min_lat, min_lon, max_lat, max_lon = BOULDER_AERIAL_BBOX
    boulder_box = box(min_lon - 0.01, min_lat - 0.01, max_lon + 0.01, max_lat + 0.01)
    for feat in pavement_features:
        geom = feat.get("geometry")
        if not geom:
            continue
        shp = shape(geom)
        if not shp.intersects(boulder_box):
            continue
        props = feat.get("properties") or {}
        idx.add(shp, {"pave_kind": props.get("pave_kind", "corridor")})
    return idx


def build_bike_lane_index(stress_path: str) -> SpatialIndex:
    idx = SpatialIndex(cell=0.002)
    if not os.path.isfile(stress_path):
        return idx
    with open(stress_path, "r", encoding="utf-8") as handle:
        feats = json.load(handle).get("features", [])
    for feat in feats:
        geom = feat.get("geometry")
        if not geom:
            continue
        props = feat.get("properties") or {}
        ftype = str(props.get("FACILITYTYPE") or "")
        low = ftype.lower()
        if "bike lane" not in low and "protected" not in low and "contra" not in low:
            continue
        shp = shape(geom)
        idx.add(shp, {
            "street": str(props.get("STREETNAME") or props.get("NAME") or ""),
            "facility": ftype,
            "protected": "protected" in low,
        })
    return idx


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


def build_osm_oneway_index(osm_path: str) -> SpatialIndex:
    """Index OSM car roadways with explicit oneway direction (ENU unit vector) for stop-bar checks."""
    idx = SpatialIndex(cell=0.002)
    with open(osm_path, "r", encoding="utf-8") as handle:
        osm = json.load(handle)
    min_lat, min_lon, max_lat, max_lon = BOULDER_AERIAL_BBOX
    nodes: dict[int, tuple[float, float]] = {}
    for el in osm.get("elements", []):
        if el.get("type") == "node" and "lat" in el and "lon" in el:
            lat, lon = float(el["lat"]), float(el["lon"])
            if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                nodes[el["id"]] = (lon, lat)

    car_hw = _ARTERIAL_HIGHWAYS | {"residential", "living_street", "primary_link", "secondary_link", "tertiary_link"}
    for el in osm.get("elements", []):
        if el.get("type") != "way":
            continue
        tags = el.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        if hw not in car_hw:
            continue
        ow_raw = str(tags.get("oneway") or "").strip().lower()
        is_oneway = ow_raw in ("yes", "1", "true", "-1")
        nids = [n for n in (el.get("nodes") or ()) if n in nodes]
        if len(nids) < 2:
            continue
        if ow_raw == "-1":
            nids = list(reversed(nids))
        for n0, n1 in zip(nids, nids[1:]):
            lon0, lat0 = nodes[n0]
            lon1, lat1 = nodes[n1]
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


def discover_boulder_bike_intersections(
    osm_path: str,
    bike_idx: SpatialIndex,
    pave_idx: SpatialIndex,
) -> list[dict]:
    """Find and cluster real arterial/collector intersections touching Boulder bike corridors."""
    with open(osm_path, "r", encoding="utf-8") as handle:
        osm = json.load(handle)

    min_lat, min_lon, max_lat, max_lon = BOULDER_AERIAL_BBOX
    nodes: dict[int, tuple[float, float]] = {}
    for el in osm.get("elements", []):
        if el.get("type") == "node" and "lat" in el and "lon" in el:
            lat, lon = float(el["lat"]), float(el["lon"])
            if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                nodes[el["id"]] = (lat, lon)

    node_streets: dict[int, set[str]] = defaultdict(set)
    node_hw_rank: dict[int, int] = defaultdict(lambda: 99)
    hw_ranks = {"trunk": 1, "primary": 2, "secondary": 3, "tertiary": 4, "unclassified": 5}

    for el in osm.get("elements", []):
        if el.get("type") != "way":
            continue
        tags = el.get("tags") or {}
        hw = str(tags.get("highway") or "").strip().lower()
        if hw not in _ARTERIAL_HIGHWAYS:
            continue
        name = str(tags.get("name") or "").strip()
        if not name:
            continue
        r = hw_ranks.get(hw, 5)
        for nid in el.get("nodes") or ():
            if nid in nodes:
                node_streets[nid].add(name)
                if r < node_hw_rank[nid]:
                    node_hw_rank[nid] = r

    # Raw candidate nodes where >= 2 distinct named arterial/collector streets meet
    raw_pts: list[dict] = []
    for nid, streets in node_streets.items():
        if len(streets) < 2:
            continue
        lat, lon = nodes[nid]
        # Must touch a Boulder bike lane/protected bikeway within ~35 m AND DRCOG pavement
        d_deg = 0.00035
        if not bike_idx.query_bbox(lon - d_deg, lat - d_deg, lon + d_deg, lat + d_deg):
            continue
        if not pave_idx.query_bbox(lon - d_deg, lat - d_deg, lon + d_deg, lat + d_deg):
            continue
        raw_pts.append({
            "lat": lat,
            "lon": lon,
            "streets": streets,
            "hw_rank": node_hw_rank[nid],
        })

    # Cluster nearby nodes (<= 26 m) sharing street names (collapses divided-boulevard 4-node boxes to 1 center!)
    used = [False] * len(raw_pts)
    clusters: list[dict] = []
    mx = 111320.0 * math.cos(math.radians(40.015))
    my = 110540.0

    for i, pi in enumerate(raw_pts):
        if used[i]:
            continue
        used[i] = True
        grp = [pi]
        streets_all = set(pi["streets"])
        # Single-pass BFS clustering within 28 m
        changed = True
        while changed:
            changed = False
            for j, pj in enumerate(raw_pts):
                if used[j]:
                    continue
                if any(
                    math.hypot((pj["lon"] - g["lon"]) * mx, (pj["lat"] - g["lat"]) * my) <= 28.0
                    for g in grp
                ):
                    used[j] = True
                    grp.append(pj)
                    streets_all.update(pj["streets"])
                    changed = True

        c_lat = sum(g["lat"] for g in grp) / len(grp)
        c_lon = sum(g["lon"] for g in grp) / len(grp)
        sorted_st = sorted(streets_all)
        name = " & ".join(sorted_st[:2])
        best_hw = min(g["hw_rank"] for g in grp)
        # Priority score: lower = higher priority
        prio_hits = sum(1 for st in sorted_st if st.lower() in PRIORITY_CORRIDORS)
        prio_idx = min(
            (PRIORITY_CORRIDORS.index(st.lower()) for st in sorted_st if st.lower() in PRIORITY_CORRIDORS),
            default=99,
        )
        # Boost intersections with protected bike lanes!
        near_bikes = bike_idx.query_bbox(c_lon - 0.0004, c_lat - 0.00035, c_lon + 0.0004, c_lat + 0.00035)
        has_prot = any(p["protected"] for _, p in near_bikes)

        clusters.append({
            "slug": _slugify(name),
            "name": name,
            "lat": round(c_lat, 6),
            "lon": round(c_lon, 6),
            "streets": sorted_st,
            "has_protected": has_prot,
            "sort_key": (0 if has_prot and prio_hits >= 2 else (1 if prio_hits >= 2 else (2 if has_prot else 3)), prio_idx, best_hw, name),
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


def fetch_or_load_cached_aerial(slug: str, proj: CropProjection, cache_dir: str) -> Image.Image | None:
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{slug}.png")
    if not os.path.isfile(path):
        url = (
            f"{BOULDER_AERIAL_EXPORT_URL}"
            f"?bbox={proj.bbox_3857_str()}&bboxSR=3857&imageSR=3857"
            f"&size={proj.img_size},{proj.img_size}&format=png&f=image"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMapBatchExtractor/1.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = resp.read()
        with open(path, "wb") as handle:
            handle.write(data)
    img = Image.open(path).convert("RGB")
    arr = np.array(img)
    # Reject blank/all-white out-of-extent responses
    if float(arr.std()) < 8.0:
        return None
    return img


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
            target_draw = draw_med if pave_kind in ("median", "island") else draw_corr
            target_draw.polygon(ext, fill=255)
            for h in holes:
                target_draw.polygon(h, fill=0)
            px_pg = Polygon(ext, holes)
            if not px_pg.is_valid:
                px_pg = px_pg.buffer(0)
            if not px_pg.is_empty:
                if pave_kind in ("median", "island"):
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
    qc_out_dir: str | None = None,
) -> dict | None:
    """Extract parametric aerial-guided WGS84 GeoJSON features for a single Boulder intersection."""
    slug = inter["slug"]
    proj = CropProjection(inter["lat"], inter["lon"], ground_size_m=76.8, img_size=768)
    aerial_img = fetch_or_load_cached_aerial(slug, proj, cache_dir)
    if aerial_img is None:
        return None
    rgb = np.array(aerial_img)

    pavement_mask, apron_mask, corridor_u, median_u, local_polys = rasterize_crop_pavement(pave_idx, proj)
    if corridor_u is None or float(pavement_mask.mean()) < 0.08:
        return None

    green_res = extract_green_bike_features(rgb, pavement_mask, apron_mask, proj.m_per_px)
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
        depths = [ci["bar_depth_m"]]
        bars = ci["bar_count"]
        for j in range(i + 1, len(raw_cws)):
            if used_cw[j]:
                continue
            cj = raw_cws[j]
            if angle_diff_rad(ang, cj["cross_angle"]) > math.radians(18.0):
                continue
            mi_x, mi_y = 0.5 * (ci["p0_px"][0] + ci["p1_px"][0]), 0.5 * (ci["p0_px"][1] + ci["p1_px"][1])
            mj_x, mj_y = 0.5 * (cj["p0_px"][0] + cj["p1_px"][0]), 0.5 * (cj["p0_px"][1] + cj["p1_px"][1])
            perp_m = abs((mj_x - mi_x) * (-uy) + (mj_y - mi_y) * ux) * m_per_px
            if perp_m <= 3.5:
                used_cw[j] = True
                pts.extend([cj["p0_px"], cj["p1_px"]])
                depths.append(cj["bar_depth_m"])
                bars += cj["bar_count"]

        mx = sum(p[0] for p in pts) / len(pts)
        my = sum(p[1] for p in pts) / len(pts)
        if math.hypot(mx - img_c, my - img_c) * m_per_px > 26.5:
            continue
        span = _clip_ray_px(mx, my, ux, uy, corridor_u, inset_px=8.0, max_half_px=175.0)
        if span is None:
            continue
        (x0, y0), (x1, y1) = span
        if math.hypot(x1 - x0, y1 - y0) * m_per_px > 29.0:
            ts_det = [(p[0] - mx) * ux + (p[1] - my) * uy for p in pts]
            cand = LineString([(mx + (min(ts_det) - 45.0) * ux, my + (min(ts_det) - 45.0) * uy),
                               (mx + (max(ts_det) + 45.0) * ux, my + (max(ts_det) + 45.0) * uy)])
            cand = cand.intersection(corridor_u.buffer(1.5))
            if cand.geom_type == "MultiLineString":
                cand = max(cand.geoms, key=lambda g: g.length)
            if cand.geom_type == "LineString" and len(cand.coords) >= 2:
                x0, y0 = cand.coords[0]
                x1, y1 = cand.coords[-1]

        nx, ny = -uy, ux
        mid_x, mid_y = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        if (mid_x - img_c) * nx + (mid_y - img_c) * ny < 0:
            nx, ny = -nx, -ny

        cw_line = LineString([(x0, y0), (x1, y1)])
        if median_u is not None and cw_line.intersects(median_u):
            diff = cw_line.difference(median_u.buffer(4.0))
            parts = [diff] if diff.geom_type == "LineString" else (
                [g for g in diff.geoms if g.geom_type == "LineString"]
                if diff.geom_type in ("MultiLineString", "GeometryCollection")
                else []
            )
            segs_px = [
                [[round(s.coords[0][0], 1), round(s.coords[0][1], 1)],
                 [round(s.coords[-1][0], 1), round(s.coords[-1][1], 1)]]
                for s in parts if s.length >= 18.0
            ]
        else:
            segs_px = [[[round(x0, 1), round(y0, 1)], [round(x1, 1), round(y1, 1)]]]

        merged_cws.append({
            "p0_px": [round(x0, 1), round(y0, 1)],
            "p1_px": [round(x1, 1), round(y1, 1)],
            "mid_px": [round(mid_x, 1), round(mid_y, 1)],
            "ux": ux,
            "uy": uy,
            "nx": nx,
            "ny": ny,
            "angle": ang,
            "bar_depth_m": round(max(2.2, min(3.1, float(np.median(depths)))), 2),
            "length_m": round(math.hypot(x1 - x0, y1 - y0) * m_per_px, 1),
            "segs_px": segs_px,
            "bars": bars,
            "source": "aerial_completed",
        })

    # OSM fallback for a car-occluded leg when 2-3 legs had strong aerial evidence (never add >4th duplicate!)
    if 2 <= len(merged_cws) <= 3:
        for pts in osm_cws_px:
            mx = 0.5 * (pts[0][0] + pts[-1][0])
            my = 0.5 * (pts[0][1] + pts[-1][1])
            if math.hypot(mx - img_c, my - img_c) * m_per_px > 24.0:
                continue
            ang = math.atan2(pts[-1][1] - pts[0][1], pts[-1][0] - pts[0][0]) % math.pi
            ux, uy = math.cos(ang), math.sin(ang)
            osm_ls = LineString(pts)
            already = any(
                angle_diff_rad(ang, cw["angle"]) <= math.radians(26.0)
                and osm_ls.distance(LineString([cw["p0_px"], cw["p1_px"]])) * m_per_px < 6.5
                for cw in merged_cws
            )
            if already:
                continue
            span = _clip_ray_px(mx, my, ux, uy, corridor_u, inset_px=8.0, max_half_px=170.0)
            if span is None:
                continue
            (x0, y0), (x1, y1) = span
            if math.hypot(x1 - x0, y1 - y0) * m_per_px > 28.0:
                continue
            nx, ny = -uy, ux
            mid_x, mid_y = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
            if (mid_x - img_c) * nx + (mid_y - img_c) * ny < 0:
                nx, ny = -nx, -ny
            merged_cws.append({
                "p0_px": [round(x0, 1), round(y0, 1)],
                "p1_px": [round(x1, 1), round(y1, 1)],
                "mid_px": [round(mid_x, 1), round(mid_y, 1)],
                "ux": ux,
                "uy": uy,
                "nx": nx,
                "ny": ny,
                "angle": ang,
                "bar_depth_m": 2.5,
                "length_m": round(math.hypot(x1 - x0, y1 - y0) * m_per_px, 1),
                "segs_px": [[[round(x0, 1), round(y0, 1)], [round(x1, 1), round(y1, 1)]]],
                "bars": 0,
                "source": "osm_curb_snapped",
            })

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
            c_ux, c_uy = matched_cw["ux"], matched_cw["uy"]
            in_off_px = max(22.0, min(145.0, (mx - matched_cw["mid_px"][0]) * (-matched_cw["nx"]) + (my - matched_cw["mid_px"][1]) * (-matched_cw["ny"])))
            base_x = matched_cw["mid_px"][0] - matched_cw["nx"] * in_off_px
            base_y = matched_cw["mid_px"][1] - matched_cw["ny"] * in_off_px
            # Deduplicate parallel bike crossrides by lateral separation (< 2.5 m) rather than cw_ref
            # so dual parallel crossrides (e.g. contraflow SB + NB 13th & Spruce) are both preserved.
            if any(
                angle_diff_rad(math.atan2(c_uy, c_ux) % math.pi, math.atan2(t["uy"], t["ux"]) % math.pi) <= math.radians(22.0)
                and abs(
                    (base_x - 0.5 * (t["p0_px"][0] + t["p1_px"][0])) * (-c_uy)
                    + (base_y - 0.5 * (t["p0_px"][1] + t["p1_px"][1])) * c_ux
                ) * m_per_px < 2.5
                for t in throat_bcs
            ):
                continue

            t0 = (matched_cw["p0_px"][0] - base_x) * c_ux + (matched_cw["p0_px"][1] - base_y) * c_uy
            t1 = (matched_cw["p1_px"][0] - base_x) * c_ux + (matched_cw["p1_px"][1] - base_y) * c_uy
            if t0 > t1:
                t0, t1 = t1, t0

            perp_ts: list[float] = []
            for ocw in merged_cws:
                if ocw is matched_cw:
                    continue
                if angle_diff_rad(matched_cw["angle"], ocw["angle"]) >= math.radians(55.0):
                    ou_x, ou_y = ocw["ux"], ocw["uy"]
                    det = c_ux * (-ou_y) - c_uy * (-ou_x)
                    if abs(det) > 1e-4:
                        t_hit = ((ocw["mid_px"][0] - base_x) * (-ou_y) - (ocw["mid_px"][1] - base_y) * (-ou_x)) / det
                        if abs(t_hit) < 260.0:
                            perp_ts.append(t_hit)
            if len(perp_ts) >= 2:
                p_lo, p_hi = min(perp_ts) + 14.0, max(perp_ts) - 14.0
                if p_hi - p_lo >= 80.0:
                    t0 = max(t0 - 15.0, p_lo)
                    t1 = min(t1 + 15.0, p_hi)

            sx0, sy0 = base_x + t0 * c_ux, base_y + t0 * c_uy
            sx1, sy1 = base_x + t1 * c_ux, base_y + t1 * c_uy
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
            segs = [clipped] if clipped.geom_type == "LineString" else (
                [g for g in clipped.geoms if g.geom_type == "LineString"]
                if clipped.geom_type in ("MultiLineString", "GeometryCollection")
                else []
            )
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
        setback_px = (cw["bar_depth_m"] * 0.5 + 2.1) / m_per_px
        if adv_box is not None:
            setback_px = adv_box["depth_end_px"] + 4.0
        else:
            cw_line = LineString([cw["p0_px"], cw["p1_px"]])
            for sb in white_res["stop_bars"]:
                sbl = LineString([sb["p0_px"], sb["p1_px"]])
                d_px = cw_line.distance(sbl)
                if 14.0 <= d_px <= 70.0:
                    sb_mx = 0.5 * (sb["p0_px"][0] + sb["p1_px"][0])
                    sb_my = 0.5 * (sb["p0_px"][1] + sb["p1_px"][1])
                    if (sb_mx - cw["mid_px"][0]) * nx + (sb_my - cw["mid_px"][1]) * ny > 8.0:
                        setback_px = d_px
                        break

        sb_mid_x = cw["mid_px"][0] + nx * setback_px
        sb_mid_y = cw["mid_px"][1] + ny * setback_px

        # Check OSM one-way direction on this leg so we NEVER fabricate a stop bar on an outgoing
        # one-way leg (e.g. west leg of westbound Spruce St) and span full incoming width on one-way approaches.
        leg_oneway_mode = "twoway"
        if osm_oneway_idx is not None:
            sb_lon, sb_lat = proj.px_to_lonlat(sb_mid_x, sb_mid_y)
            sb_pt = Point(sb_lon, sb_lat)
            # Pixel (nx, ny) points outward from center; geographic ENU inward direction is (-nx, +ny)
            in_ex, in_ey = -nx, ny
            d_deg = 0.00012
            saw_twoway = False
            saw_inward = False
            saw_outward = False
            for r_shp, r_meta in osm_oneway_idx.query_bbox(sb_lon - d_deg, sb_lat - d_deg, sb_lon + d_deg, sb_lat + d_deg):
                # Distance in approx meters
                if r_shp.distance(sb_pt) * 100000.0 > 10.5:
                    continue
                dot_in = r_meta["ux"] * in_ex + r_meta["uy"] * in_ey
                if abs(dot_in) < 0.72:
                    continue
                if not r_meta["oneway"]:
                    saw_twoway = True
                elif dot_in > 0.0:
                    saw_inward = True
                else:
                    saw_outward = True
            if not saw_twoway and saw_outward and not saw_inward:
                continue  # Outgoing one-way leg: no stop bar!
            if not saw_twoway and saw_inward and not saw_outward:
                leg_oneway_mode = "oneway_in"

        full_span = _clip_ray_px(sb_mid_x, sb_mid_y, r_ux, r_uy, corridor_u, inset_px=6.0, max_half_px=175.0)
        if full_span is None:
            continue
        (fx0, fy0), (fx1, fy1) = full_span
        if leg_oneway_mode == "oneway_in":
            sb_half = LineString([(fx0, fy0), (fx1, fy1)])
        else:
            sb_half = LineString([(0.5 * (fx0 + fx1), 0.5 * (fy0 + fy1)), (fx1, fy1)])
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
            "aerial_source": "boulder_2024_3in",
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
  [tot.n, "Boulder Intersections", ""],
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
  o.textContent = `${{i + 1}}. ${{c.name}} (cw:${{c.counts.crosswalk}}, bz:${{c.counts.bike_crosswalk}}, sb:${{c.counts.stop_bar}})`;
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
      const isMed = (poly.kind === "median" || poly.kind === "island");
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
  document.getElementById("leftTitle").textContent = c.name;
  document.getElementById("confTag").textContent = `conf ${{Math.round(c.confidence * 100)}}%`;
  document.getElementById("aerialImg").src = showCv ? c.cv_uri : c.aerial_uri;
  document.getElementById("chips").innerHTML =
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
    btn.innerHTML = `<div class="mini-name">${{it.name}}</div><div class="mini-meta">cw:${{it.counts.crosswalk}} bz:${{it.counts.bike_crosswalk}} mz:${{it.counts.bike_merge_zone}} bx:${{it.counts.bike_box}}</div>`;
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch extract Boulder 2024 aerial intersection markings")
    parser.add_argument("--limit", type=int, default=25, help="Max intersections to process (0 = all)")
    parser.add_argument("--all", action="store_true", help="Process all discovered Boulder bike intersections")
    parser.add_argument("--out", default=DEFAULT_OUT_PATH, help="Output GeoJSON path (default: backend/aerial_markings.json)")
    parser.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR, help="Local cache dir for fetched 2024 aerial PNGs")
    parser.add_argument("--qc-html", default=None, help="Optional path to write interactive visual QC HTML sheet")
    args = parser.parse_args()

    print("Loading DRCOG 2024 pavement polygons & Boulder GIS bike network...")
    pavement_features = load_pavement_features(DEFAULT_PAVEMENT_PATH)
    pave_idx = build_pavement_index(pavement_features)
    bike_idx = build_bike_lane_index(os.path.join(BACKEND_DIR, "boulder_bike_stress_data.json"))

    boulder_osm = os.path.join(BACKEND_DIR, "boulder_osm_data.json")
    print("Building OSM crosswalk & one-way indices...")
    osm_markings, _ = build_road_markings_features(pavement_features, osm_paths=[boulder_osm], aerial_markings_path=None)
    osm_cw_idx = build_osm_crosswalk_index(osm_markings)
    osm_oneway_idx = build_osm_oneway_index(boulder_osm)

    candidates = discover_boulder_bike_intersections(boulder_osm, bike_idx, pave_idx)
    print(f"Discovered {len(candidates)} Boulder bike-corridor arterial/collector intersections.")

    limit = 0 if args.all else int(args.limit)
    batch = candidates if limit <= 0 else candidates[:limit]
    print(f"Extracting top {len(batch)} intersections (cache: {args.cache_dir})...")

    qc_dir = os.path.join(os.path.dirname(os.path.abspath(args.qc_html)), "qc_overlays") if args.qc_html else None
    intersections_out: list[dict] = []
    features_out: list[dict] = []
    qc_cards: list[dict] = []
    # Cross-intersection dedupe index: mark_kind -> list of (lon, lat) midpoints already emitted
    seen_midpoints: dict[str, list[tuple[float, float]]] = defaultdict(list)
    mx_dedupe = 111320.0 * math.cos(math.radians(40.015))
    my_dedupe = 110540.0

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

    for i, inter in enumerate(batch, start=1):
        try:
            res = extract_intersection_geojson(
                inter,
                pave_idx,
                bike_idx,
                osm_cw_idx,
                args.cache_dir,
                osm_oneway_idx=osm_oneway_idx,
                qc_out_dir=qc_dir,
            )
        except Exception as exc:
            print(f"  [{i}/{len(batch)}] SKIP {inter['name']}: {exc}")
            continue
        if res is None:
            print(f"  [{i}/{len(batch)}] SKIP {inter['name']} (insufficient aerial evidence)")
            continue
        meta = res["intersection"]
        deduped_feats: list[dict] = []
        new_midpoints: list[tuple[str, tuple[float, float]]] = []
        for feat in res["features"]:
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
        for mk, mp in new_midpoints:
            seen_midpoints[mk].append(mp)
        if not deduped_feats:
            continue
        intersections_out.append(meta)
        features_out.extend(deduped_feats)
        if res["qc_card"]:
            qc_cards.append(res["qc_card"])
        c = meta["counts"]
        print(
            f"  [{i}/{len(batch)}] OK   {inter['name']:36s} "
            f"cw={c['crosswalk']} bz={c['bike_crosswalk']} mz={c['bike_merge_zone']} "
            f"box={c['bike_box']} pc={c['protected_corner']} sb={c['stop_bar']} (conf={meta['confidence']})"
        )

    payload = {
        "type": "FeatureCollection",
        "metadata": {
            "version": 1,
            "source": "boulder_2024_3in_aerial",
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

    if args.qc_html and qc_cards:
        write_qc_html(qc_cards, args.qc_html)
        print(f"Wrote visual QC sheet: {args.qc_html} ({len(qc_cards)} intersections)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
