#!/usr/bin/env python3
"""Prototype: Extract high-detail road & bike markings from 2024 3-inch Boulder aerials.

Demonstrates an intersection-centric pipeline that combines:
  1. City of Boulder 2024 3-inch aerial orthophotos (MapServer /export, public, leaf-off)
  2. Surveyed DRCOG 2024 edge-of-pavement polygons (backend/drcog_pavement_polygons.json)
  3. Current OSM-derived road markings (backend/tile_pipeline/road_markings.py)

Extracts:
  - Green bike boxes / protected corner bike aprons
  - Green dashed bike zebra crossings ("elephant's feet" / conflict crossrides)
  - Green bike lane segments
  - Continental / zebra crosswalks (exact bar geometry + centerline)
  - White transverse stop bars
  - Painted turn-lane arrows (location + heuristic arrow classification)

Writes per-intersection JSON, CV diagnostic PNGs, and a self-contained interactive
Before-vs-After HTML report comparing our current OSM+DRCOG map against the
aerial-augmented vector map.
"""

from __future__ import annotations

import argparse
import base64
from collections import deque
import io
import json
import math
import os
import sys
import urllib.request

import numpy as np
from PIL import Image, ImageDraw
from shapely.geometry import LineString, Polygon, box, shape
from shapely.ops import unary_union

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from tile_pipeline.pavement import DEFAULT_PAVEMENT_PATH, load_pavement_features
from tile_pipeline.road_markings import build_road_markings_features

BOULDER_AERIAL_EXPORT_URL = (
    "https://gis.bouldercolorado.gov/ags_svr1/rest/services/raster/"
    "2024_Aerial_City_of_Boulder_State_Plane/MapServer/export"
)

DEFAULT_INTERSECTIONS = [
    {
        "slug": "30th_colorado",
        "name": "30th St & Colorado Ave",
        "subtitle": "Dutch-style protected intersection — corner refuge islands, curved bikeways & 4 bike crossings",
        "lat": 40.007412,
        "lon": -105.253421,
    },
    {
        "slug": "folsom_arapahoe",
        "name": "Folsom St & Arapahoe Ave",
        "subtitle": "Green bike box, 2 green bike crossings, multi-lane turn pockets & crosswalks",
        "lat": 40.014626,
        "lon": -105.263103,
    },
    {
        "slug": "30th_arapahoe",
        "name": "30th St & Arapahoe Ave",
        "subtitle": "Wide multi-lane arterial with 2 long green bike crossings, slip lanes & stop bars",
        "lat": 40.014640,
        "lon": -105.253771,
    },
    {
        "slug": "folsom_pearl",
        "name": "Folsom St & Pearl St",
        "subtitle": "Skewed intersection (~12° Pearl alignment) with green bike crossings & crosswalks",
        "lat": 40.021341,
        "lon": -105.263153,
    },
]

# --- Web Mercator / pixel coordinate projection helpers ---

ORIGIN_SHIFT = 20037508.342789244


def lonlat_to_3857(lon: float, lat: float) -> tuple[float, float]:
    x = lon * ORIGIN_SHIFT / 180.0
    y = math.log(math.tan((90.0 + lat) * math.pi / 360.0)) / (math.pi / 180.0)
    y = y * ORIGIN_SHIFT / 180.0
    return x, y


def epsg3857_to_lonlat(x: float, y: float) -> tuple[float, float]:
    lon = (x / ORIGIN_SHIFT) * 180.0
    lat = (y / ORIGIN_SHIFT) * 180.0
    lat = 180.0 / math.pi * (2.0 * math.atan(math.exp(lat * math.pi / 180.0)) - math.pi / 2.0)
    return lon, lat


class CropProjection:
    """Exact affine mapping between pixel (col, row) and WGS84 (lon, lat) via EPSG:3857."""

    def __init__(self, center_lat: float, center_lon: float, ground_size_m: float = 76.8, img_size: int = 768):
        self.center_lat = center_lat
        self.center_lon = center_lon
        self.ground_size_m = ground_size_m
        self.img_size = img_size
        self.m_per_px = ground_size_m / float(img_size)
        self.cx, self.cy = lonlat_to_3857(center_lon, center_lat)
        self.cos_lat = math.cos(math.radians(center_lat))
        self.half_3857 = (ground_size_m * 0.5) / self.cos_lat
        self.min_x = self.cx - self.half_3857
        self.max_x = self.cx + self.half_3857
        self.min_y = self.cy - self.half_3857
        self.max_y = self.cy + self.half_3857
        self.min_lon, self.min_lat = epsg3857_to_lonlat(self.min_x, self.min_y)
        self.max_lon, self.max_lat = epsg3857_to_lonlat(self.max_x, self.max_y)

    def lonlat_to_px(self, lon: float, lat: float) -> tuple[float, float]:
        x, y = lonlat_to_3857(lon, lat)
        u = (x - self.min_x) / (self.max_x - self.min_x) * self.img_size
        v = (self.max_y - y) / (self.max_y - self.min_y) * self.img_size
        return u, v

    def px_to_lonlat(self, u: float, v: float) -> tuple[float, float]:
        x = self.min_x + (u / self.img_size) * (self.max_x - self.min_x)
        y = self.max_y - (v / self.img_size) * (self.max_y - self.min_y)
        return epsg3857_to_lonlat(x, y)

    def bbox_3857_str(self) -> str:
        return f"{self.min_x:.3f},{self.min_y:.3f},{self.max_x:.3f},{self.max_y:.3f}"


# --- Pure-NumPy morphological & connected-component utilities ---

