"""Stage 2: Fast pre-conflation GIS hygiene cleanup.

Contract: ``run(geojson: dict, config: dict) -> tuple[dict, dict]`` (zero input mutation).

Performs four deterministic pre-conflation cleanups:
  1. Strip junk / ``<Null>`` / placeholder labels from ``label_name`` (and ``name``).
  2. Unfold 180-degree folded-back hairpin spikes & consecutive duplicate vertices.
  3. Drop exact duplicate polylines (order-invariant), keeping the highest-authority
     feature and merging distinct clean trail labels onto the winner.
  4. Drop non-bridging micro-slivers shorter than ``min_sliver_m`` (default 2.0 m).
"""

from __future__ import annotations

from collections import Counter, defaultdict
import math

from .common import (
    canonical_line_key,
    copy_feature,
    feature_authority_key,
    format_bike_route_label,
    is_junk_label,
    merge_bike_route_labels,
    point_distance_m,
    polyline_length_m,
    scale_x,
)

DEFAULT_CONFIG: dict = {
    "min_sliver_m": 2.0,
    "hairpin_dot_threshold": -0.985,
    "max_hairpin_leg_m": 75.0,
    "max_hairpin_lateral_offset_m": 2.5,
    "bridge_snap_m": 2.0,
}


def unfold_hairpins_and_dedupe_vertices(
    coords: list,
    *,
    hairpin_dot_threshold: float = -0.985,
    max_hairpin_leg_m: float = 75.0,
    max_hairpin_lateral_offset_m: float = 2.5,
) -> tuple[list[list[float]], int]:
    """Drop consecutive duplicate vertices and unwind folded-back 170°+ hairpin spikes.

    Returns ``(cleaned_coords, hairpins_removed_count)``.
    """
    if not isinstance(coords, list) or len(coords) < 2:
        return [], 0

    pts: list[list[float]] = []
    for raw in coords:
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            continue
        lon, lat = float(raw[0]), float(raw[1])
        if not (math.isfinite(lon) and math.isfinite(lat)):
            continue
        if pts and abs(lon - pts[-1][0]) < 1e-7 and abs(lat - pts[-1][1]) < 1e-7:
            continue
        pts.append([lon, lat])

    if len(pts) < 2:
        return [], 0

    hairpins_removed = 0
    # Check pure 3-point out-and-back retracement [A, B, A] of any length BEFORE the loop so
    # short <= max_hairpin_leg_m retracements keep one clean leg [A, B] instead of emptying.
    if len(pts) == 3:
        sx = scale_x(pts[0][1])
        ax, ay = pts[0]
        bx, by = pts[1]
        cx, cy = pts[2]
        v1x, v1y = (bx - ax) * sx, (by - ay) * 110540.0
        v2x, v2y = (cx - bx) * sx, (cy - by) * 110540.0
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        ac = math.hypot((cx - ax) * sx, (cy - ay) * 110540.0)
        if l1 >= 1.0 and l2 >= 1.0 and (v1x * v2x + v1y * v2y) / (l1 * l2) <= -0.995 and ac < 1.5:
            return [pts[0], pts[1]], 1

    if len(pts) >= 3:
        sx = scale_x(pts[0][1])
        i = 1
        while i < len(pts) - 1:
            ax, ay = pts[i - 1]
            bx, by = pts[i]
            cx, cy = pts[i + 1]
            v1x, v1y = (bx - ax) * sx, (by - ay) * 110540.0
            v2x, v2y = (cx - bx) * sx, (cy - by) * 110540.0
            l1 = math.hypot(v1x, v1y)
            l2 = math.hypot(v2x, v2y)
            if l1 >= 1.0 and l2 >= 1.0 and min(l1, l2) <= max_hairpin_leg_m:
                dot = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
                if dot <= hairpin_dot_threshold:
                    lateral_offset_m = min(l1, l2) * math.sqrt(max(0.0, 1.0 - dot * dot))
                    if lateral_offset_m <= max_hairpin_lateral_offset_m:
                        pts.pop(i)
                        hairpins_removed += 1
                        if (
                            i < len(pts)
                            and abs(pts[i][0] - pts[i - 1][0]) < 1e-7
                            and abs(pts[i][1] - pts[i - 1][1]) < 1e-7
                        ):
                            pts.pop(i)
                        i = max(1, i - 1)
                        continue
            i += 1

    return (pts if len(pts) >= 2 else []), hairpins_removed


