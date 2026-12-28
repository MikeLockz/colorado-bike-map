"""Stage 5: Iterative energy-minimizing minzoom optimizer across z12-z14.

Clean adapter over ``minzoom_optimizer.optimize_minzoom_assignments`` with uniform contract
``(geojson: dict, config: dict) -> tuple[dict, dict]`` and zero input mutation.
"""

from __future__ import annotations

try:
    from minzoom_optimizer import optimize_minzoom_assignments
except ImportError:
    from backend.minzoom_optimizer import optimize_minzoom_assignments

from .common import (
    DEFAULT_LAYER_NAME,
    DEFAULT_MAX_ZOOM,
    DEFAULT_MIN_ZOOM,
    DEFAULT_TIER_MIN_ZOOM,
    copy_feature,
)

DEFAULT_CONFIG: dict = {
    "layer_name": DEFAULT_LAYER_NAME,
    "min_zoom": DEFAULT_MIN_ZOOM,
    "max_zoom": DEFAULT_MAX_ZOOM,
    "max_rounds": 10,
}


def run(geojson: dict, config: dict | None = None) -> tuple[dict, dict]:
    """Run iterative energy-minimizing minzoom optimization without mutating ``geojson``."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    floor_z = int(cfg["min_zoom"])
    ceil_z = int(cfg["max_zoom"])
    max_rounds = int(cfg["max_rounds"])
    layer_name = str(cfg.get("layer_name") or DEFAULT_LAYER_NAME)
    tier_zooms = cfg.get("tier_zooms") or DEFAULT_TIER_MIN_ZOOM

    def _clamp(z: int) -> int:
        return max(floor_z, min(ceil_z, int(z)))

    features = geojson.get("features") or []
    emitted: list[tuple[int, int, dict]] = []
    emitted_orig_base_z: list[int] = []
    passthrough: list[tuple[int, int, dict]] = []

    for orig_idx, raw_feat in enumerate(features):
        feat = copy_feature(raw_feat)
        geom = feat.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") != "LineString":
            passthrough.append((orig_idx, 0, feat))
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            passthrough.append((orig_idx, 0, feat))
            continue

        props = feat["properties"]
        if props.get("divided_carriageway"):
            passthrough.append((orig_idx, 0, feat))
            continue
        try:
            tier = int(props.get("bike_tier") or 4)
        except (TypeError, ValueError):
            tier = 4
        tier_z = _clamp(int(tier_zooms.get(tier, 13)))

        tip = dict(feat.get("tippecanoe") or {})
        tip["layer"] = tip.get("layer") or layer_name
        cur_z = _clamp(int(tip.get("minzoom") if tip.get("minzoom") is not None else tier_z))
        tip["minzoom"] = cur_z
        feat["tippecanoe"] = tip

        # Preserve any lower explicit minzoom while recovering pre-generalization tier minzoom
        orig_base_z = min(cur_z, tier_z)

        emitted.append((orig_idx, 0, feat))
        emitted_orig_base_z.append(orig_base_z)

    opt_stats = optimize_minzoom_assignments(
        emitted,
        emitted_orig_base_z,
        floor_z=floor_z,
        ceil_z=ceil_z,
        max_rounds=max_rounds,
    )

    combined = emitted + passthrough
    combined.sort(key=lambda item: (item[0], item[1]))
    kept_features = []
    dropped_hidden_overview = 0
    for _oi, _si, f_out in combined:
        tip = f_out.get("tippecanoe") or {}
        mz_min = tip.get("minzoom")
        mz_max = tip.get("maxzoom")
        if mz_min is not None and mz_max is not None and int(mz_min) > int(mz_max):
            dropped_hidden_overview += 1
            continue
        kept_features.append(f_out)

    out_geojson: dict = {
        "type": geojson.get("type", "FeatureCollection"),
        "features": kept_features,
    }
    if isinstance(geojson.get("metadata"), dict):
        out_geojson["metadata"] = dict(geojson["metadata"])

    stats = {
        "input_features": len(features),
        "output_features": len(out_geojson["features"]),
        "dropped_hidden_overview": dropped_hidden_overview,
        **opt_stats,
    }
    return out_geojson, stats