def box_mean(arr: np.ndarray, radius: int) -> np.ndarray:
    """Fast O(N) 2D box average via summed-area table (integral image)."""
    h, w = arr.shape
    padded = np.pad(arr.astype(np.float32), radius, mode="edge")
    csum = np.pad(padded, ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    k = 2 * radius + 1
    out = csum[k:, k:] - csum[:-k, k:] - csum[k:, :-k] + csum[:-k, :-k]
    return out / float(k * k)


def binary_dilate(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    if radius <= 0:
        return mask
    return box_mean(mask.astype(np.float32), radius) > 0.0


def binary_erode(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    if radius <= 0:
        return mask
    return box_mean(mask.astype(np.float32), radius) >= (1.0 - 1e-5)


def binary_open(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    return binary_dilate(binary_erode(mask, radius), radius)


def binary_close(mask: np.ndarray, radius: int = 1) -> np.ndarray:
    return binary_erode(binary_dilate(mask, radius), radius)


def connected_components(mask: np.ndarray, min_pixels: int = 12) -> list[dict]:
    """8-connected component extractor returning pixel coordinates and PCA geometry."""
    h, w = mask.shape
    visited = np.zeros((h, w), dtype=np.bool_)
    ys_all, xs_all = np.nonzero(mask)
    comps: list[dict] = []

    for sy, sx in zip(ys_all.tolist(), xs_all.tolist()):
        if visited[sy, sx]:
            continue
        q = deque([(sy, sx)])
        visited[sy, sx] = True
        pts_y: list[int] = []
        pts_x: list[int] = []
        while q:
            cy, cx = q.popleft()
            pts_y.append(cy)
            pts_x.append(cx)
            y0 = max(0, cy - 1)
            y1 = min(h - 1, cy + 1)
            x0 = max(0, cx - 1)
            x1 = min(w - 1, cx + 1)
            for ny in range(y0, y1 + 1):
                for nx in range(x0, x1 + 1):
                    if mask[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        q.append((ny, nx))

        n = len(pts_x)
        if n < min_pixels:
            continue
        xs = np.array(pts_x, dtype=np.float32)
        ys = np.array(pts_y, dtype=np.float32)
        mx = float(xs.mean())
        my = float(ys.mean())
        dx = xs - mx
        dy = ys - my
        cov_xx = float((dx * dx).mean())
        cov_xy = float((dx * dy).mean())
        cov_yy = float((dy * dy).mean())
        # Principal axis angle in image coordinates (radians, [0, pi))
        angle = 0.5 * math.atan2(2.0 * cov_xy, cov_xx - cov_yy)
        ca, sa = math.cos(angle), math.sin(angle)
        u = dx * ca + dy * sa
        v = -dx * sa + dy * ca
        u_min, u_max = float(u.min()), float(u.max())
        v_min, v_max = float(v.min()), float(v.max())
        length = (u_max - u_min) + 1.0
        width = (v_max - v_min) + 1.0
        if width > length:
            length, width = width, length
            angle += math.pi * 0.5
            ca, sa = math.cos(angle), math.sin(angle)
            u = dx * ca + dy * sa
            v = -dx * sa + dy * ca
            u_min, u_max = float(u.min()), float(u.max())
            v_min, v_max = float(v.min()), float(v.max())

        # Normalize angle to [0, pi)
        angle = angle % math.pi
        ca, sa = math.cos(angle), math.sin(angle)
        # Recompute oriented bounding box corners in (x, y) pixel space
        corners = []
        for uu, vv in ((u_min, v_min), (u_max, v_min), (u_max, v_max), (u_min, v_max)):
            corners.append((mx + uu * ca - vv * sa, my + uu * sa + vv * ca))

        rect_area = max(1.0, length * width)
        rectangularity = float(n) / rect_area
        comps.append({
            "pixels": n,
            "cx": mx,
            "cy": my,
            "length_px": length,
            "width_px": width,
            "aspect": length / max(1.0, width),
            "angle": angle,
            "rectangularity": rectangularity,
            "corners_px": corners,
            "xs": xs,
            "ys": ys,
            "u_min": u_min,
            "u_max": u_max,
            "v_min": v_min,
            "v_max": v_max,
        })
    return comps


def angle_diff_rad(a: float, b: float) -> float:
    """Smallest angular difference modulo pi."""
    d = abs((a - b) % math.pi)
    return min(d, math.pi - d)


# --- Fetch & mask helpers ---

def fetch_or_load_aerial(slug: str, proj: CropProjection, out_dir: str) -> Image.Image:
    path = os.path.join(out_dir, f"{slug}_aerial.png")
    if not os.path.isfile(path):
        url = (
            f"{BOULDER_AERIAL_EXPORT_URL}"
            f"?bbox={proj.bbox_3857_str()}&bboxSR=3857&imageSR=3857"
            f"&size={proj.img_size},{proj.img_size}&format=png&f=image"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMapPrototype/1.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = resp.read()
        with open(path, "wb") as handle:
            handle.write(data)
    return Image.open(path).convert("RGB")


def rasterize_pavement_mask(
    pavement_features: list[dict],
    proj: CropProjection,
) -> tuple[np.ndarray, np.ndarray, list[dict]]:
    """Rasterize DRCOG corridor & median polygons into pixel masks + return clipped pixel rings."""
    clip_box = box(proj.min_lon - 0.0002, proj.min_lat - 0.0002, proj.max_lon + 0.0002, proj.max_lat + 0.0002)
    corridor_img = Image.new("L", (proj.img_size, proj.img_size), 0)
    median_img = Image.new("L", (proj.img_size, proj.img_size), 0)
    draw_corr = ImageDraw.Draw(corridor_img)
    draw_med = ImageDraw.Draw(median_img)
    local_polys: list[dict] = []

    def _draw_poly(draw_ctx, poly_geom, fill_val):
        ext = [proj.lonlat_to_px(lon, lat) for lon, lat in poly_geom.exterior.coords]
        draw_ctx.polygon(ext, fill=fill_val)
        for interior in poly_geom.interiors:
            hole = [proj.lonlat_to_px(lon, lat) for lon, lat in interior.coords]
            draw_ctx.polygon(hole, fill=0)

    def _geom_to_px_rings(poly_geom):
        rings = [[round(v, 1) for pt in poly_geom.exterior.coords for v in proj.lonlat_to_px(pt[0], pt[1])]]
        holes = [
            [round(v, 1) for pt in interior.coords for v in proj.lonlat_to_px(pt[0], pt[1])]
            for interior in poly_geom.interiors
        ]
        return rings[0], holes

    for feat in pavement_features:
        geom = feat.get("geometry")
        if not geom:
            continue
        props = feat.get("properties") or {}
        pave_kind = props.get("pave_kind", "corridor")
        # Quick bbox reject via first coordinate
        coords = geom.get("coordinates")
        if not coords:
            continue
        shp = shape(geom)
        if not shp.intersects(clip_box):
            continue
        clipped = shp.intersection(clip_box)
        if clipped.is_empty:
            continue
        geoms = [clipped] if clipped.geom_type == "Polygon" else (
            list(clipped.geoms) if clipped.geom_type == "MultiPolygon" else []
        )
        for pg in geoms:
            if pg.geom_type != "Polygon" or pg.is_empty:
                continue
            if pave_kind in ("median", "island"):
                _draw_poly(draw_med, pg, 255)
            else:
                _draw_poly(draw_corr, pg, 255)
            ext_px, holes_px = _geom_to_px_rings(pg)
            local_polys.append({"kind": pave_kind, "ext": ext_px, "holes": holes_px})

    corr_mask = np.array(corridor_img) > 0
    med_mask = np.array(median_img) > 0
    # 0.6 m curb buffer for road markings + 3.2 m apron buffer for protected corner bike boxes
    pavement_mask = binary_dilate(corr_mask, 6) & (~med_mask)
    apron_mask = binary_dilate(corr_mask, 32) & (~med_mask)
    return pavement_mask, apron_mask, local_polys


# --- Core CV Extraction ---

def extract_green_bike_features(
    rgb: np.ndarray,
    pavement_mask: np.ndarray,
    apron_mask: np.ndarray,
    m_per_px: float,
    *,
    strict_green: bool = False,
) -> dict:
    """Extract green bike boxes, green dashed bike crossings, and green bike lanes.

    When ``strict_green=True`` (used for regional DRCOG/DRAPP mosaics whose white paint can
    exhibit a slight ~4-5 ExG warm-green sensor bias), require stronger chromatic green excess
    (``G-R > 12.5``, ``G-B > 5.0``, ``ExG > 9.5``) so white stripes and shadowed curbs never
    false-trigger while genuine emerald-green thermoplastic bike markings are preserved.
    """
    r = rgb[:, :, 0].astype(np.float32)
    g = rgb[:, :, 1].astype(np.float32)
    b = rgb[:, :, 2].astype(np.float32)

    gr = g - r
    gb = g - b
    exg = g - 0.5 * (r + b)
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    bg_exg = box_mean(exg, 24)
    local_exg = exg - bg_exg

    # 1. Inside road pavement: excess-green + local-contrast excess-green catches both bright new
    #    green AND worn sage/turquoise dashes while rejecting neutral white crosswalk paint.
    if strict_green:
        green_in_road = (
            pavement_mask
            & (gr > 12.5)
            & (exg > 9.5)
            & (local_exg > 7.5)
            & (gb > 5.0)
            & (g > 105.0)
            & (lum < 192.0)
            & (r > 72.0)
        )
    else:
        green_in_road = (
            pavement_mask
            & (gr > 6.5)
            & (exg > 2.2)
            & (local_exg > 2.8)
            & (gb > -6.0)
            & (g > 96.0)
            & (lum < 192.0)
            & (r > 72.0)
        )
    # 2. Protected intersection corner aprons (just outside curb polygons, e.g., 30th & Colorado):
    #    require bright, distinct thermoplastic green so dark winter lawn grass (G~75) is 100% rejected
    green_corner_apron = (
        apron_mask
        & (~pavement_mask)
        & (gr > 13.5)
        & (gb > 8.0)
        & (exg > 11.0)
        & (g > 132.0)
        & (lum < 205.0)
        & (r > 95.0)
    )
    green_raw = green_in_road | green_corner_apron
    # Clean salt-and-pepper noise without merging separate crossing dashes (dashes are ~10-18 px apart)
    green_clean = binary_open(green_raw, 1)
    green_clean = binary_close(green_clean, 1)

    comps = connected_components(green_clean, min_pixels=14)

    dash_candidates: list[dict] = []
    large_patches: list[dict] = []

    for c in comps:
        area_m2 = c["pixels"] * (m_per_px ** 2)
        len_m = c["length_px"] * m_per_px
        wid_m = c["width_px"] * m_per_px

        # Compact green dash block (typical bike zebra crossing dash: ~0.5-0.8m x 1.0-2.2m;
        # slightly relaxed lower bound preserves shadowed dashes while >=3 collinear dash RANSAC prevents noise)
        if 0.14 <= area_m2 <= 3.6 and 0.45 <= len_m <= 3.4 and 0.25 <= wid_m <= 2.1:
            dash_candidates.append(c)
        elif area_m2 > 3.6:
            large_patches.append(c)

    # Cluster dash candidates into aligned green bike zebra crossings ("elephant's feet")
    used_dash = [False] * len(dash_candidates)
    bike_crossings: list[dict] = []

    # Graph adjacency: two green dashes belong to the same crossing (or adjacent parallel crossing
    # to be peeled by RANSAC below) if center-to-center distance is 0.9-4.8 m.
    n_d = len(dash_candidates)
    adj: list[list[int]] = [[] for _ in range(n_d)]
    for i in range(n_d):
        ci = dash_candidates[i]
        for j in range(i + 1, n_d):
            cj = dash_candidates[j]
            dist_m = math.hypot(ci["cx"] - cj["cx"], ci["cy"] - cj["cy"]) * m_per_px
            if 0.9 <= dist_m <= 4.8:
                adj[i].append(j)
                adj[j].append(i)

    for i in range(n_d):
        if used_dash[i]:
            continue
        # BFS cluster
        q = deque([i])
        used_dash[i] = True
        cluster_idx = []
        while q:
            u = q.popleft()
            cluster_idx.append(u)
            for v in adj[u]:
                if not used_dash[v]:
                    used_dash[v] = True
                    q.append(v)

        if len(cluster_idx) < 3:
            continue

        # Peel collinear lines via RANSAC so both L-shaped protected intersections AND
        # parallel dual green crossrides (e.g. contraflow + northbound 13th & Spruce) split cleanly.
        remaining = list(cluster_idx)
        while len(remaining) >= 3:
            # Pick best contiguous collinear run defined by pairs in remaining
            best_inliers: list[int] = []
            best_dir = (1.0, 0.0)
            best_err = float("inf")
            for a_i in range(len(remaining)):
                ca_d = dash_candidates[remaining[a_i]]
                for b_i in range(a_i + 1, len(remaining)):
                    cb_d = dash_candidates[remaining[b_i]]
                    vx = cb_d["cx"] - ca_d["cx"]
                    vy = cb_d["cy"] - ca_d["cy"]
                    L = math.hypot(vx, vy)
                    if L < 20.0:
                        continue
                    ux, uy = vx / L, vy / L
                    cand_pts: list[tuple[float, float, int]] = []
                    for r_idx in remaining:
                        cr = dash_candidates[r_idx]
                        perp_m = abs((cr["cx"] - ca_d["cx"]) * (-uy) + (cr["cy"] - ca_d["cy"]) * ux) * m_per_px
                        if perp_m <= 0.72:
                            t_r = (cr["cx"] - ca_d["cx"]) * ux + (cr["cy"] - ca_d["cy"]) * uy
                            cand_pts.append((t_r, perp_m, r_idx))
                    if len(cand_pts) < 3:
                        continue
                    cand_pts.sort(key=lambda item: item[0])
                    # Extract longest contiguous sub-run with gap <= 5.0 m
                    runs: list[list[tuple[float, float, int]]] = [[cand_pts[0]]]
                    for item in cand_pts[1:]:
                        if (item[0] - runs[-1][-1][0]) * m_per_px <= 5.0:
                            runs[-1].append(item)
                        else:
                            runs.append([item])
                    sub = max(runs, key=len)
                    if len(sub) < 3:
                        continue
                    mean_err = sum(x[1] for x in sub) / len(sub)
                    if (len(sub) > len(best_inliers)) or (
                        len(sub) == len(best_inliers) and mean_err < best_err
                    ):
                        best_inliers = [x[2] for x in sub]
                        best_dir = (ux, uy)
                        best_err = mean_err
            if len(best_inliers) < 3:
                break
            # Refit exact 2D PCA line over peeled inlier centroids
            in_pts = [(dash_candidates[k]["cx"], dash_candidates[k]["cy"]) for k in best_inliers]
            mx2 = sum(p[0] for p in in_pts) / len(in_pts)
            my2 = sum(p[1] for p in in_pts) / len(in_pts)
            sxx = sum((p[0] - mx2) ** 2 for p in in_pts)
            sxy = sum((p[0] - mx2) * (p[1] - my2) for p in in_pts)
            syy = sum((p[1] - my2) ** 2 for p in in_pts)
            pca_ang = 0.5 * math.atan2(2.0 * sxy, sxx - syy)
            ux, uy = math.cos(pca_ang), math.sin(pca_ang)
            if ux * best_dir[0] + uy * best_dir[1] < 0:
                ux, uy = -ux, -uy
            lat_devs_m = [abs((p[0] - mx2) * (-uy) + (p[1] - my2) * ux) * m_per_px for p in in_pts]
            ts = sorted(((p[0] - mx2) * ux + (p[1] - my2) * uy, k) for p, k in zip(in_pts, best_inliers))
            # Check gap continuity & lateral tightness along the peeled line
            t_vals = [t for t, _ in ts]
            span_line_m = (t_vals[-1] - t_vals[0]) * m_per_px
            max_gap_m = max((t_vals[k + 1] - t_vals[k]) * m_per_px for k in range(len(t_vals) - 1))
            if span_line_m >= 4.0 and max_gap_m <= 5.0 and (sum(lat_devs_m) / len(lat_devs_m)) <= 0.48:
                p0 = (mx2 + (t_vals[0] - 6.0) * ux, my2 + (t_vals[0] - 6.0) * uy)
                p1 = (mx2 + (t_vals[-1] + 6.0) * ux, my2 + (t_vals[-1] + 6.0) * uy)
                avg_w_m = float(np.median([
                    min(dash_candidates[k]["length_px"], dash_candidates[k]["width_px"]) * m_per_px
                    for _, k in ts
                ]))
                bike_crossings.append({
                    "kind": "bike_crossing",
                    "p0_px": [round(p0[0], 1), round(p0[1], 1)],
                    "p1_px": [round(p1[0], 1), round(p1[1], 1)],
                    "length_m": round(span_line_m + 1.2, 1),
                    "width_m": round(max(1.2, min(2.2, avg_w_m * 1.4)), 2),
                    "dash_count": len(ts),
                    "dashes_px": [
                        [[round(x, 1), round(y, 1)] for x, y in dash_candidates[k]["corners_px"]]
                        for _, k in ts
                    ],
                })
            inlier_set = set(best_inliers)
            remaining = [k for k in remaining if k not in inlier_set]

    # Classify large green patches as bike_box vs green_bike_lane
    bike_boxes: list[dict] = []
    green_lanes: list[dict] = []

    for c in large_patches:
        area_m2 = c["pixels"] * (m_per_px ** 2)
        len_m = c["length_px"] * m_per_px
        wid_m = c["width_px"] * m_per_px
        # Build simplified polygon from pixel convex hull / boundary
        pts_arr = np.column_stack([c["xs"], c["ys"]])
        # Subsample boundary pixels to build a clean Shapely polygon
        sub_mask = np.zeros_like(green_clean)
        sub_mask[c["ys"].astype(int), c["xs"].astype(int)] = True
        # Edge pixels only for fast contour polygon
        er = binary_erode(sub_mask, 1)
        edge_y, edge_x = np.nonzero(sub_mask & (~er))
        if len(edge_x) < 6:
            poly_px = [[round(x, 1), round(y, 1)] for x, y in c["corners_px"]]
        else:
            # Concave-friendly polygon via buffered union of 3x3 cells -> simplified
            from shapely.geometry import MultiPoint
            mp = MultiPoint([(float(x), float(y)) for x, y in zip(edge_x[::2], edge_y[::2])])
            hull = mp.convex_hull.simplify(2.5, preserve_topology=True)
            if hull.geom_type == "Polygon":
                poly_px = [[round(x, 1), round(y, 1)] for x, y in hull.exterior.coords[:-1]]
            else:
                poly_px = [[round(x, 1), round(y, 1)] for x, y in c["corners_px"]]

        # Protected corner bike box / advance bike box: wide (>= 1.85m) or compact rectangularity
        if wid_m >= 1.85 or (area_m2 >= 4.2 and c["aspect"] < 3.4):
            bike_boxes.append({
                "kind": "bike_box",
                "cx_px": round(c["cx"], 1),
                "cy_px": round(c["cy"], 1),
                "area_m2": round(area_m2, 1),
                "length_m": round(len_m, 1),
                "width_m": round(wid_m, 1),
                "poly_px": poly_px,
            })
        elif len_m >= 3.2 and wid_m >= 0.7:
            # Elongated green bike lane strip along curb
            ca, sa = math.cos(c["angle"]), math.sin(c["angle"])
            p0 = (c["cx"] + c["u_min"] * ca, c["cy"] + c["u_min"] * sa)
            p1 = (c["cx"] + c["u_max"] * ca, c["cy"] + c["u_max"] * sa)
            green_lanes.append({
                "kind": "green_bike_lane",
                "p0_px": [round(p0[0], 1), round(p0[1], 1)],
                "p1_px": [round(p1[0], 1), round(p1[1], 1)],
                "length_m": round(len_m, 1),
                "width_m": round(wid_m, 2),
                "poly_px": poly_px,
            })

    # Merge nearby bike boxes sliced by a thin signal-pole shadow (within 1.4 m)
    if len(bike_boxes) > 1:
        merged_boxes: list[dict] = []
        used_bb = [False] * len(bike_boxes)
        bb_polys = [Polygon(bb["poly_px"]) for bb in bike_boxes]
        for i in range(len(bike_boxes)):
            if used_bb[i]:
                continue
            used_bb[i] = True
            group_p = [bb_polys[i]]
            total_area = bike_boxes[i]["area_m2"]
            for j in range(i + 1, len(bike_boxes)):
                if not used_bb[j] and bb_polys[i].distance(bb_polys[j]) * m_per_px <= 1.4:
                    used_bb[j] = True
                    group_p.append(bb_polys[j])
                    total_area += bike_boxes[j]["area_m2"]
            u_poly = unary_union(group_p).convex_hull.simplify(2.5, preserve_topology=True)
            c_pt = u_poly.centroid
            poly_px = (
                [[round(x, 1), round(y, 1)] for x, y in u_poly.exterior.coords[:-1]]
                if u_poly.geom_type == "Polygon"
                else bike_boxes[i]["poly_px"]
            )
            merged_boxes.append({
                "kind": "bike_box",
                "cx_px": round(c_pt.x, 1),
                "cy_px": round(c_pt.y, 1),
                "area_m2": round(total_area, 1),
                "length_m": bike_boxes[i]["length_m"],
                "width_m": bike_boxes[i]["width_m"],
                "poly_px": poly_px,
            })
        bike_boxes = merged_boxes

    return {
        "bike_crossings": bike_crossings,
        "bike_boxes": bike_boxes,
        "green_lanes": green_lanes,
        "green_pixel_mask": green_clean,
    }


def extract_white_markings(
    rgb: np.ndarray,
    pavement_mask: np.ndarray,
    green_mask: np.ndarray,
    m_per_px: float,
) -> dict:
    """Extract continental zebra crosswalks, stop bars, and turn-lane arrow candidates."""
    r = rgb[:, :, 0].astype(np.float32)
    g = rgb[:, :, 1].astype(np.float32)
    b = rgb[:, :, 2].astype(np.float32)
    lum = 0.299 * r + 0.587 * g + 0.114 * b

    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    sat = (cmax - cmin) / np.maximum(cmax, 1.0)

    # Local asphalt background luminance (radius 18 px = 1.8 m) handles shadows & concrete transitions!
    bg_lum = box_mean(lum, 18)
    local_contrast = lum - bg_lum

    # Bright neutral white thermoplastic paint inside pavement, excluding green paint.
    # Adaptive contrast catches white bars painted on lighter concrete as well as dark asphalt.
    white_raw = (
        pavement_mask
        & (~binary_dilate(green_mask, 1))
        & (sat < 0.18)
        & (
            ((local_contrast > 20.0) & (lum > 136.0))
            | ((local_contrast > 13.5) & (lum > 178.0))
        )
    )
    white_clean = binary_open(white_raw, 1)

    # Morphological vehicle-roof filter: solid white car roofs (~1.6m x 3.5m) survive a radius-5 (1.1m)
    # erosion whereas painted turn arrows, stop bars, and crosswalk stripes (~0.25-0.65m thick) vanish!
    thick_white_vehicles = binary_dilate(binary_erode(white_clean, 5), 6)
    thin_white_paint = white_clean & (~thick_white_vehicles)

    comps = connected_components(white_clean, min_pixels=18)

    bar_candidates: list[dict] = []
    for c in comps:
        area_m2 = c["pixels"] * (m_per_px ** 2)
        len_m = c["length_px"] * m_per_px
        wid_m = c["width_px"] * m_per_px
        aspect = c["aspect"]
        rect = c["rectangularity"]

        # Continental / zebra crosswalk bar: ~1.5-4.6m long x ~0.36-1.15m wide, very rectangular
        # (longitudinal lane stripes are only ~0.12-0.25m wide, so >= 0.36m rejects them cleanly)
        if (
            1.45 <= len_m <= 4.6
            and 0.36 <= wid_m <= 1.15
            and 1.75 <= aspect <= 7.8
            and rect >= 0.56
            and 0.55 <= area_m2 <= 3.6
        ):
            bar_candidates.append(c)

    # Extract thin-stroke turn-arrow candidates from car-free thin_white_paint!
    # Also build a strict vehicle exclusion mask (dark car bodies/shadows + bright car hoods/roofs)
    dark_car_or_shadow = pavement_mask & (lum < 68.0)
    near_dark_vehicle = binary_dilate(dark_car_or_shadow, 14)
    thin_comps = connected_components(thin_white_paint, min_pixels=26)
    arrow_candidates: list[dict] = []
    for c in thin_comps:
        area_m2 = c["pixels"] * (m_per_px ** 2)
        len_m = c["length_px"] * m_per_px
        wid_m = c["width_px"] * m_per_px
        rect = c["rectangularity"]
        # Painted turn arrows: ~2.1-4.8m long x 0.65-2.3m wide, non-rectangular stroke shape (rect 0.16-0.46)
        if (
            2.1 <= len_m <= 4.8
            and 0.65 <= wid_m <= 2.3
            and 0.45 <= area_m2 <= 2.8
            and 0.16 <= rect <= 0.46
        ):
            cx_i, cy_i = int(round(c["cx"])), int(round(c["cy"]))
            # Reject if sitting on/adjacent to a dark vehicle body or deep shadow
            if near_dark_vehicle[cy_i, cx_i]:
                continue
            arrow_candidates.append(c)

    # --- Group crosswalk bars into continental crosswalk lines ---
    # Two bars belong to the same crosswalk if:
    #   - their major axes are nearly parallel (<= 17°)
    #   - their bar lengths are comparable (ratio >= 0.55)
    #   - the vector between their centroids steps across the bars (allowing up to ~38° skew for
    #     skewed intersections where bars are painted parallel to traffic lanes rather than
    #     perpendicular to the crosswalk centerline!)
    #   - their spacing is 0.8-3.4 m (covering 2x spacing if 1 bar is occluded by a car!)
    n_b = len(bar_candidates)
    adj: list[list[int]] = [[] for _ in range(n_b)]
    for i in range(n_b):
        bi = bar_candidates[i]
        for j in range(i + 1, n_b):
            bj = bar_candidates[j]
            if angle_diff_rad(bi["angle"], bj["angle"]) > math.radians(17.0):
                continue
            l_lo = min(bi["length_px"], bj["length_px"])
            l_hi = max(bi["length_px"], bj["length_px"])
            if l_hi > 0.0 and (l_lo / l_hi) < 0.55:
                continue
            dx = bj["cx"] - bi["cx"]
            dy = bj["cy"] - bi["cy"]
            dist_m = math.hypot(dx, dy) * m_per_px
            if not (0.8 <= dist_m <= 3.4):
                continue
            # Vector between centroids steps across bars, allowing up to ~38° skew (tan 38° ≈ 0.78)
            avg_ang = bi["angle"]
            ca, sa = math.cos(avg_ang), math.sin(avg_ang)
            along_bar_m = abs(dx * ca + dy * sa) * m_per_px
            across_bar_m = abs(-dx * sa + dy * ca) * m_per_px
            if across_bar_m >= 0.75 and along_bar_m <= max(1.10, 0.78 * across_bar_m):
                adj[i].append(j)
                adj[j].append(i)

    visited = [False] * n_b
    crosswalks: list[dict] = []
    used_as_cw_bar = set()
    h_cw, w_cw = white_clean.shape

    for i in range(n_b):
        if visited[i]:
            continue
        q = deque([i])
        visited[i] = True
        group = []
        while q:
            u = q.popleft()
            group.append(u)
            for v in adj[u]:
                if not visited[v]:
                    visited[v] = True
                    q.append(v)

        if len(group) < 3:
            continue

        # Peel collinear crosswalk runs via bar-centroid RANSAC + exact 2D PCA.
        # This recovers the TRUE crosswalk centerline angle on skewed intersections (e.g. Pearl St,
        # Walnut St, 9th & Canyon, Broadway) where zebra bars are parallel to travel lanes rather
        # than perpendicular to the crosswalk, AND splits bent crosswalks cleanly at the bend.
        remaining = list(group)
        while len(remaining) >= 3:
            best_sub: list[int] = []
            best_err = float("inf")
            for a_i in range(len(remaining)):
                ba = bar_candidates[remaining[a_i]]
                for b_i in range(a_i + 1, len(remaining)):
                    bb = bar_candidates[remaining[b_i]]
                    vx = bb["cx"] - ba["cx"]
                    vy = bb["cy"] - ba["cy"]
                    L = math.hypot(vx, vy)
                    if L < 14.0:
                        continue
                    ux_c, uy_c = vx / L, vy / L
                    cand_ang = math.atan2(uy_c, ux_c) % math.pi
                    s2_p = math.sin(2.0 * ba["angle"]) + math.sin(2.0 * bb["angle"])
                    c2_p = math.cos(2.0 * ba["angle"]) + math.cos(2.0 * bb["angle"])
                    pair_bar_ang = (0.5 * math.atan2(s2_p, c2_p)) % math.pi
                    if angle_diff_rad(cand_ang, (pair_bar_ang + math.pi * 0.5) % math.pi) > math.radians(38.0):
                        continue
                    cand_pts: list[tuple[float, float, int]] = []
                    for r_idx in remaining:
                        br = bar_candidates[r_idx]
                        perp_m = abs((br["cx"] - ba["cx"]) * (-uy_c) + (br["cy"] - ba["cy"]) * ux_c) * m_per_px
                        if perp_m <= 0.65:
                            t_r = (br["cx"] - ba["cx"]) * ux_c + (br["cy"] - ba["cy"]) * uy_c
                            cand_pts.append((t_r, perp_m, r_idx))
                    if len(cand_pts) < 3:
                        continue
                    cand_pts.sort(key=lambda item: item[0])
                    runs: list[list[tuple[float, float, int]]] = [[cand_pts[0]]]
                    for item in cand_pts[1:]:
                        if (item[0] - runs[-1][-1][0]) * m_per_px <= 4.8:
                            runs[-1].append(item)
                        else:
                            runs.append([item])
                    sub = max(runs, key=len)
                    if len(sub) < 3:
                        continue
                    mean_err = sum(x[1] for x in sub) / len(sub)
                    if (len(sub) > len(best_sub)) or (len(sub) == len(best_sub) and mean_err < best_err):
                        best_sub = [x[2] for x in sub]
                        best_err = mean_err

            if len(best_sub) < 3:
                break

            inlier_set = set(best_sub)
            remaining = [k for k in remaining if k not in inlier_set]

            # Exact 2D PCA over bar centroids -> true crosswalk centerline direction
            cxs = [bar_candidates[k]["cx"] for k in best_sub]
            cys = [bar_candidates[k]["cy"] for k in best_sub]
            mx = sum(cxs) / len(cxs)
            my = sum(cys) / len(cys)
            sxx = sum((x - mx) ** 2 for x in cxs)
            sxy = sum((x - mx) * (y - my) for x, y in zip(cxs, cys))
            syy = sum((y - my) ** 2 for y in cys)
            cross_ang = (0.5 * math.atan2(2.0 * sxy, sxx - syy)) % math.pi
            ux, uy = math.cos(cross_ang), math.sin(cross_ang)

            # Circular mean bar orientation for skew sanity guard
            s2 = sum(math.sin(2.0 * bar_candidates[k]["angle"]) for k in best_sub)
            c2 = sum(math.cos(2.0 * bar_candidates[k]["angle"]) for k in best_sub)
            bar_ang = (0.5 * math.atan2(s2, c2)) % math.pi
            if angle_diff_rad(cross_ang, (bar_ang + math.pi * 0.5) % math.pi) > math.radians(38.0):
                continue

            perp_errs_m = [
                abs((bar_candidates[k]["cx"] - mx) * (-uy) + (bar_candidates[k]["cy"] - my) * ux) * m_per_px
                for k in best_sub
            ]
            rms_perp_m = math.sqrt(sum(e * e for e in perp_errs_m) / len(perp_errs_m))
            if rms_perp_m > 0.48 or (len(best_sub) == 3 and max(perp_errs_m) > 0.38):
                continue

            ts = sorted(((bar_candidates[k]["cx"] - mx) * ux + (bar_candidates[k]["cy"] - my) * uy, k) for k in best_sub)
            bar_depth_m = float(np.median([bar_candidates[k]["length_px"] * m_per_px for _, k in ts]))
            bar_width_m = float(np.median([bar_candidates[k]["width_px"] * m_per_px for _, k in ts]))
            # Reject concrete-seam false positives at image edges (require >= 4 bars or crisp >= 2.0m zebra bars)
            if len(best_sub) == 3 and bar_depth_m < 2.0:
                continue
            # Reject edge-of-crop artifacts (e.g. asphalt/concrete seam at x=755)
            if mx < 40 or mx > w_cw - 40 or my < 40 or my > h_cw - 40:
                continue
            used_as_cw_bar.update(best_sub)

            t_min, t_max = ts[0][0], ts[-1][0]
            span_m = (t_max - t_min) * m_per_px

            pad_px = (bar_width_m * 0.6) / m_per_px
            p0 = (mx + (t_min - pad_px) * ux, my + (t_min - pad_px) * uy)
            p1 = (mx + (t_max + pad_px) * ux, my + (t_max + pad_px) * uy)

            crosswalks.append({
                "kind": "crosswalk",
                "p0_px": [round(p0[0], 1), round(p0[1], 1)],
                "p1_px": [round(p1[0], 1), round(p1[1], 1)],
                "length_m": round(span_m + bar_width_m * 1.2, 1),
                "bar_depth_m": round(bar_depth_m, 2),
                "bar_count": len(best_sub),
                "bars_px": [
                    [[round(x, 1), round(y, 1)] for x, y in bar_candidates[k]["corners_px"]]
                    for _, k in ts
                ],
                "bar_centroids_px": [
                    [round(bar_candidates[k]["cx"], 1), round(bar_candidates[k]["cy"], 1)]
                    for _, k in ts
                ],
                "cross_angle": cross_ang,
                "bar_angle": bar_ang,
            })

    # --- 1D Oriented Projection Stop-Bar Detector (upstream of each crosswalk) ---
    # Immune to stop bars T-joining longitudinal lane lines or partially occluded by stopped cars!
    stop_bars: list[dict] = []
    solid_lane_lines: list[dict] = []
    h_img, w_img = thin_white_paint.shape
    img_c = h_img * 0.5

    for cw in crosswalks:
        ux = math.cos(cw["cross_angle"])
        uy = math.sin(cw["cross_angle"])
        # Outward unit normal pointing AWAY from intersection center
        mx = 0.5 * (cw["p0_px"][0] + cw["p1_px"][0])
        my = 0.5 * (cw["p0_px"][1] + cw["p1_px"][1])
        nx, ny = -uy, ux
        if (mx - img_c) * nx + (my - img_c) * ny < 0:
            nx, ny = -nx, -ny

        half_span_px = 0.5 * math.hypot(cw["p1_px"][0] - cw["p0_px"][0], cw["p1_px"][1] - cw["p0_px"][1]) + 35.0
        n_s = int(round(2.0 * half_span_px))
        s_vals = np.linspace(-half_span_px, half_span_px, max(20, n_s))

        # Scan offsets 1.8 m .. 6.8 m upstream of the crosswalk centerline (step 0.2 m = 2 px)
        best_score = 0.0
        best_d_px = None
        best_runs: list[tuple[float, float]] = []
        d_start = int(round((cw["bar_depth_m"] * 0.5 + 0.9) / m_per_px))
        d_end = int(round((cw["bar_depth_m"] * 0.5 + 5.8) / m_per_px))
        for d_px in range(d_start, d_end + 1, 2):
            # Sample 3-pixel-thick band centered at d_px
            band_hits = np.zeros(len(s_vals), dtype=np.bool_)
            for dd in (-1, 0, 1):
                xs_s = np.rint(mx + s_vals * ux + (d_px + dd) * nx).astype(int)
                ys_s = np.rint(my + s_vals * uy + (d_px + dd) * ny).astype(int)
                valid = (xs_s >= 0) & (xs_s < w_img) & (ys_s >= 0) & (ys_s < h_img)
                hits = np.zeros(len(s_vals), dtype=np.bool_)
                hits[valid] = thin_white_paint[ys_s[valid], xs_s[valid]]
                band_hits |= hits
            # Find contiguous white runs (allowing <= 4 px small crack/gap)
            runs: list[tuple[float, float]] = []
            run_start = None
            gap = 0
            for idx_s, val in enumerate(band_hits.tolist()):
                if val:
                    if run_start is None:
                        run_start = idx_s
                    gap = 0
                else:
                    if run_start is not None:
                        gap += 1
                        if gap > 5:
                            run_end = idx_s - gap
                            if (run_end - run_start) * m_per_px >= 2.8:
                                runs.append((float(s_vals[run_start]), float(s_vals[run_end])))
                            run_start = None
                            gap = 0
            if run_start is not None:
                run_end = len(s_vals) - 1 - gap
                if (run_end - run_start) * m_per_px >= 2.8:
                    runs.append((float(s_vals[run_start]), float(s_vals[run_end])))

            total_len_m = sum((e - s) * m_per_px for s, e in runs)
            if total_len_m > best_score:
                best_score = total_len_m
                best_d_px = d_px
                best_runs = runs

        if best_d_px is not None and best_score >= 3.2:
            for s0, s1 in best_runs:
                p0 = (mx + s0 * ux + best_d_px * nx, my + s0 * uy + best_d_px * ny)
                p1 = (mx + s1 * ux + best_d_px * nx, my + s1 * uy + best_d_px * ny)
                stop_bars.append({
                    "kind": "stop_bar",
                    "p0_px": [round(p0[0], 1), round(p0[1], 1)],
                    "p1_px": [round(p1[0], 1), round(p1[1], 1)],
                    "length_m": round((s1 - s0) * m_per_px, 1),
                    "width_m": 0.45,
                })

    # --- Filter turn arrows: keep ones located 2m–24m upstream of a stop bar / crosswalk ---
    turn_arrows: list[dict] = []
    for c in arrow_candidates:
        # Must not overlap a crosswalk or sit inside the dead-center intersection box
        cx, cy = c["cx"], c["cy"]
        # Distance to nearest crosswalk
        best_cw = None
        best_dist = 999.0
        for cw in crosswalks:
            d = LineString([cw["p0_px"], cw["p1_px"]]).distance(
                LineString([(cx, cy), (cx + 0.1, cy + 0.1)])
            ) * m_per_px
            if d < best_dist:
                best_dist = d
                best_cw = cw
        if best_cw is None or not (3.0 <= best_dist <= 26.0):
            continue
        # Must be roughly perpendicular to crosswalk (aligned along travel lane)
        lane_ang = (best_cw["cross_angle"] + math.pi * 0.5) % math.pi
        if angle_diff_rad(c["angle"], lane_ang) > math.radians(32.0):
            continue
        # Must be OUTSIDE the intersection center (farther from image center than the crosswalk)
        img_c = rgb.shape[0] * 0.5
        cw_mid_x = 0.5 * (best_cw["p0_px"][0] + best_cw["p1_px"][0])
        cw_mid_y = 0.5 * (best_cw["p0_px"][1] + best_cw["p1_px"][1])
        if math.hypot(cx - img_c, cy - img_c) <= math.hypot(cw_mid_x - img_c, cw_mid_y - img_c) + 12.0:
            continue

        # Travel vector pointing TOWARD the crosswalk (direction of vehicle travel!)
        vx = cw_mid_x - cx
        vy = cw_mid_y - cy
        # Project onto lane_ang so bearing is snapped cleanly to lane direction
        lx, ly = math.cos(lane_ang), math.sin(lane_ang)
        if vx * lx + vy * ly < 0:
            lx, ly = -lx, -ly
        # Compass bearing (0=North, 90=East; image y increases South)
        bearing_deg = (math.degrees(math.atan2(lx, -ly)) + 360.0) % 360.0

        # Heuristic arrow head asymmetry along travel axis (lx, ly) and right-normal (-ly, lx):
        # Measure lateral centroid of front half (arrow head) vs rear half (stem)
        dx = c["xs"] - cx
        dy = c["ys"] - cy
        fwd = dx * lx + dy * ly
        right = dx * (-ly) + dy * lx
        front_mask = fwd > 0
        rear_mask = fwd <= 0
        lat_shift_m = 0.0
        if front_mask.any() and rear_mask.any():
            lat_shift_m = float(right[front_mask].mean() - right[rear_mask].mean()) * m_per_px
        width_m = float(right.max() - right.min()) * m_per_px

        if lat_shift_m < -0.16:
            arrow_icon = "turn_left"
        elif lat_shift_m > 0.16:
            arrow_icon = "turn_right"
        elif width_m > 1.35:
            arrow_icon = "turn_through_left" if lat_shift_m < 0 else "turn_through_right"
        else:
            arrow_icon = "turn_through"

        turn_arrows.append({
            "kind": "turn_arrow",
            "cx_px": round(cx, 1),
            "cy_px": round(cy, 1),
            "bearing_deg": round(bearing_deg, 1),
            "arrow_icon": arrow_icon,
            "width_m": round(width_m, 2),
            "length_m": round(c["length_px"] * m_per_px, 2),
            "corners_px": [[round(x, 1), round(y, 1)] for x, y in c["corners_px"]],
        })

    return {
        "crosswalks": crosswalks,
        "stop_bars": stop_bars,
        "solid_lane_lines": solid_lane_lines,
        "turn_arrows": turn_arrows,
        "bar_candidates_px": [
            {
                "cx": round(c["cx"], 1),
                "cy": round(c["cy"], 1),
                "angle": c["angle"],
                "length_m": round(c["length_px"] * m_per_px, 2),
            }
            for c in bar_candidates
        ],
    }


def extract_before_osm_markings(
    all_osm_markings: list[dict],
    proj: CropProjection,
) -> list[dict]:
    """Clip our real current road_markings.py features to the intersection crop in pixel coords."""
    clip_box = box(proj.min_lon, proj.min_lat, proj.max_lon, proj.max_lat)
    out: list[dict] = []
    for feat in all_osm_markings:
        geom = feat.get("geometry")
        if not geom:
            continue
        props = feat.get("properties") or {}
        kind = props.get("mark_kind") or props.get("marking_kind") or ""
        gtype = geom.get("type")
        if gtype == "Point":
            lon, lat = geom["coordinates"][:2]
            if not (proj.min_lon <= lon <= proj.max_lon and proj.min_lat <= lat <= proj.max_lat):
                continue
            u, v = proj.lonlat_to_px(lon, lat)
            out.append({
                "kind": kind,
                "type": "Point",
                "px": [round(u, 1), round(v, 1)],
                "arrow_icon": props.get("arrow_icon"),
                "arrow_bearing": props.get("arrow_bearing", 0.0),
            })
        elif gtype == "LineString":
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            # Fast bbox check
            lons = [p[0] for p in coords]
            lats = [p[1] for p in coords]
            if max(lons) < proj.min_lon or min(lons) > proj.max_lon or max(lats) < proj.min_lat or min(lats) > proj.max_lat:
                continue
            ls = LineString(coords).intersection(clip_box)
            if ls.is_empty:
                continue
            lines = [ls] if ls.geom_type == "LineString" else (
                list(ls.geoms) if ls.geom_type == "MultiLineString" else []
            )
            for sub in lines:
                if sub.geom_type != "LineString" or len(sub.coords) < 2:
                    continue
                pts = [[round(x, 1), round(y, 1)] for lon, lat in sub.coords for x, y in [proj.lonlat_to_px(lon, lat)]]
                out.append({
                    "kind": kind,
                    "type": "LineString",
                    "pts_px": pts,
                })
    return out


def render_cv_overlay_png(
    aerial_img: Image.Image,
    pavement_mask: np.ndarray,
    green_res: dict,
    white_res: dict,
    out_path: str,
) -> None:
    """Save a diagnostic overlay showing DRCOG pavement mask + CV extracted features."""
    base = aerial_img.convert("RGBA")
    arr = np.array(base)
    # Dim pixels outside DRCOG pavement mask so the curb mask boundary is immediately obvious
    outside = ~pavement_mask
    arr[outside, 0] = (arr[outside, 0] * 0.42).astype(np.uint8)
    arr[outside, 1] = (arr[outside, 1] * 0.42).astype(np.uint8)
    arr[outside, 2] = (arr[outside, 2] * 0.48).astype(np.uint8)
    overlay = Image.fromarray(arr, mode="RGBA")
    layer = Image.new("RGBA", overlay.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    # Green bike boxes
    for bb in green_res["bike_boxes"]:
        poly = [tuple(p) for p in bb["poly_px"]]
        if len(poly) >= 3:
            draw.polygon(poly, fill=(16, 185, 129, 105), outline=(52, 211, 153, 255), width=3)

    # Green bike lanes
    for gl in green_res["green_lanes"]:
        poly = [tuple(p) for p in gl["poly_px"]]
        if len(poly) >= 3:
            draw.polygon(poly, fill=(56, 189, 248, 80), outline=(56, 189, 248, 240), width=2)

    # Green bike crossings
    for bc in green_res["bike_crossings"]:
        for dash in bc["dashes_px"]:
            draw.polygon([tuple(p) for p in dash], fill=(16, 185, 129, 140), outline=(110, 231, 183, 255), width=2)
        draw.line([tuple(bc["p0_px"]), tuple(bc["p1_px"])], fill=(16, 185, 129, 230), width=3)

    # White crosswalks
    for cw in white_res["crosswalks"]:
        for bar in cw["bars_px"]:
            draw.polygon([tuple(p) for p in bar], fill=(250, 204, 21, 95), outline=(250, 204, 21, 240), width=2)
        draw.line([tuple(cw["p0_px"]), tuple(cw["p1_px"])], fill=(251, 191, 36, 220), width=2)

    # Stop bars
    for sb in white_res["stop_bars"]:
        draw.line([tuple(sb["p0_px"]), tuple(sb["p1_px"])], fill=(244, 63, 94, 255), width=5)

    # Turn arrows
    for ta in white_res["turn_arrows"]:
        cx, cy = ta["cx_px"], ta["cy_px"]
        r = 12
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(168, 85, 247, 140), outline=(216, 180, 254, 255), width=3)

    combined = Image.alpha_composite(overlay, layer).convert("RGB")
    combined.save(out_path)


def image_to_data_uri(img: Image.Image, max_size: int = 560, quality: int = 84) -> str:
    resized = img.resize((max_size, max_size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    resized.save(buf, format="JPEG", quality=quality, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def load_boulder_bike_lines(proj: CropProjection) -> list[dict]:
    """Load real City of Boulder bike-lane geometries intersecting the crop in pixel coords."""
    path = os.path.join(BACKEND_DIR, "boulder_bike_stress_data.json")
    if not os.path.isfile(path):
        return []
    if not hasattr(load_boulder_bike_lines, "_cache"):
        with open(path, "r", encoding="utf-8") as handle:
            load_boulder_bike_lines._cache = json.load(handle).get("features", [])
    clip_box = box(proj.min_lon - 0.0002, proj.min_lat - 0.0002, proj.max_lon + 0.0002, proj.max_lat + 0.0002)
    out: list[dict] = []
    for feat in load_boulder_bike_lines._cache:
        geom = feat.get("geometry")
        if not geom:
            continue
        props = feat.get("properties") or {}
        ftype = str(props.get("FACILITYTYPE") or "")
        if "bike lane" not in ftype.lower() and "protected" not in ftype.lower():
            continue
        shp = shape(geom)
        if not shp.intersects(clip_box):
            continue
        clipped = shp.intersection(clip_box)
        lines = [clipped] if clipped.geom_type == "LineString" else (
            list(clipped.geoms) if clipped.geom_type == "MultiLineString" else []
        )
        for ls in lines:
            if ls.geom_type != "LineString" or len(ls.coords) < 2:
                continue
            pts = [proj.lonlat_to_px(lon, lat) for lon, lat in ls.coords]
            if len(pts) >= 2:
                dx = pts[-1][0] - pts[0][0]
                dy = pts[-1][1] - pts[0][1]
                if math.hypot(dx, dy) < 10.0:
                    continue
                out.append({
                    "street": str(props.get("STREETNAME") or props.get("NAME") or ""),
                    "facility": ftype,
                    "protected": "protected" in ftype.lower(),
                    "angle": math.atan2(dy, dx) % math.pi,
                    "pts_px": [[round(x, 1), round(y, 1)] for x, y in pts],
                    "line": LineString(pts),
                })
    return out


def _build_pavement_shapely(local_polys: list[dict]) -> tuple[Polygon | None, Polygon | None]:
    corr_list = []
    med_list = []
    for p in local_polys:
        ext_flat = p["ext"]
        if len(ext_flat) < 6:
            continue
        ext_pts = [(ext_flat[i], ext_flat[i + 1]) for i in range(0, len(ext_flat), 2)]
        holes = [
            [(h[i], h[i + 1]) for i in range(0, len(h), 2)]
            for h in p.get("holes", [])
            if len(h) >= 6
        ]
        pg = Polygon(ext_pts, holes)
        if not pg.is_valid:
            pg = pg.buffer(0)
        if pg.is_empty:
            continue
        if p["kind"] in ("median", "island"):
            med_list.append(pg)
        else:
            corr_list.append(pg)
    corr_u = unary_union(corr_list) if corr_list else None
    med_u = unary_union(med_list) if med_list else None
    return corr_u, med_u


def _clip_ray_to_corridor(
    mx: float,
    my: float,
    ux: float,
    uy: float,
    corridor_u,
    inset_px: float = 6.0,
    max_half_px: float = 420.0,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Intersect an infinite line through (mx, my) along (ux, uy) with the DRCOG road corridor."""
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
    # Pick segment closest to (mx, my)
    from shapely.geometry import Point
    mp = Point(mx, my)
    best = min(segs, key=lambda s: s.distance(mp))
    if best.distance(mp) > 35.0 or best.length < 30.0:
        return None
    c0, c1 = best.coords[0], best.coords[-1]
    # Ensure ordering matches (ux, uy)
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


def reconstruct_parametric_infra(
    local_polys: list[dict],
    green_res: dict,
    white_res: dict,
    before_markings: list[dict],
    bike_lines: list[dict],
    m_per_px: float,
    img_size: int = 768,
) -> dict:
    """Reconstruct clean, complete parametric street & cycling infrastructure from lossy aerial CV + DRCOG curbs.

    Treats aerial CV detections as evidence/parameters to fit clean MUTCD/NACTO intersection geometry:
      1. Curb-to-curb continental crosswalks (filling vehicle/glare gaps & breaking cleanly around medians)
      2. Full-span green dashed bike zebra crossings across intersection throats (connected end-to-end)
      3. Connected curb-snapped approach bike lanes + dashed green/white car-bike merge/mixing zones
      4. Clean geometric green bike boxes & Dutch-style protected corner bike aprons
      5. Full-lane transverse stop bars cleanly spanning incoming motor-vehicle lanes
    """
    from shapely.geometry import Point

    corridor_u, median_u = _build_pavement_shapely(local_polys)
    img_c = img_size * 0.5
    center_pt = Point(img_c, img_c)

    # --- 1. Merge & complete crosswalks curb-to-curb ---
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
            mi_x = 0.5 * (ci["p0_px"][0] + ci["p1_px"][0])
            mi_y = 0.5 * (ci["p0_px"][1] + ci["p1_px"][1])
            mj_x = 0.5 * (cj["p0_px"][0] + cj["p1_px"][0])
            mj_y = 0.5 * (cj["p0_px"][1] + cj["p1_px"][1])
            # Perpendicular distance between crosswalk axes <= 3.5 m
            perp_m = abs((mj_x - mi_x) * (-uy) + (mj_y - mi_y) * ux) * m_per_px
            if perp_m <= 3.5:
                used_cw[j] = True
                pts.extend([cj["p0_px"], cj["p1_px"]])
                depths.append(cj["bar_depth_m"])
                bars += cj["bar_count"]

        mx = sum(p[0] for p in pts) / len(pts)
        my = sum(p[1] for p in pts) / len(pts)
        # Skip stray non-intersection edge stripes far from center (> 26m)
        if math.hypot(mx - img_c, my - img_c) * m_per_px > 26.5:
            continue
        # Bound ray reach so a skewed crosswalk or bike-crossing ray NEVER shoots straight down the cross street!
        # Max arterial crossing half-width in Boulder is ~16m (32m total curb-to-curb).
        span = _clip_ray_to_corridor(mx, my, ux, uy, corridor_u, inset_px=8.0, max_half_px=175.0)
        if span is None:
            continue
        (x0, y0), (x1, y1) = span
        # If the ray exited on an intersecting street mouth instead of a curb (length > 29m),
        # tighten symmetrically around detected crosswalk bars + 4.5m max curb padding.
        if math.hypot(x1 - x0, y1 - y0) * m_per_px > 29.0:
            ts_det = [(p[0] - mx) * ux + (p[1] - my) * uy for p in pts]
            t_lo = min(ts_det) - 45.0
            t_hi = max(ts_det) + 45.0
            # Clamp to [0..img_size] and corridor_u
            cand = LineString([(mx + t_lo * ux, my + t_lo * uy), (mx + t_hi * ux, my + t_hi * uy)])
            if corridor_u is not None:
                cand = cand.intersection(corridor_u.buffer(1.5))
                if cand.geom_type == "MultiLineString":
                    cand = max(cand.geoms, key=lambda g: g.length)
            if cand.geom_type == "LineString" and len(cand.coords) >= 2:
                x0, y0 = cand.coords[0]
                x1, y1 = cand.coords[-1]
        # Outward normal pointing AWAY from intersection center
        nx, ny = -uy, ux
        mid_x, mid_y = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        if (mid_x - img_c) * nx + (mid_y - img_c) * ny < 0:
            nx, ny = -nx, -ny

        # Split crosswalk around any raised median so zebra bars don't paint over concrete medians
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
            "bar_depth_m": round(max(2.2, min(3.2, float(np.median(depths)))), 2),
            "length_m": round(math.hypot(x1 - x0, y1 - y0) * m_per_px, 1),
            "segs_px": segs_px,
            "source": "aerial_completed",
        })

    # OSM fallback for any leg completely occluded by traffic in the aerial (e.g., Folsom & Arapahoe west leg)
    for m in before_markings:
        if m.get("kind") != "crosswalk" or m.get("type") != "LineString":
            continue
        pts = m["pts_px"]
        if len(pts) < 2:
            continue
        mx = 0.5 * (pts[0][0] + pts[-1][0])
        my = 0.5 * (pts[0][1] + pts[-1][1])
        if math.hypot(mx - img_c, my - img_c) * m_per_px > 24.0:
            continue
        ang = math.atan2(pts[-1][1] - pts[0][1], pts[-1][0] - pts[0][0]) % math.pi
        ux, uy = math.cos(ang), math.sin(ang)
        # Check if already covered by an aerial crosswalk on the same side/leg (use LineString distance!)
        osm_ls = LineString(pts)
        already = False
        for cw in merged_cws:
            if angle_diff_rad(ang, cw["angle"]) <= math.radians(26.0):
                cw_ls = LineString([cw["p0_px"], cw["p1_px"]])
                if osm_ls.distance(cw_ls) * m_per_px < 6.5:
                    already = True
                    break
        if already:
            continue
        # Bound ray reach so a skewed crosswalk or bike-crossing ray NEVER shoots straight down the cross street!
        # Max arterial crossing half-width in Boulder is ~16m (32m total curb-to-curb).
        span = _clip_ray_to_corridor(mx, my, ux, uy, corridor_u, inset_px=8.0, max_half_px=175.0)
        if span is None:
            continue
        (x0, y0), (x1, y1) = span
        # If the ray exited on an intersecting street mouth instead of a curb (length > 29m),
        # tighten symmetrically around detected crosswalk bars + 4.5m max curb padding.
        if math.hypot(x1 - x0, y1 - y0) * m_per_px > 29.0:
            ts_det = [(p[0] - mx) * ux + (p[1] - my) * uy for p in pts]
            t_lo = min(ts_det) - 45.0
            t_hi = max(ts_det) + 45.0
            # Clamp to [0..img_size] and corridor_u
            cand = LineString([(mx + t_lo * ux, my + t_lo * uy), (mx + t_hi * ux, my + t_hi * uy)])
            if corridor_u is not None:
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
        merged_cws.append({
            "p0_px": [round(x0, 1), round(y0, 1)],
            "p1_px": [round(x1, 1), round(y1, 1)],
            "mid_px": [round(mid_x, 1), round(mid_y, 1)],
            "ux": ux,
            "uy": uy,
            "nx": nx,
            "ny": ny,
            "angle": ang,
            "bar_depth_m": 2.6,
            "length_m": round(math.hypot(x1 - x0, y1 - y0) * m_per_px, 1),
            "segs_px": [[[round(x0, 1), round(y0, 1)], [round(x1, 1), round(y1, 1)]]],
            "source": "osm_curb_snapped",
        })

    # --- 2. Classify aerial green boxes: Dutch Protected Corner Sweeps vs True In-Road Advance Bike Boxes ---
    # A true "bike box" sits INSIDE the motor-vehicle carriageway upstream of a crosswalk (e.g. SB Folsom & Arapahoe).
    # Green paint wrapping OUTSIDE the curb at a protected intersection (e.g. 30th & Colorado) is a curved
    # protected corner bikeway sweeping around a raised corner refuge island — NOT a bike box!
    corner_sweeps: list[dict] = []
    approach_boxes: list[dict] = []
    for bb in green_res["bike_boxes"]:
        poly = Polygon(bb["poly_px"])
        if not poly.is_valid:
            poly = poly.buffer(0)
        in_frac = (poly.intersection(corridor_u).area / max(1.0, poly.area)) if corridor_u else 1.0
        if in_frac < 0.58:
            # Corner refuge island sits on the intersection-center side of the green sweep;
            # keep track of the corner centroid so we can stitch a smooth curved protected bikeway
            # *around the outside* of the raised corner island once perpendicular crossings are placed!
            c_pt = poly.centroid
            corner_sweeps.append({
                "cx_px": round(c_pt.x, 1),
                "cy_px": round(c_pt.y, 1),
                "poly": poly,
            })
        else:
            # True in-road advance green bike box inside an approach lane (immediately upstream of crosswalk!)
            best_cw = min(
                merged_cws,
                key=lambda cw: math.hypot(bb["cx_px"] - cw["mid_px"][0], bb["cy_px"] - cw["mid_px"][1]),
            ) if merged_cws else None
            if best_cw is not None:
                ux, uy = best_cw["ux"], best_cw["uy"]
                nx, ny = best_cw["nx"], best_cw["ny"]
                pts = bb["poly_px"]
                us = [(p[0] - best_cw["mid_px"][0]) * ux + (p[1] - best_cw["mid_px"][1]) * uy for p in pts]
                u_min, u_max = min(us), max(us)
                if (u_max - u_min) * m_per_px < 3.4:
                    mid_u = 0.5 * (u_min + u_max)
                    u_min = mid_u - 17.0
                    u_max = mid_u + 17.0
                d0 = (best_cw["bar_depth_m"] * 0.5 + 0.9) / m_per_px
                d1 = d0 + 4.2 / m_per_px
                rect = [
                    [round(best_cw["mid_px"][0] + u_min * ux + d0 * nx, 1), round(best_cw["mid_px"][1] + u_min * uy + d0 * ny, 1)],
                    [round(best_cw["mid_px"][0] + u_max * ux + d0 * nx, 1), round(best_cw["mid_px"][1] + u_max * uy + d0 * ny, 1)],
                    [round(best_cw["mid_px"][0] + u_max * ux + d1 * nx, 1), round(best_cw["mid_px"][1] + u_max * uy + d1 * ny, 1)],
                    [round(best_cw["mid_px"][0] + u_min * ux + d1 * nx, 1), round(best_cw["mid_px"][1] + u_min * uy + d1 * ny, 1)],
                ]
                rc_x = sum(p[0] for p in rect) / 4.0
                rc_y = sum(p[1] for p in rect) / 4.0
                approach_boxes.append({
                    "kind": "advance_bike_box",
                    "cx_px": round(rc_x, 1),
                    "cy_px": round(rc_y, 1),
                    "poly_px": rect,
                    "poly": Polygon(rect),
                    "cw_idx": merged_cws.index(best_cw),
                    "depth_end_px": d1,
                })

    # --- 3. Separate full-span Intersection Bike Crossings vs Approach Mixing/Merge Zones ---
    raw_bcs = list(green_res["bike_crossings"])
    throat_bcs: list[dict] = []
    merge_zones: list[dict] = []

    for bc in raw_bcs:
        p0, p1 = bc["p0_px"], bc["p1_px"]
        mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
        ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0]) % math.pi
        ux, uy = math.cos(ang), math.sin(ang)

        # Find nearest crosswalk with parallel orientation (<= 22 deg) whose span actually overlaps (mx, my)!
        # Requiring along-crosswalk projection overlap ensures approach-leg merge zones (outside the throat)
        # are NEVER swallowed by a parallel crosswalk on an adjacent leg!
        matched_cw = None
        best_perp = 999.0
        for cw in merged_cws:
            if angle_diff_rad(ang, cw["angle"]) <= math.radians(22.0):
                signed_out_m = ((mx - cw["mid_px"][0]) * cw["nx"] + (my - cw["mid_px"][1]) * cw["ny"]) * m_per_px
                along_m = abs((mx - cw["mid_px"][0]) * cw["ux"] + (my - cw["mid_px"][1]) * cw["uy"]) * m_per_px
                half_cw_m = 0.5 * cw["length_m"]
                if -10.5 <= signed_out_m <= 1.5 and along_m <= half_cw_m + 3.5 and abs(signed_out_m) < best_perp:
                    best_perp = abs(signed_out_m)
                    matched_cw = cw

        if matched_cw is not None:
            # Intersection-throat green bike zebra crossing!
            # Snap orientation cleanly parallel to its paired crosswalk and extend FULL-SPAN across throat!
            c_ux, c_uy = matched_cw["ux"], matched_cw["uy"]
            # Check if we already have a throat crossing paired with this same crosswalk -> merge!
            existing = next((t for t in throat_bcs if t["cw_ref"] is matched_cw), None)
            if existing is not None:
                continue
            # Offset inward from crosswalk centerline using actual aerial dash midpoint
            in_off_px = (mx - matched_cw["mid_px"][0]) * (-matched_cw["nx"]) + (my - matched_cw["mid_px"][1]) * (-matched_cw["ny"])
            in_off_px = max(22.0, min(92.0, in_off_px))
            base_x = matched_cw["mid_px"][0] - matched_cw["nx"] * in_off_px
            base_y = matched_cw["mid_px"][1] - matched_cw["ny"] * in_off_px

            # Extend full-span cleanly across the intersection throat, BOUNDED by the paired crosswalk's
            # curb-to-curb span (and any perpendicular crosswalks on the adjacent legs!) so a crossing
            # parallel to a cross street NEVER shoots down the cross street!
            t0 = (matched_cw["p0_px"][0] - base_x) * c_ux + (matched_cw["p0_px"][1] - base_y) * c_uy
            t1 = (matched_cw["p1_px"][0] - base_x) * c_ux + (matched_cw["p1_px"][1] - base_y) * c_uy
            if t0 > t1:
                t0, t1 = t1, t0
            # Also check perpendicular crosswalks (within 65-115 deg) to snap exact throat edges!
            perp_ts: list[float] = []
            for ocw in merged_cws:
                if ocw is matched_cw:
                    continue
                if angle_diff_rad(matched_cw["angle"], ocw["angle"]) >= math.radians(55.0):
                    # Intersect bike crossing line (base + t * c_u) with ocw line (ocw.mid + s * ocw.u)
                    ou_x, ou_y = ocw["ux"], ocw["uy"]
                    det = c_ux * (-ou_y) - c_uy * (-ou_x)
                    if abs(det) > 1e-4:
                        rhs_x = ocw["mid_px"][0] - base_x
                        rhs_y = ocw["mid_px"][1] - base_y
                        t_hit = (rhs_x * (-ou_y) - rhs_y * (-ou_x)) / det
                        if abs(t_hit) < 260.0:
                            perp_ts.append(t_hit)
            if len(perp_ts) >= 2:
                # Snap cleanly right up to the inner edge of both perpendicular crosswalks!
                p_lo = min(perp_ts) + 14.0
                p_hi = max(perp_ts) - 14.0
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
                "nx": matched_cw["nx"],
                "ny": matched_cw["ny"],
                "width_m": 1.65,
                "length_m": round(math.hypot(sx1 - sx0, sy1 - sy0) * m_per_px, 1),
                "cw_ref": matched_cw,
            })
        else:
            # Approach-leg green conflict/merge dashes (perpendicular to crosswalk, upstream on approach)!
            # Extend smoothly from the nearest crosswalk/intersection edge outward toward the crop boundary
            # while staying inside DRCOG corridor!
            out_dx, out_dy = ux, uy
            if (mx - img_c) * out_dx + (my - img_c) * out_dy < 0:
                out_dx, out_dy = -out_dx, -out_dy
            # Start near the upstream side of the nearest perpendicular crosswalk or raw start
            t_vals = [(p0[0] - mx) * out_dx + (p0[1] - my) * out_dy, (p1[0] - mx) * out_dx + (p1[1] - my) * out_dy]
            t_in = min(t_vals) - 22.0
            t_out = max(t_vals) + 120.0
            raw_line = LineString([
                (mx + t_in * out_dx, my + t_in * out_dy),
                (mx + t_out * out_dx, my + t_out * out_dy),
            ])
            # Clip to corridor_u and crop bounds [4..764]
            crop_poly = box(4, 4, img_size - 4, img_size - 4)
            clipped = raw_line.intersection(corridor_u.intersection(crop_poly)) if corridor_u else raw_line.intersection(crop_poly)
            segs = [clipped] if clipped.geom_type == "LineString" else (
                [g for g in clipped.geoms if g.geom_type == "LineString"]
                if clipped.geom_type in ("MultiLineString", "GeometryCollection")
                else []
            )
            if segs:
                mp = Point(mx, my)
                best = min(segs, key=lambda s: s.distance(mp))
                c0, c1 = best.coords[0], best.coords[-1]
                merge_zones.append({
                    "p0_px": [round(c0[0], 1), round(c0[1], 1)],
                    "p1_px": [round(c1[0], 1), round(c1[1], 1)],
                    "ux": out_dx,
                    "uy": out_dy,
                    "width_m": 1.6,
                    "length_m": round(best.length * m_per_px, 1),
                    "has_merge_dashes": True,
                })

    # --- 3b. Reconstruct Dutch Protected Corner Sweeps & Refuge Islands (e.g. 30th & Colorado) ---
    # When two perpendicular green bike crossings meet near a corner_sweep, stitch a smooth curved
    # protected bikeway arc *around the outside* of the raised corner refuge island (never covering the island!).
    protected_corners: list[dict] = []
    if len(corner_sweeps) >= 2 and len(throat_bcs) >= 2:
        for i in range(len(throat_bcs)):
            for j in range(i + 1, len(throat_bcs)):
                bi = throat_bcs[i]
                bj = throat_bcs[j]
                if angle_diff_rad(math.atan2(bi["uy"], bi["ux"]) % math.pi, math.atan2(bj["uy"], bj["ux"]) % math.pi) < math.radians(55.0):
                    continue
                # Find the closest pair of endpoints between bi and bj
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
                # Confirm there is an aerial corner sweep near this corner
                if not any(math.hypot(cs["cx_px"] - mid_c[0], cs["cy_px"] - mid_c[1]) * m_per_px < 10.0 for cs in corner_sweeps):
                    continue
                # Compute intersection point of the two bike-crossing lines (= outer corner apex!)
                # Solve pi + t * di = pj + s * dj
                di = (-bi["ux"], -bi["uy"]) if ei_idx == 0 else (bi["ux"], bi["uy"])
                dj = (-bj["ux"], -bj["uy"]) if ej_idx == 0 else (bj["ux"], bj["uy"])
                det = di[0] * (-dj[1]) - di[1] * (-dj[0])
                if abs(det) < 1e-4:
                    continue
                rhs_x, rhs_y = pj[0] - pi[0], pj[1] - pi[1]
                t_val = (rhs_x * (-dj[1]) - rhs_y * (-dj[0])) / det
                apex_x = pi[0] + t_val * di[0]
                apex_y = pi[1] + t_val * di[1]
                # Quadratic Bezier sweeping cleanly around the OUTSIDE of the corner island
                curve_pts = []
                for k in range(9):
                    u = k / 8.0
                    om = 1.0 - u
                    qx = om * om * pi[0] + 2.0 * om * u * apex_x + u * u * pj[0]
                    qy = om * om * pi[1] + 2.0 * om * u * apex_y + u * u * pj[1]
                    curve_pts.append([round(qx, 1), round(qy, 1)])
                # Compute the raised corner refuge island tucked cleanly on the INSIDE (toward img_c) of the arc
                # Midpoint of curve pushed inward toward intersection center by ~3.2 m
                in_vx = img_c - apex_x
                in_vy = img_c - apex_y
                in_len = max(1.0, math.hypot(in_vx, in_vy))
                in_ux, in_uy = in_vx / in_len, in_vy / in_len
                # Teardrop island between (pi, pj) and inward vertex
                in_pt = [round(mid_c[0] + in_ux * 22.0, 1), round(mid_c[1] + in_uy * 22.0, 1)]
                island_poly = Polygon([
                    (pi[0] + in_ux * 10.0, pi[1] + in_uy * 10.0),
                    (pj[0] + in_ux * 10.0, pj[1] + in_uy * 10.0),
                    (in_pt[0], in_pt[1]),
                ]).buffer(8.0, join_style=1).simplify(1.5)
                if corridor_u is not None:
                    # Clip island cleanly to the corner curb area so it doesn't poke into travel lanes
                    island_poly = island_poly.difference(corridor_u.buffer(-16.0))
                isl_pts = []
                if island_poly.geom_type == "Polygon" and not island_poly.is_empty:
                    isl_pts = [[round(x, 1), round(y, 1)] for x, y in island_poly.exterior.coords[:-1]]
                protected_corners.append({
                    "curve_px": curve_pts,
                    "apex_px": [round(apex_x, 1), round(apex_y, 1)],
                    "island_px": isl_pts,
                })

    # --- 4. Connect bike crossings to continuous curb-snapped Approach Bike Lanes & Merge Zones ---
    connected_bike_lanes: list[dict] = []
    has_protected = any(bl["protected"] for bl in bike_lines)

    # Helper to check if an outward ray from (ex, ey) along (dx, dy) aligns with a real Boulder bike corridor
    # and return the exact street bearing so protected bikeways run strictly parallel to their street curb!
    def _matches_bike_corridor(ex: float, ey: float, dx: float, dy: float) -> tuple[bool, bool, tuple[float, float]]:
        ang = math.atan2(dy, dx) % math.pi
        probe = LineString([(ex, ey), (ex + 180.0 * dx, ey + 180.0 * dy)])
        best_bl = None
        best_d = 999.0
        for bl in bike_lines:
            if angle_diff_rad(ang, bl["angle"]) <= math.radians(26.0):
                d_m = bl["line"].distance(probe) * m_per_px
                if d_m <= 16.0 and d_m < best_d:
                    best_d = d_m
                    best_bl = bl
        if best_bl is None:
            return False, False, (dx, dy)
        # Snap outward unit vector to the matched street's true bearing (keeping outward sign!)
        bx, by = math.cos(best_bl["angle"]), math.sin(best_bl["angle"])
        if bx * dx + by * dy < 0:
            bx, by = -bx, -by
        return True, best_bl["protected"], (bx, by)

    def _trace_curb_bike_lane(ex: float, ey: float, dx: float, dy: float, is_protected: bool) -> dict | None:
        """Trace a clean bike lane outward from (ex, ey) along (dx, dy) to the crop border."""
        # Sample every 35 px along (dx, dy) from start to crop edge, keeping lane snapped inside right curb
        # or smoothly aligned with the bike crossing endpoint!
        crop_poly = box(2, 2, img_size - 2, img_size - 2)
        if is_protected:
            # Protected bikeways run cleanly parallel to the DRCOG outer curb (~1.8 m outside the curb edge!)
            rx, ry = -dy, dx
            # Pick outward-from-road lateral direction (the side AWAY from corridor_u)
            lat_dir = 1.0
            if corridor_u is not None:
                p_test = Point(ex + 50.0 * dx, ey + 50.0 * dy)
                d_plus = corridor_u.distance(Point(p_test.x + 25.0 * rx, p_test.y + 25.0 * ry))
                d_minus = corridor_u.distance(Point(p_test.x - 25.0 * rx, p_test.y - 25.0 * ry))
                lat_dir = 1.0 if d_plus >= d_minus else -1.0
            nx_out, ny_out = lat_dir * rx, lat_dir * ry
            pts_px: list[list[float]] = [[round(ex, 1), round(ey, 1)]]
            for s_px in range(36, 440, 32):
                px = ex + s_px * dx
                py = ey + s_px * dy
                if not (2 <= px <= img_size - 2 and 2 <= py <= img_size - 2):
                    seg = LineString([pts_px[-1], (px, py)]).intersection(crop_poly)
                    if seg.geom_type == "LineString" and len(seg.coords) >= 2:
                        pts_px.append([round(seg.coords[-1][0], 1), round(seg.coords[-1][1], 1)])
                    break
                # Snap laterally to stay ~18 px (1.8 m) outside DRCOG corridor curb!
                if corridor_u is not None:
                    # Cast inward/outward to find exact curb edge along (nx_out, ny_out)
                    curb_s = None
                    for off in range(-60, 70, 3):
                        q_in = corridor_u.contains(Point(px + off * nx_out, py + off * ny_out))
                        q_out = corridor_u.contains(Point(px + (off + 3) * nx_out, py + (off + 3) * ny_out))
                        if q_in and not q_out:
                            curb_s = off + 1.5
                            break
                    if curb_s is not None:
                        px = px + (curb_s + 18.0) * nx_out
                        py = py + (curb_s + 18.0) * ny_out
                if 1 <= px <= img_size - 1 and 1 <= py <= img_size - 1:
                    pts_px.append([round(px, 1), round(py, 1)])
            if len(pts_px) < 2:
                return None
            return {
                "pts_px": pts_px,
                "style": "protected",
                "width_m": 1.85,
                "has_merge_dashes": False,
            }

        # On-street bike lane: trace along (dx, dy) inside corridor_u, checking if a right-turn flare opens
        # to the right of the bike lane (creating a car-bike dashed merge zone!)
        rx, ry = -dy, dx  # right-hand normal of outward vector? Check sign against curb side!
        # Find which lateral side of (ex, ey) is closer to the corridor boundary (the curb)
        lat_plus = 0.0
        lat_minus = 0.0
        if corridor_u is not None:
            for step in range(4, 90, 4):
                if not corridor_u.contains(Point(ex + step * rx, ey + step * ry)):
                    lat_plus = step * m_per_px
                    break
            for step in range(4, 90, 4):
                if not corridor_u.contains(Point(ex - step * rx, ey - step * ry)):
                    lat_minus = step * m_per_px
                    break
        curb_sign = 1.0 if (lat_plus > 0 and (lat_minus == 0 or lat_plus <= lat_minus)) else -1.0
        cx_n, cy_n = curb_sign * rx, curb_sign * ry

        # Check if this lane already overlaps an aerial merge_zone or aerial green_lane
        probe_line = LineString([(ex + 10 * dx, ey + 10 * dy), (ex + 240 * dx, ey + 240 * dy)])
        has_aerial_merge = any(
            LineString([mz["p0_px"], mz["p1_px"]]).distance(probe_line) * m_per_px <= 2.6
            for mz in merge_zones
        )
        has_aerial_green = any(
            LineString([gl["p0_px"], gl["p1_px"]]).distance(probe_line) * m_per_px <= 2.6
            for gl in green_res["green_lanes"]
        )

        # Trace outward across the crosswalk and up the approach leg to the crop border,
        # measuring outer curb distance to detect right-turn flares / car-bike merge zones!
        pts_px: list[list[float]] = []
        curb_dists: list[float] = []
        for s_px in range(0, 440, 24):
            px = ex + s_px * dx
            py = ey + s_px * dy
            if not (2 <= px <= img_size - 2 and 2 <= py <= img_size - 2):
                if pts_px:
                    seg = LineString([pts_px[-1], (px, py)]).intersection(crop_poly)
                    if seg.geom_type == "LineString" and len(seg.coords) >= 2:
                        pts_px.append([round(seg.coords[-1][0], 1), round(seg.coords[-1][1], 1)])
                break
            in_road = (corridor_u is None) or corridor_u.buffer(8.0).contains(Point(px, py))
            if not in_road:
                # Allow bridging briefly past a curved corner curb right at the throat (s_px <= 90)
                if s_px <= 96:
                    continue
                if len(pts_px) >= 2:
                    break
                continue
            cd = 9.0
            if corridor_u is not None:
                for step in range(2, 120, 3):
                    if not corridor_u.contains(Point(px + step * cx_n, py + step * cy_n)):
                        cd = step * m_per_px
                        break
            curb_dists.append(cd)
            pts_px.append([round(px, 1), round(py, 1)])

        if len(pts_px) < 2:
            return None
        # Check if this lane sits on the INCOMING right-hand side of its approach leg
        # (travel vector = (-dx, -dy); incoming side has curb on the RIGHT of (-dx, -dy) = (dy, -dx))
        incoming_curb_dot = cx_n * dy + cy_n * (-dx)
        is_incoming = incoming_curb_dot > 0.3
        # If aerial detected conflict dashes OR a right-turn lane/flare opens outside the bike lane
        # on an incoming approach, render as a dashed green/white car-bike merge zone!
        is_pocket_merge = has_aerial_merge or (is_incoming and len(curb_dists) >= 3 and min(curb_dists[1:4]) >= 2.3)
        style = "merge_zone" if is_pocket_merge else ("green_lane" if has_aerial_green else "bike_lane")
        return {
            "pts_px": pts_px,
            "style": style,
            "width_m": 1.6,
            "has_merge_dashes": is_pocket_merge,
        }

    # Connect every endpoint of every reconstructed intersection bike crossing outward into its bike lane!
    seen_approaches: list[tuple[float, float]] = []
    for bc in throat_bcs:
        # The bike crossing connects two perpendicular legs! The bike lane continues ALONG bc's axis (ux, uy)
        # outward from p0 (along -ux, -uy) and outward from p1 (along +ux, +uy)!
        for ep, (dx, dy) in [
            (bc["p0_px"], (-bc["ux"], -bc["uy"])),
            (bc["p1_px"], (bc["ux"], bc["uy"])),
        ]:
            # Avoid duplicate lanes on the same approach side
            if any(math.hypot(ep[0] - sx, ep[1] - sy) * m_per_px < 3.0 for sx, sy in seen_approaches):
                continue
            ok, is_prot, (adx, ady) = _matches_bike_corridor(ep[0], ep[1], dx, dy)
            if not ok and not has_protected:
                continue
            lane = _trace_curb_bike_lane(ep[0], ep[1], adx, ady, is_prot or (has_protected and len(corner_sweeps) >= 3))
            if lane is not None:
                seen_approaches.append((ep[0], ep[1]))
                connected_bike_lanes.append(lane)

    # Also add any remaining standalone aerial merge zones that weren't already covered by a connected lane
    for mz in merge_zones:
        ml = LineString([mz["p0_px"], mz["p1_px"]])
        already = any(
            LineString(cl["pts_px"]).distance(ml) * m_per_px <= 2.5
            for cl in connected_bike_lanes
        )
        if not already:
            connected_bike_lanes.append({
                "pts_px": [mz["p0_px"], mz["p1_px"]],
                "style": "merge_zone",
                "width_m": 1.6,
                "has_merge_dashes": True,
            })

    # --- 5. Parametric Full-Lane Stop Bars (spanning incoming travel lanes cleanly) ---
    param_stop_bars: list[dict] = []
    for idx_cw, cw in enumerate(merged_cws):
        ux, uy = cw["ux"], cw["uy"]
        nx, ny = cw["nx"], cw["ny"]
        # Determine incoming half of the roadway (right-hand traffic approaching intersection:
        # travel vector is (-nx, -ny), so RIGHT side of incoming traffic is along (ny, -nx)!)
        # Project cw endpoints onto the right-hand incoming direction r_in = (ny, -nx):
        rx_in, ry_in = ny, -nx
        if ux * rx_in + uy * ry_in < 0:
            r_ux, r_uy = -ux, -uy
        else:
            r_ux, r_uy = ux, uy

        # Measure setback from aerial stop bars if present, else default (or behind advance bike box!)
        adv_box = next((ab for ab in approach_boxes if ab["cw_idx"] == idx_cw), None)
        setback_px = (cw["bar_depth_m"] * 0.5 + 2.1) / m_per_px
        if adv_box is not None:
            setback_px = adv_box["depth_end_px"] + 4.0
        else:
            # Check aerial stop bars near this crosswalk
            cw_line = LineString([cw["p0_px"], cw["p1_px"]])
            best_d = None
            for sb in white_res["stop_bars"]:
                sbl = LineString([sb["p0_px"], sb["p1_px"]])
                d_px = cw_line.distance(sbl)
                if 14.0 <= d_px <= 70.0:
                    sb_mx = 0.5 * (sb["p0_px"][0] + sb["p1_px"][0])
                    sb_my = 0.5 * (sb["p0_px"][1] + sb["p1_px"][1])
                    if (sb_mx - cw["mid_px"][0]) * nx + (sb_my - cw["mid_px"][1]) * ny > 8.0:
                        best_d = d_px
                        break
            if best_d is not None:
                setback_px = best_d

        sb_mid_x = cw["mid_px"][0] + nx * setback_px
        sb_mid_y = cw["mid_px"][1] + ny * setback_px
        full_span = _clip_ray_to_corridor(sb_mid_x, sb_mid_y, r_ux, r_uy, corridor_u, inset_px=6.0)
        if full_span is None:
            continue
        (fx0, fy0), (fx1, fy1) = full_span
        # Incoming lanes occupy the right-hand half (from centerline/median midpoint to (fx1, fy1)!)
        # Check if a median splits this stop bar -> start right at the median's right edge!
        mid_s = (0.5 * (fx0 + fx1), 0.5 * (fy0 + fy1))
        sb_half = LineString([mid_s, (fx1, fy1)])
        if median_u is not None and sb_half.intersects(median_u):
            diff = sb_half.difference(median_u.buffer(3.0))
            parts = [diff] if diff.geom_type == "LineString" else (
                [g for g in diff.geoms if g.geom_type == "LineString"]
                if diff.geom_type in ("MultiLineString", "GeometryCollection")
                else []
            )
            if parts:
                sb_half = max(parts, key=lambda g: g.length)
        if sb_half.length * m_per_px >= 3.2:
            param_stop_bars.append({
                "p0_px": [round(sb_half.coords[0][0], 1), round(sb_half.coords[0][1], 1)],
                "p1_px": [round(sb_half.coords[-1][0], 1), round(sb_half.coords[-1][1], 1)],
                "length_m": round(sb_half.length * m_per_px, 1),
            })

    return {
        "crosswalks": [
            {
                "p0_px": cw["p0_px"],
                "p1_px": cw["p1_px"],
                "bar_depth_m": cw["bar_depth_m"],
                "length_m": cw["length_m"],
                "segs_px": cw["segs_px"],
                "source": cw["source"],
            }
            for cw in merged_cws
        ],
        "bike_crossings": [
            {
                "p0_px": bc["p0_px"],
                "p1_px": bc["p1_px"],
                "width_m": bc["width_m"],
                "length_m": bc["length_m"],
            }
            for bc in throat_bcs
        ],
        "bike_boxes": [
            {k: v for k, v in b.items() if k not in ("poly", "cw_idx", "depth_end_px")}
            for b in approach_boxes
        ],
        "protected_corners": protected_corners,
        "bike_lanes": connected_bike_lanes,
        "stop_bars": param_stop_bars,
    }


def run_prototype(out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    print("Loading DRCOG 2024 pavement polygons...")
    pavement_features = load_pavement_features(DEFAULT_PAVEMENT_PATH)
    print(f"  Loaded {len(pavement_features)} pavement polygons")

    print("Running current OSM+DRCOG road_markings.py pipeline (Boulder)...")
    boulder_osm = os.path.join(BACKEND_DIR, "boulder_osm_data.json")
    osm_markings, osm_stats = build_road_markings_features(
        pavement_features,
        osm_paths=[boulder_osm],
    )
    print(f"  Generated {len(osm_markings)} current OSM markings: {osm_stats}")

    results = []
    for item in DEFAULT_INTERSECTIONS:
        slug = item["slug"]
        print(f"\nProcessing {item['name']} ({slug})...")
        proj = CropProjection(item["lat"], item["lon"], ground_size_m=76.8, img_size=768)
        aerial_img = fetch_or_load_aerial(slug, proj, out_dir)
        rgb = np.array(aerial_img)

        pavement_mask, strict_mask, local_polys = rasterize_pavement_mask(pavement_features, proj)
        green_res = extract_green_bike_features(rgb, pavement_mask, strict_mask, proj.m_per_px)
        white_res = extract_white_markings(rgb, pavement_mask, green_res["green_pixel_mask"], proj.m_per_px)
        before_markings = extract_before_osm_markings(osm_markings, proj)
        bike_lines = load_boulder_bike_lines(proj)
        parametric = reconstruct_parametric_infra(
            local_polys,
            green_res,
            white_res,
            before_markings,
            bike_lines,
            proj.m_per_px,
            img_size=proj.img_size,
        )

        cv_overlay_path = os.path.join(out_dir, f"{slug}_cv_overlay.png")
        render_cv_overlay_png(aerial_img, pavement_mask, green_res, white_res, cv_overlay_path)

        before_cw = sum(1 for m in before_markings if m["kind"] == "crosswalk")
        before_bcw = sum(1 for m in before_markings if m["kind"] == "bike_crosswalk")
        before_arrows = sum(1 for m in before_markings if m["kind"] == "turn_arrow")

        summary = {
            "before": {
                "crosswalks": before_cw,
                "bike_crossings": before_bcw,
                "bike_boxes": 0,
                "stop_bars": 0,
                "merge_zones": 0,
                "turn_arrows": before_arrows,
            },
            "aerial_detected": {
                "crosswalks": len(parametric["crosswalks"]),
                "crosswalk_bars": sum(cw["bar_count"] for cw in white_res["crosswalks"]),
                "bike_crossings": len(parametric["bike_crossings"]),
                "bike_boxes": len(parametric["bike_boxes"]),
                "bike_lanes": len(parametric["bike_lanes"]),
                "merge_zones": sum(1 for bl in parametric["bike_lanes"] if bl.get("has_merge_dashes")),
                "stop_bars": len(parametric["stop_bars"]),
                "turn_arrows": len(white_res["turn_arrows"]),
            },
        }
        print(f"  BEFORE (OSM+DRCOG): {summary['before']}")
        print(f"  PARAMETRIC INFRA  : {summary['aerial_detected']}")

        results.append({
            "slug": slug,
            "name": item["name"],
            "subtitle": item["subtitle"],
            "lat": item["lat"],
            "lon": item["lon"],
            "img_size": proj.img_size,
            "m_per_px": proj.m_per_px,
            "aerial_data_uri": image_to_data_uri(aerial_img, max_size=500, quality=80),
            "cv_overlay_data_uri": image_to_data_uri(Image.open(cv_overlay_path), max_size=500, quality=82),
            "pavement_polys": local_polys,
            "before_markings": before_markings,
            "parametric": parametric,
            "aerial": {
                "bike_crossings": green_res["bike_crossings"],
                "bike_boxes": green_res["bike_boxes"],
                "green_lanes": green_res["green_lanes"],
                "crosswalks": [
                    {k: v for k, v in cw.items() if k != "cross_angle"}
                    for cw in white_res["crosswalks"]
                ],
                "stop_bars": white_res["stop_bars"],
                "turn_arrows": white_res["turn_arrows"],
            },
            "summary": summary,
        })

    payload = {"intersections": results}
    json_path = os.path.join(out_dir, "prototype_results.json")
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    print(f"\nWrote {json_path}")

    html_path = os.path.join(out_dir, "aerial_prototype_report.html")
    write_interactive_html_report(payload, html_path)
    print(f"Wrote {html_path}")
    return payload


def write_interactive_html_report(payload: dict, html_path: str) -> None:
    """Write a self-contained T3-themed interactive Before vs After HTML showcase."""
    # Keep JSON compact so the entire HTML stays well within inline render limits
    data_json = json.dumps(payload, separators=(",", ":"))
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>2024 Boulder Aerial Markings Prototype</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background: transparent;
    color: var(--foreground, #e5e7eb);
    font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif);
    font-size: 13px;
    line-height: 1.45;
  }}
  .wrap {{
    display: flex;
    flex-direction: column;
    gap: 12px;
    width: 100%;
  }}
  .toolbar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }}
  .tabs {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .tab {{
    appearance: none;
    border: 1px solid var(--border, rgba(148,163,184,0.28));
    background: var(--card, rgba(30,41,59,0.55));
    color: var(--foreground, #e5e7eb);
    padding: 5px 10px;
    border-radius: var(--radius, 8px);
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    transition: border-color .15s, background .15s;
  }}
  .tab:hover {{ border-color: var(--primary, #38bdf8); }}
  .tab.active {{
    background: var(--primary, #0ea5e9);
    color: var(--primary-foreground, #ffffff);
    border-color: var(--primary, #0ea5e9);
  }}
  .controls {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    font-size: 11.5px;
    color: var(--muted-foreground, #94a3b8);
  }}
  .pill-group {{
    display: inline-flex;
    border: 1px solid var(--border, rgba(148,163,184,0.28));
    border-radius: var(--radius, 8px);
    overflow: hidden;
  }}
  .pill {{
    appearance: none;
    border: 0;
    background: transparent;
    color: var(--muted-foreground, #94a3b8);
    padding: 4px 9px;
    font-size: 11.5px;
    font-weight: 500;
    cursor: pointer;
  }}
  .pill.active {{
    background: var(--secondary, rgba(148,163,184,0.2));
    color: var(--foreground, #f8fafc);
  }}
  .slider-wrap {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }}
  .slider-wrap input[type=range] {{
    width: 74px;
    accent-color: var(--primary, #10b981);
  }}
  .subtitle-bar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 12px;
    background: var(--card, rgba(30,41,59,0.5));
    border: 1px solid var(--border, rgba(148,163,184,0.22));
    border-radius: var(--radius, 8px);
  }}
  .subtitle-title {{
    font-weight: 600;
    font-size: 13px;
    color: var(--foreground, #f8fafc);
  }}
  .subtitle-desc {{
    font-size: 11.5px;
    color: var(--muted-foreground, #94a3b8);
  }}
  .badges {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .badge {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    border: 1px solid var(--border, rgba(148,163,184,0.24));
    background: var(--secondary, rgba(15,23,42,0.45));
    color: var(--foreground, #e2e8f0);
  }}
  .dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    display: inline-block;
  }}
  .panels {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(215px, 1fr));
    gap: 10px;
  }}
  .panel {{
    background: var(--card, rgba(30,41,59,0.45));
    border: 1px solid var(--border, rgba(148,163,184,0.22));
    border-radius: var(--radius, 8px);
    padding: 10px;
    display: flex;
    flex-direction: column;
    gap: 7px;
  }}
  .panel-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }}
  .panel-title {{
    font-size: 12px;
    font-weight: 600;
    color: var(--foreground, #f8fafc);
  }}
  .panel-tag {{
    font-size: 10.5px;
    font-weight: 600;
    padding: 1px 6px;
    border-radius: 4px;
    background: var(--secondary, rgba(148,163,184,0.18));
    color: var(--muted-foreground, #94a3b8);
  }}
  .panel-tag.after {{
    background: rgba(16, 185, 129, 0.18);
    color: var(--success, #10b981);
  }}
  .canvas-box {{
    position: relative;
    width: 100%;
    aspect-ratio: 1 / 1;
    border-radius: calc(var(--radius, 8px) - 2px);
    overflow: hidden;
    border: 1px solid var(--border, rgba(148,163,184,0.2));
    background: #111827;
  }}
  .canvas-box img, .canvas-box canvas {{
    display: block;
    width: 100%;
    height: 100%;
    object-fit: cover;
  }}
  .panel-foot {{
    font-size: 11px;
    color: var(--muted-foreground, #94a3b8);
  }}
  .legend {{
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    padding: 8px 12px;
    background: var(--card, rgba(30,41,59,0.45));
    border: 1px solid var(--border, rgba(148,163,184,0.22));
    border-radius: var(--radius, 8px);
    font-size: 11px;
    color: var(--muted-foreground, #94a3b8);
  }}
  .leg-item {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }}
  .swatch {{
    width: 14px;
    height: 8px;
    border-radius: 2px;
    display: inline-block;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 11.5px;
    background: var(--card, rgba(30,41,59,0.45));
    border: 1px solid var(--border, rgba(148,163,184,0.22));
    border-radius: var(--radius, 8px);
    overflow: hidden;
  }}
  th, td {{
    padding: 6px 8px;
    text-align: left;
    border-bottom: 1px solid var(--border, rgba(148,163,184,0.16));
  }}
  th {{
    font-weight: 600;
    color: var(--muted-foreground, #94a3b8);
    font-size: 10.5px;
    text-transform: uppercase;
    letter-spacing: 0.03em;
  }}
  tr:last-child td {{ border-bottom: 0; }}
  tr.row-active td {{ background: rgba(16, 185, 129, 0.08); }}
  .num {{ font-family: var(--font-mono, ui-monospace, monospace); text-align: right; }}
  .gain {{ color: var(--success, #10b981); font-weight: 600; }}
  .zero {{ color: var(--muted-foreground, #64748b); }}
</style>
</head>
<body>
<div class="wrap">
  <div class="toolbar">
    <div class="tabs" id="tabs"></div>
    <div class="controls">
      <div class="pill-group" title="After map reconstruction mode">
        <button class="pill active" id="btnModeParam" data-mode="parametric">Parametric Infra</button>
        <button class="pill" id="btnModeRaw" data-mode="raw">Raw CV</button>
      </div>
      <div class="pill-group" title="Aerial panel view">
        <button class="pill active" id="btnAerialCv" data-aerial="cv">CV Overlay</button>
        <button class="pill" id="btnAerialRaw" data-aerial="raw">Raw Aerial</button>
      </div>
      <div class="pill-group" title="Vector map style">
        <button class="pill active" id="btnDark" data-theme="dark">Dark Map</button>
        <button class="pill" id="btnLight" data-theme="daylight">Daylight</button>
      </div>
      <label class="slider-wrap" title="Blend 2024 aerial under the vector maps to check alignment">
        <span>Aerial underlay</span>
        <input type="range" id="underlaySlider" min="0" max="55" value="0" />
        <span id="underlayPct">0%</span>
      </label>
    </div>
  </div>

  <div class="subtitle-bar">
    <div>
      <div class="subtitle-title" id="intTitle"></div>
      <div class="subtitle-desc" id="intSub"></div>
    </div>
    <div class="badges" id="intBadges"></div>
  </div>

  <div class="panels">
    <div class="panel">
      <div class="panel-head">
        <span class="panel-title">1. 2024 3-in Boulder Aerial</span>
        <span class="panel-tag" id="aerialTag">DRCOG Mask + CV</span>
      </div>
      <div class="canvas-box">
        <img id="aerialImg" alt="2024 3-inch Boulder aerial crop" />
      </div>
      <div class="panel-foot" id="aerialFoot">0.10 m/px orthophoto clipped to DRCOG 2024 curbs.</div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <span class="panel-title">2. Before — Current Vector Map</span>
        <span class="panel-tag">OSM + DRCOG</span>
      </div>
      <div class="canvas-box">
        <canvas id="beforeCanvas" width="768" height="768"></canvas>
      </div>
      <div class="panel-foot" id="beforeFoot">Current road_markings.py output from OSM tags.</div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <span class="panel-title">3. After — Reconstructed Vector Map</span>
        <span class="panel-tag after" id="afterTag">Parametric Infra</span>
      </div>
      <div class="canvas-box">
        <canvas id="afterCanvas" width="768" height="768"></canvas>
      </div>
      <div class="panel-foot" id="afterFoot">Curb-to-curb crossings, connected bike lanes, car-bike merge zones &amp; stop bars.</div>
    </div>
  </div>

  <div class="legend">
    <span class="leg-item"><span class="swatch" style="background:repeating-linear-gradient(90deg,#10b981 0 5px,transparent 5px 8px)"></span>Full-span green bike zebra</span>
    <span class="leg-item"><span class="swatch" style="background:rgba(16,185,129,0.45);border-top:2px dashed #e2e8f0;border-bottom:2px dashed #e2e8f0"></span>Car-bike dashed merge zone</span>
    <span class="leg-item"><span class="swatch" style="background:#10b981;border:1px solid #34d399"></span>In-road bike box / protected bikeway</span>
    <span class="leg-item"><span class="swatch" style="background:rgba(56,189,248,0.45);border:1px solid #38bdf8"></span>Connected bike lane</span>
    <span class="leg-item"><span class="swatch" style="background:repeating-linear-gradient(90deg,#e2e8f0 0 3px,transparent 3px 6px)"></span>Curb-to-curb crosswalk</span>
    <span class="leg-item"><span class="swatch" style="background:#f8fafc;height:3px"></span>Full-lane stop bar</span>
  </div>

  <table>
    <thead>
      <tr>
        <th>Boulder Intersection</th>
        <th class="num">Crosswalks<br/>(OSM → Recon)</th>
        <th class="num">Bike Crossings<br/>(OSM → Recon)</th>
        <th class="num">In-Road Boxes<br/>(OSM → Recon)</th>
        <th class="num">Merge Zones<br/>(OSM → Recon)</th>
        <th class="num">Stop Bars<br/>(OSM → Recon)</th>
      </tr>
    </thead>
    <tbody id="summaryBody"></tbody>
  </table>
</div>

<script>
const DATA = {data_json};

const PALETTES = {{
  dark: {{
    bg: "#11161f",
    corridor: "#1e222a",
    corridorStroke: "#454e5e",
    median: "#2b313c",
    medianStroke: "#4b5563",
    yellow: "#d9a441",
    laneDash: "#94a3b8",
    laneSolid: "#cbd5e1",
    crosswalkOsm: "#94a3b8",
    crosswalkAerial: "#e2e8f0",
    stopBar: "#f1f5f9",
    bikeCross: "#10b981",
    bikeBoxFill: "rgba(16, 185, 129, 0.42)",
    bikeBoxStroke: "#34d399",
    bikeLaneFill: "rgba(16, 185, 129, 0.32)",
    bikeLaneStroke: "#38bdf8",
    arrow: "#cbd5e1",
  }},
  daylight: {{
    bg: "#e5e7eb",
    corridor: "#ffffff",
    corridorStroke: "#cbd5e1",
    median: "#dcfce7",
    medianStroke: "#86efac",
    yellow: "#d97706",
    laneDash: "#94a3b8",
    laneSolid: "#64748b",
    crosswalkOsm: "#64748b",
    crosswalkAerial: "#475569",
    stopBar: "#334155",
    bikeCross: "#059669",
    bikeBoxFill: "rgba(16, 185, 129, 0.34)",
    bikeBoxStroke: "#059669",
    bikeLaneFill: "rgba(16, 185, 129, 0.25)",
    bikeLaneStroke: "#0284c7",
    arrow: "#475569",
  }}
}};

let activeIdx = 0;
let aerialMode = "cv";
let afterMode = "parametric";
let mapTheme = "dark";
let underlayAlpha = 0.0;
const loadedImgs = {{}};

function getImg(uri, cb) {{
  if (loadedImgs[uri]) {{
    if (loadedImgs[uri].complete) cb(loadedImgs[uri]);
    else loadedImgs[uri].addEventListener("load", () => cb(loadedImgs[uri]), {{ once: true }});
    return;
  }}
  const im = new Image();
  loadedImgs[uri] = im;
  im.onload = () => cb(im);
  im.src = uri;
}}

function drawArrowGlyph(ctx, x, y, bearingDeg, icon, color) {{
  ctx.save();
  ctx.translate(x, y);
  ctx.rotate((bearingDeg || 0) * Math.PI / 180);
  ctx.strokeStyle = color;
  ctx.fillStyle = color;
  ctx.lineWidth = 3.2;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  // Simple clean SDF-style directional arrow
  const isLeft = icon && icon.includes("left");
  const isRight = icon && icon.includes("right");
  const isThrough = !icon || icon.includes("through");
  if (isThrough) {{
    ctx.beginPath(); ctx.moveTo(0, 12); ctx.lineTo(0, -10); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(-6, -4); ctx.lineTo(0, -12); ctx.lineTo(6, -4); ctx.closePath(); ctx.fill();
  }}
  if (isLeft) {{
    ctx.beginPath(); ctx.moveTo(0, 12); ctx.lineTo(0, 0); ctx.quadraticCurveTo(0, -6, -9, -6); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(-5, -11); ctx.lineTo(-13, -6); ctx.lineTo(-5, -1); ctx.closePath(); ctx.fill();
  }}
  if (isRight) {{
    ctx.beginPath(); ctx.moveTo(0, 12); ctx.lineTo(0, 0); ctx.quadraticCurveTo(0, -6, 9, -6); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(5, -11); ctx.lineTo(13, -6); ctx.lineTo(5, -1); ctx.closePath(); ctx.fill();
  }}
  ctx.restore();
}}

function drawBikeIcon(ctx, x, y) {{
  ctx.save();
  ctx.translate(x, y);
  ctx.strokeStyle = "#ecfdf5";
  ctx.lineWidth = 2.2;
  ctx.beginPath(); ctx.arc(-7, 4, 4.2, 0, Math.PI * 2); ctx.stroke();
  ctx.beginPath(); ctx.arc(7, 4, 4.2, 0, Math.PI * 2); ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(-7, 4); ctx.lineTo(-1, -4); ctx.lineTo(5, -4); ctx.lineTo(7, 4);
  ctx.moveTo(-1, -4); ctx.lineTo(1, 4); ctx.lineTo(-7, 4);
  ctx.stroke();
  ctx.restore();
}}

function drawPavement(ctx, item, pal) {{
  ctx.fillStyle = pal.bg;
  ctx.fillRect(0, 0, 768, 768);

  // Corridors first, then medians on top (exact dark.json / daylight.json ordering)
  for (const pass of ["corridor", "median"]) {{
    for (const poly of item.pavement_polys) {{
      const isMed = (poly.kind === "median" || poly.kind === "island");
      if ((pass === "median") !== isMed) continue;
      ctx.beginPath();
      const ext = poly.ext;
      for (let i = 0; i < ext.length; i += 2) {{
        if (i === 0) ctx.moveTo(ext[i], ext[i + 1]);
        else ctx.lineTo(ext[i], ext[i + 1]);
      }}
      ctx.closePath();
      for (const hole of poly.holes) {{
        for (let i = 0; i < hole.length; i += 2) {{
          if (i === 0) ctx.moveTo(hole[i], hole[i + 1]);
          else ctx.lineTo(hole[i], hole[i + 1]);
        }}
        ctx.closePath();
      }}
      ctx.fillStyle = isMed ? pal.median : pal.corridor;
      ctx.fill("evenodd");
      ctx.strokeStyle = isMed ? pal.medianStroke : pal.corridorStroke;
      ctx.lineWidth = 3.0;
      ctx.stroke();
    }}
  }}
}}

function drawOsmLines(ctx, markings, pal, includeCrossings) {{
  for (const m of markings) {{
    if (m.type === "LineString") {{
      if (!includeCrossings && (m.kind === "crosswalk" || m.kind === "bike_crosswalk")) continue;
      ctx.save();
      ctx.beginPath();
      m.pts_px.forEach((pt, idx) => idx === 0 ? ctx.moveTo(pt[0], pt[1]) : ctx.lineTo(pt[0], pt[1]));
      if (m.kind === "center_yellow") {{
        ctx.strokeStyle = pal.yellow;
        ctx.lineWidth = 2.4;
      }} else if (m.kind === "lane_dash") {{
        ctx.strokeStyle = pal.laneDash;
        ctx.lineWidth = 2.2;
        ctx.setLineDash([12, 18]);
      }} else if (m.kind === "lane_solid") {{
        ctx.strokeStyle = pal.laneSolid;
        ctx.lineWidth = 2.4;
      }} else if (m.kind === "crosswalk") {{
        ctx.strokeStyle = pal.crosswalkOsm;
        ctx.lineWidth = 20;
        ctx.setLineDash([7, 7]);
        ctx.globalAlpha = 0.82;
      }} else if (m.kind === "bike_crosswalk") {{
        ctx.strokeStyle = pal.bikeCross;
        ctx.lineWidth = 14;
        ctx.setLineDash([8, 8]);
        ctx.globalAlpha = 0.85;
      }} else {{
        ctx.restore();
        continue;
      }}
      ctx.stroke();
      ctx.restore();
    }}
  }}
  // Draw turn arrows on top
  for (const m of markings) {{
    if (m.type === "Point" && m.kind === "turn_arrow") {{
      drawArrowGlyph(ctx, m.px[0], m.px[1], m.arrow_bearing, m.arrow_icon, pal.arrow);
    }}
  }}
}}

function renderVectorCanvas(canvasId, item, augmented) {{
  const canvas = document.getElementById(canvasId);
  const ctx = canvas.getContext("2d");
  const pal = PALETTES[mapTheme];

  const paint = (underImg) => {{
    drawPavement(ctx, item, pal);
    if (underImg && underlayAlpha > 0.001) {{
      ctx.save();
      ctx.globalAlpha = underlayAlpha;
      ctx.drawImage(underImg, 0, 0, 768, 768);
      ctx.restore();
    }}

    if (!augmented) {{
      // BEFORE: exact current OSM + DRCOG road_markings.py output
      drawOsmLines(ctx, item.before_markings, pal, true);
      return;
    }}

    // AFTER: lane dividers/centerlines/arrows from OSM + aerial-guided infrastructure
    drawOsmLines(ctx, item.before_markings, pal, false);

    if (afterMode === "raw") {{
      // Raw CV geometry mode (shows lossy photo gaps directly for comparison)
      for (const gl of item.aerial.green_lanes) {{
        if (gl.poly_px.length < 3) continue;
        ctx.save();
        ctx.beginPath();
        gl.poly_px.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
        ctx.closePath();
        ctx.fillStyle = pal.bikeLaneFill; ctx.fill();
        ctx.strokeStyle = pal.bikeLaneStroke; ctx.lineWidth = 2.4; ctx.stroke();
        ctx.restore();
      }}
      for (const bb of item.aerial.bike_boxes) {{
        if (bb.poly_px.length < 3) continue;
        ctx.save();
        ctx.beginPath();
        bb.poly_px.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
        ctx.closePath();
        ctx.fillStyle = pal.bikeBoxFill; ctx.fill();
        ctx.strokeStyle = pal.bikeBoxStroke; ctx.lineWidth = 2.6; ctx.stroke();
        ctx.restore();
      }}
      for (const cw of item.aerial.crosswalks) {{
        ctx.save();
        ctx.fillStyle = pal.crosswalkAerial; ctx.globalAlpha = 0.88;
        for (const bar of cw.bars_px) {{
          ctx.beginPath();
          bar.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
          ctx.closePath(); ctx.fill();
        }}
        ctx.restore();
      }}
      for (const bc of item.aerial.bike_crossings) {{
        ctx.save();
        ctx.fillStyle = pal.bikeCross; ctx.globalAlpha = 0.92;
        for (const dash of bc.dashes_px) {{
          ctx.beginPath();
          dash.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
          ctx.closePath(); ctx.fill();
        }}
        ctx.restore();
      }}
      for (const sb of item.aerial.stop_bars) {{
        ctx.save();
        ctx.strokeStyle = pal.stopBar; ctx.lineWidth = 5.5;
        ctx.beginPath(); ctx.moveTo(sb.p0_px[0], sb.p0_px[1]); ctx.lineTo(sb.p1_px[0], sb.p1_px[1]); ctx.stroke();
        ctx.restore();
      }}
      return;
    }}

    // PARAMETRIC RECONSTRUCTION MODE: clean, complete, connected traffic-engineering geometry
    const P = item.parametric;

    // 1. Connected approach bike lanes & dashed green/white car-bike mixing/merge zones
    for (const bl of P.bike_lanes) {{
      if (bl.pts_px.length < 2) continue;
      const wPx = (bl.width_m || 1.6) * 10;
      const trace = () => {{
        ctx.beginPath();
        bl.pts_px.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
      }};
      if (bl.style === "merge_zone") {{
        // Dashed green conflict lane + dashed white car-bike merge borders on BOTH sides!
        ctx.save();
        ctx.strokeStyle = pal.bikeCross;
        ctx.globalAlpha = 0.24;
        ctx.lineWidth = wPx;
        trace(); ctx.stroke();
        ctx.globalAlpha = 0.85;
        ctx.lineWidth = wPx * 0.72;
        ctx.setLineDash([12, 10]);
        ctx.lineCap = "butt";
        trace(); ctx.stroke();
        ctx.restore();

        // Flanking dashed white merge lines (offset +/- wPx/2 perpendicular to lane)
        const p0 = bl.pts_px[0], p1 = bl.pts_px[bl.pts_px.length - 1];
        const dx = p1[0] - p0[0], dy = p1[1] - p0[1];
        const L = Math.hypot(dx, dy) || 1;
        const nx = -dy / L, ny = dx / L;
        for (const side of [-1, 1]) {{
          ctx.save();
          ctx.strokeStyle = pal.stopBar;
          ctx.globalAlpha = 0.88;
          ctx.lineWidth = 2.4;
          ctx.setLineDash([8, 9]);
          ctx.beginPath();
          bl.pts_px.forEach((p, i) => {{
            const ox = p[0] + side * nx * (wPx * 0.52);
            const oy = p[1] + side * ny * (wPx * 0.52);
            if (i === 0) ctx.moveTo(ox, oy); else ctx.lineTo(ox, oy);
          }});
          ctx.stroke();
          ctx.restore();
        }}
      }} else if (bl.style === "protected") {{
        // Protected curb-separated bikeway feeding into Dutch corner sweeps
        ctx.save();
        ctx.strokeStyle = pal.bikeCross;
        ctx.globalAlpha = 0.38;
        ctx.lineWidth = wPx;
        ctx.lineCap = "round";
        trace(); ctx.stroke();
        ctx.strokeStyle = pal.bikeBoxStroke;
        ctx.globalAlpha = 0.85;
        ctx.lineWidth = 2.2;
        trace(); ctx.stroke();
        ctx.restore();
      }} else {{
        // Standard curb-snapped bike lane (blue/teal or green-tinted near intersection) + solid white edge stripe
        ctx.save();
        ctx.strokeStyle = bl.style === "green_lane" ? pal.bikeCross : pal.bikeLaneStroke;
        ctx.globalAlpha = bl.style === "green_lane" ? 0.38 : 0.24;
        ctx.lineWidth = wPx;
        ctx.lineCap = "butt";
        trace(); ctx.stroke();
        ctx.strokeStyle = pal.laneSolid;
        ctx.globalAlpha = 0.72;
        ctx.lineWidth = 2.0;
        const p0 = bl.pts_px[0], p1 = bl.pts_px[bl.pts_px.length - 1];
        const dx = p1[0] - p0[0], dy = p1[1] - p0[1];
        const L = Math.hypot(dx, dy) || 1;
        const nx = -dy / L, ny = dx / L;
        for (const side of [-1, 1]) {{
          ctx.beginPath();
          bl.pts_px.forEach((p, i) => {{
            const ox = p[0] + side * nx * (wPx * 0.48);
            const oy = p[1] + side * ny * (wPx * 0.48);
            if (i === 0) ctx.moveTo(ox, oy); else ctx.lineTo(ox, oy);
          }});
          ctx.stroke();
        }}
        ctx.restore();
      }}
    }}

    // 2. Dutch-style Protected Corners: curved green bikeway arc sweeping OUTSIDE raised corner refuge islands!
    for (const pc of (P.protected_corners || [])) {{
      if (pc.curve_px && pc.curve_px.length >= 2) {{
        ctx.save();
        ctx.strokeStyle = pal.bikeCross;
        ctx.globalAlpha = 0.46;
        ctx.lineWidth = 20;
        ctx.lineCap = "round";
        ctx.lineJoin = "round";
        ctx.beginPath();
        pc.curve_px.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
        ctx.stroke();

        ctx.strokeStyle = pal.bikeBoxStroke;
        ctx.globalAlpha = 0.92;
        ctx.lineWidth = 2.6;
        ctx.setLineDash([6, 6]);
        ctx.stroke();
        ctx.restore();
      }}
      if (pc.island_px && pc.island_px.length >= 3) {{
        ctx.save();
        ctx.beginPath();
        pc.island_px.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
        ctx.closePath();
        ctx.fillStyle = pal.median;
        ctx.fill();
        ctx.strokeStyle = pal.corridorStroke;
        ctx.lineWidth = 2.6;
        ctx.stroke();
        ctx.restore();
      }}
    }}

    // 3. True in-road advance green bike boxes (only inside carriageway upstream of crosswalk!)
    for (const bb of P.bike_boxes) {{
      if (bb.poly_px.length < 3) continue;
      ctx.save();
      ctx.beginPath();
      bb.poly_px.forEach((p, i) => i === 0 ? ctx.moveTo(p[0], p[1]) : ctx.lineTo(p[0], p[1]));
      ctx.closePath();
      ctx.fillStyle = pal.bikeBoxFill;
      ctx.fill();
      ctx.strokeStyle = pal.bikeBoxStroke;
      ctx.lineWidth = 2.8;
      ctx.stroke();
      drawBikeIcon(ctx, bb.cx_px, bb.cy_px);
      ctx.restore();
    }}

    // 4. Curb-to-curb regularized continental crosswalks (breaking cleanly around medians)
    for (const cw of P.crosswalks) {{
      ctx.save();
      ctx.strokeStyle = pal.crosswalkAerial;
      ctx.globalAlpha = 0.88;
      ctx.lineWidth = Math.max(18, Math.min(28, (cw.bar_depth_m || 2.5) * 10));
      ctx.setLineDash([6.5, 8.5]);
      ctx.lineCap = "butt";
      for (const seg of (cw.segs_px || [[cw.p0_px, cw.p1_px]])) {{
        ctx.beginPath();
        ctx.moveTo(seg[0][0], seg[0][1]);
        ctx.lineTo(seg[1][0], seg[1][1]);
        ctx.stroke();
      }}
      ctx.restore();
    }}

    // 5. Full-span green dashed bike zebra crossings ("elephant's feet") connecting curb-to-curb
    for (const bc of P.bike_crossings) {{
      ctx.save();
      ctx.strokeStyle = pal.bikeCross;
      ctx.globalAlpha = 0.22;
      ctx.lineWidth = Math.max(14, bc.width_m * 10);
      ctx.beginPath();
      ctx.moveTo(bc.p0_px[0], bc.p0_px[1]);
      ctx.lineTo(bc.p1_px[0], bc.p1_px[1]);
      ctx.stroke();

      ctx.globalAlpha = 0.94;
      ctx.lineWidth = Math.max(12, bc.width_m * 9.5);
      ctx.setLineDash([9, 9]);
      ctx.lineCap = "butt";
      ctx.beginPath();
      ctx.moveTo(bc.p0_px[0], bc.p0_px[1]);
      ctx.lineTo(bc.p1_px[0], bc.p1_px[1]);
      ctx.stroke();
      ctx.restore();
    }}

    // 6. Full-lane transverse white stop bars spanning incoming motor-vehicle lanes
    for (const sb of P.stop_bars) {{
      ctx.save();
      ctx.strokeStyle = pal.stopBar;
      ctx.lineWidth = 5.5;
      ctx.lineCap = "butt";
      ctx.beginPath();
      ctx.moveTo(sb.p0_px[0], sb.p0_px[1]);
      ctx.lineTo(sb.p1_px[0], sb.p1_px[1]);
      ctx.stroke();
      ctx.restore();
    }}
  }};

  if (underlayAlpha > 0.001) getImg(item.aerial_data_uri, paint);
  else paint(null);
}}

function renderSummaryTable() {{
  const tbody = document.getElementById("summaryBody");
  tbody.innerHTML = "";
  DATA.intersections.forEach((item, idx) => {{
    const b = item.summary.before;
    const a = item.summary.aerial_detected;
    const tr = document.createElement("tr");
    if (idx === activeIdx) tr.className = "row-active";
    tr.style.cursor = "pointer";
    tr.onclick = () => {{ activeIdx = idx; renderAll(); }};
    const fmt = (bv, av) => `<span class="zero">${{bv}}</span> → <span class="${{av > bv ? 'gain' : ''}}">${{av}}</span>`;
    tr.innerHTML = `
      <td><strong>${{item.name}}</strong></td>
      <td class="num">${{fmt(b.crosswalks, a.crosswalks)}}</td>
      <td class="num">${{fmt(b.bike_crossings, a.bike_crossings)}}</td>
      <td class="num">${{fmt(b.bike_boxes, a.bike_boxes)}}</td>
      <td class="num">${{fmt(b.merge_zones || 0, a.merge_zones || 0)}}</td>
      <td class="num">${{fmt(b.stop_bars, a.stop_bars)}}</td>
    `;
    tbody.appendChild(tr);
  }});
}}

function renderAll() {{
  const item = DATA.intersections[activeIdx];
  const tabsEl = document.getElementById("tabs");
  tabsEl.innerHTML = "";
  DATA.intersections.forEach((it, idx) => {{
    const btn = document.createElement("button");
    btn.className = "tab" + (idx === activeIdx ? " active" : "");
    btn.textContent = it.name;
    btn.onclick = () => {{ activeIdx = idx; renderAll(); }};
    tabsEl.appendChild(btn);
  }});

  document.getElementById("intTitle").textContent = item.name;
  document.getElementById("intSub").textContent = item.subtitle;

  const a = item.summary.aerial_detected;
  const b = item.summary.before;
  const pcCount = (item.parametric.protected_corners || []).length;
  document.getElementById("intBadges").innerHTML = `
    <span class="badge"><span class="dot" style="background:#10b981"></span>${{a.bike_crossings}} full-span bike zebras</span>
    <span class="badge"><span class="dot" style="background:#38bdf8"></span>${{a.bike_lanes || 0}} connected lanes</span>
    ${{a.merge_zones ? `<span class="badge"><span class="dot" style="background:#f59e0b"></span>${{a.merge_zones}} car-bike merge zones</span>` : ""}}
    ${{a.bike_boxes ? `<span class="badge"><span class="dot" style="background:#34d399"></span>${{a.bike_boxes}} in-road bike box</span>` : ""}}
    ${{pcCount ? `<span class="badge"><span class="dot" style="background:#64748b"></span>${{pcCount}} corner refuge islands</span>` : ""}}
    <span class="badge"><span class="dot" style="background:#f43f5e"></span>${{a.stop_bars}} stop bars</span>
  `;

  document.getElementById("aerialImg").src = aerialMode === "cv" ? item.cv_overlay_data_uri : item.aerial_data_uri;
  document.getElementById("aerialTag").textContent = aerialMode === "cv" ? "DRCOG Mask + CV" : "Raw 2024 Ortho";
  document.getElementById("afterTag").textContent = afterMode === "parametric" ? "Parametric Infra" : "Raw CV Geometry";
  document.getElementById("beforeFoot").textContent =
    `OSM tags: ${{b.crosswalks}} crosswalks, ${{b.bike_crossings}} bike crossings, 0 merge zones, 0 stop bars.`;
  document.getElementById("afterFoot").textContent =
    afterMode === "parametric"
      ? `Reconstructed ${{a.crosswalks}} curb-to-curb crosswalks, ${{a.bike_crossings}} full bike zebras, ${{a.bike_lanes || 0}} connected lanes, ${{a.stop_bars}} stop bars.`
      : `Raw CV pixel geometry (shows car/glare gaps before parametric completion).`;

  renderVectorCanvas("beforeCanvas", item, false);
  renderVectorCanvas("afterCanvas", item, true);
  renderSummaryTable();
}}

document.getElementById("btnModeParam").onclick = () => {{
  afterMode = "parametric";
  document.getElementById("btnModeParam").classList.add("active");
  document.getElementById("btnModeRaw").classList.remove("active");
  renderAll();
}};
document.getElementById("btnModeRaw").onclick = () => {{
  afterMode = "raw";
  document.getElementById("btnModeRaw").classList.add("active");
  document.getElementById("btnModeParam").classList.remove("active");
  renderAll();
}};

document.getElementById("btnAerialCv").onclick = () => {{
  aerialMode = "cv";
  document.getElementById("btnAerialCv").classList.add("active");
  document.getElementById("btnAerialRaw").classList.remove("active");
  renderAll();
}};
document.getElementById("btnAerialRaw").onclick = () => {{
  aerialMode = "raw";
  document.getElementById("btnAerialRaw").classList.add("active");
  document.getElementById("btnAerialCv").classList.remove("active");
  renderAll();
}};
document.getElementById("btnDark").onclick = () => {{
  mapTheme = "dark";
  document.getElementById("btnDark").classList.add("active");
  document.getElementById("btnLight").classList.remove("active");
  renderAll();
}};
document.getElementById("btnLight").onclick = () => {{
  mapTheme = "daylight";
  document.getElementById("btnLight").classList.add("active");
  document.getElementById("btnDark").classList.remove("active");
  renderAll();
}};
document.getElementById("underlaySlider").oninput = (e) => {{
  const v = Number(e.target.value);
  underlayAlpha = v / 100;
  document.getElementById("underlayPct").textContent = v + "%";
  renderAll();
}};

renderAll();
</script>
</body>
</html>
"""
    with open(html_path, "w", encoding="utf-8") as handle:
        handle.write(html)


def main() -> int:
    parser = argparse.ArgumentParser(description="Boulder 2024 aerial road-markings prototype")
    parser.add_argument("--out-dir", required=True, help="Directory for cached aerials, overlays, and JSON")
    args = parser.parse_args()
    run_prototype(args.out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