def _sanitize_feature_labels(props: dict) -> tuple[bool, bool]:
    """Strip junk/<Null> labels in-place on a copied props dict.

    Returns ``(label_stripped, name_stripped)``.
    """
    label_stripped = False
    name_stripped = False

    raw_label = props.get("label_name")
    if raw_label is not None and str(raw_label) != "":
        cleaned_raw = " ".join(str(raw_label).strip().split())
        if is_junk_label(cleaned_raw):
            # Featured routes must not have an empty label_name
            feat_slug = str(props.get("featured_route") or "").strip()
            if feat_slug:
                props["label_name"] = feat_slug.replace("-", " ").title()
            else:
                props["label_name"] = ""
            label_stripped = True
        elif cleaned_raw != str(raw_label):
            props["label_name"] = cleaned_raw

    raw_name = props.get("name")
    if raw_name is not None and str(raw_name) != "":
        if is_junk_label(raw_name):
            cat = str(props.get("route_category") or "")
            if props.get("label_name"):
                props["name"] = props["label_name"]
            elif cat in ("lanes", "protected", "designated"):
                props["name"] = "Unnamed Street"
            else:
                props["name"] = "Unnamed Path"
            name_stripped = True

    return label_stripped, name_stripped


def _merge_duplicate_props(winner_props: dict, loser_props: dict) -> None:
    """Merge complementary metadata (clean trail labels, ATC, daily bikes, width) onto winner."""
    w_lbl = str(winner_props.get("label_name") or "").strip()
    l_lbl = str(loser_props.get("label_name") or "").strip()
    if l_lbl:
        if not w_lbl:
            winner_props["label_name"] = l_lbl
        elif str(winner_props.get("route_category") or "") == "paths":
            merged = merge_bike_route_labels(w_lbl, l_lbl)
            if merged:
                winner_props["label_name"] = merged
    if loser_props.get("is_atc") and not winner_props.get("is_atc"):
        winner_props["is_atc"] = True
    try:
        w_bikes = int(winner_props.get("daily_bikes") or 0)
        l_bikes = int(loser_props.get("daily_bikes") or 0)
        if l_bikes > w_bikes:
            winner_props["daily_bikes"] = l_bikes
    except (TypeError, ValueError):
        pass
    try:
        w_wt = float(winner_props.get("width_ft") or 0.0)
        l_wt = float(loser_props.get("width_ft") or 0.0)
        if l_wt > w_wt:
            winner_props["width_ft"] = l_wt
    except (TypeError, ValueError):
        pass
    if not winner_props.get("osm_network") and loser_props.get("osm_network"):
        winner_props["osm_network"] = loser_props["osm_network"]
    try:
        w_tier = int(winner_props.get("bike_tier") or 4)
        l_tier = int(loser_props.get("bike_tier") or 4)
        if l_tier < w_tier:
            winner_props["bike_tier"] = l_tier
    except (TypeError, ValueError):
        pass


def run(geojson: dict, config: dict | None = None) -> tuple[dict, dict]:
    """Execute pre-conflation GIS hygiene without mutating ``geojson``."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    min_sliver_m = float(cfg["min_sliver_m"])
    hairpin_dot = float(cfg["hairpin_dot_threshold"])
    max_hairpin_leg_m = float(cfg["max_hairpin_leg_m"])
    max_hairpin_lat_m = float(cfg["max_hairpin_lateral_offset_m"])
    bridge_snap_m = float(cfg["bridge_snap_m"])

    features = geojson.get("features") or []
    stats: Counter = Counter()
    stats["input_features"] = len(features)

    # Pass 1: Copy, sanitize labels, unfold hairpins, and deduplicate exact geometries
    passthrough: list[tuple[int, dict]] = []
    cleaned_lines: list[tuple[int, dict, float]] = []
    exact_by_key: dict[tuple[tuple[float, float], ...], int] = {}

    for orig_idx, raw_feat in enumerate(features):
        feat = copy_feature(raw_feat)
        props = feat["properties"]
        lbl_strip, name_strip = _sanitize_feature_labels(props)
        if lbl_strip:
            stats["junk_labels_stripped"] += 1
        if name_strip:
            stats["junk_names_cleaned"] += 1

        geom = feat.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") != "LineString":
            passthrough.append((orig_idx, feat))
            continue

        coords = geom.get("coordinates") or []
        unfolded, n_hairpins = unfold_hairpins_and_dedupe_vertices(
            coords,
            hairpin_dot_threshold=hairpin_dot,
            max_hairpin_leg_m=max_hairpin_leg_m,
            max_hairpin_lateral_offset_m=max_hairpin_lat_m,
        )
        if n_hairpins:
            stats["hairpins_unfolded"] += n_hairpins
            stats["features_with_hairpins"] += 1
        if len(unfolded) < 2:
            stats["dropped_degenerate"] += 1
            continue

        geom["coordinates"] = unfolded
        length_m = polyline_length_m(unfolded)
        if length_m <= 1e-4:
            stats["dropped_degenerate"] += 1
            continue

        # Exact duplicate geometry check (order-invariant; keep official_loop, distinct featured routes,
        # and explicit z15 dual-facility companion sharrows distinct)
        is_loop = str(props.get("source_region") or "").strip().lower() == "official_loop"
        feat_slug = str(props.get("featured_route") or "").strip()
        is_dual_companion = bool(props.get("dual_facility_companion"))
        key = (canonical_line_key(unfolded), is_loop, feat_slug, is_dual_companion)
        existing_pos = exact_by_key.get(key)
        if existing_pos is not None:
            stats["dropped_exact_duplicates"] += 1
            prev_idx, prev_feat, prev_len = cleaned_lines[existing_pos]
            if feature_authority_key(props) < feature_authority_key(prev_feat["properties"]):
                _merge_duplicate_props(props, prev_feat["properties"])
                # Also preserve lower minzoom if present
                prev_mz = (prev_feat.get("tippecanoe") or {}).get("minzoom")
                cur_mz = (feat.get("tippecanoe") or {}).get("minzoom")
                if prev_mz is not None and cur_mz is not None and int(prev_mz) < int(cur_mz):
                    feat.setdefault("tippecanoe", {})["minzoom"] = int(prev_mz)
                cleaned_lines[existing_pos] = (prev_idx, feat, length_m)
            else:
                _merge_duplicate_props(prev_feat["properties"], props)
                prev_mz = (prev_feat.get("tippecanoe") or {}).get("minzoom")
                cur_mz = (feat.get("tippecanoe") or {}).get("minzoom")
                if prev_mz is not None and cur_mz is not None and int(cur_mz) < int(prev_mz):
                    prev_feat.setdefault("tippecanoe", {})["minzoom"] = int(cur_mz)
            continue

        exact_by_key[key] = len(cleaned_lines)
        cleaned_lines.append((orig_idx, feat, length_m))

    # Pass 2: Drop non-bridging slivers shorter than min_sliver_m
    long_indices: list[int] = []
    sliver_indices: list[int] = []
    for idx, (_orig_idx, _feat, length_m) in enumerate(cleaned_lines):
        if length_m < min_sliver_m:
            sliver_indices.append(idx)
        else:
            long_indices.append(idx)

    kept_lines: list[tuple[int, dict]] = [
        (cleaned_lines[idx][0], cleaned_lines[idx][1]) for idx in long_indices
    ]

    if sliver_indices:
        # Spatial grid of endpoints of longer features to detect genuinely bridging slivers
        inv = 1.0 / 0.0001
        ep_grid: dict[tuple[int, int], list[tuple[float, float, int]]] = defaultdict(list)
        for idx in long_indices:
            coords = cleaned_lines[idx][1]["geometry"]["coordinates"]
            for pt in (coords[0], coords[-1]):
                lon, lat = float(pt[0]), float(pt[1])
                ep_grid[(int(math.floor(lon * inv)), int(math.floor(lat * inv)))].append((lon, lat, idx))

        def _near_long_features(pt: list[float]) -> dict[int, tuple[float, float, float]]:
            lon, lat = float(pt[0]), float(pt[1])
            cx, cy = int(math.floor(lon * inv)), int(math.floor(lat * inv))
            hits: dict[int, tuple[float, float, float]] = {}
            for dcx in (-1, 0, 1):
                for dcy in (-1, 0, 1):
                    for px, py, lid in ep_grid.get((cx + dcx, cy + dcy), ()):
                        d = point_distance_m(lon, lat, px, py)
                        if d <= bridge_snap_m:
                            prev = hits.get(lid)
                            if prev is None or d < prev[0]:
                                hits[lid] = (d, px, py)
            return hits

        for idx in sliver_indices:
            orig_idx, feat, _length_m = cleaned_lines[idx]
            coords = feat["geometry"]["coordinates"]
            hits_start = _near_long_features(coords[0])
            hits_end = _near_long_features(coords[-1])
            is_bridging = False
            if hits_start and hits_end:
                for lid_a, (_da, ax, ay) in hits_start.items():
                    for lid_b, (_db, bx, by) in hits_end.items():
                        if lid_a != lid_b and point_distance_m(ax, ay, bx, by) > 0.5:
                            is_bridging = True
                            break
                    if is_bridging:
                        break
            if is_bridging:
                kept_lines.append((orig_idx, feat))
                stats["kept_bridging_slivers"] += 1
            else:
                stats["dropped_slivers"] += 1

    combined = kept_lines + passthrough
    combined.sort(key=lambda item: item[0])

    out_geojson: dict = {
        "type": geojson.get("type", "FeatureCollection"),
        "features": [feat for _, feat in combined],
    }
    if isinstance(geojson.get("metadata"), dict):
        out_geojson["metadata"] = dict(geojson["metadata"])

    stats["output_features"] = len(out_geojson["features"])
    return out_geojson, dict(stats)
