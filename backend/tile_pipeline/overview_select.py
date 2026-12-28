"""Stage 4: Overview corridor selection (warm-start waves + Pass 2a/2b).

Clean adapter over ``tile_generalization.apply_multiscale_corridor_generalization(..., run_optimizer=False)``
with uniform contract ``(geojson: dict, config: dict) -> tuple[dict, dict]`` and zero input mutation.
"""

from __future__ import annotations

try:
    from tile_generalization import apply_multiscale_corridor_generalization
except ImportError:
    from backend.tile_generalization import apply_multiscale_corridor_generalization

from .common import DEFAULT_LAYER_NAME, DEFAULT_MAX_ZOOM, DEFAULT_MIN_ZOOM, copy_geojson

DEFAULT_CONFIG: dict = {
    "layer_name": DEFAULT_LAYER_NAME,
    "min_zoom": DEFAULT_MIN_ZOOM,
    "max_zoom": DEFAULT_MAX_ZOOM,
    "z11_radius_m": 85.0,
    "z13_radius_m": 52.0,
    "z14_radius_m": 28.0,
    "min_alignment": 0.84,
    "stub_max_len_m": 48.0,
    "stub_radius_m": 36.0,
    "dedupe_roadside_corridors": False,
    "orphan_max_len_m": 220.0,
}


def run(geojson: dict, config: dict | None = None) -> tuple[dict, dict]:
    """Run warm-start parallel suppression waves + Pass 2a/2b without mutating ``geojson``."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    working = copy_geojson(geojson)
    input_count = len(working.get("features") or [])

    result, gen_stats = apply_multiscale_corridor_generalization(
        working,
        layer_name=str(cfg["layer_name"]),
        min_zoom=int(cfg["min_zoom"]),
        max_zoom=int(cfg["max_zoom"]),
        z11_radius_m=float(cfg["z11_radius_m"]),
        z13_radius_m=float(cfg["z13_radius_m"]),
        z14_radius_m=float(cfg["z14_radius_m"]),
        min_alignment=float(cfg["min_alignment"]),
        stub_max_len_m=float(cfg["stub_max_len_m"]),
        stub_radius_m=float(cfg["stub_radius_m"]),
        dedupe_roadside_corridors=bool(cfg["dedupe_roadside_corridors"]),
        orphan_max_len_m=float(cfg["orphan_max_len_m"]),
        run_optimizer=False,
        return_stats=True,
    )
    if isinstance(geojson.get("metadata"), dict):
        result["metadata"] = dict(geojson["metadata"])

    stats = {
        "input_features": input_count,
        "output_features": len(result.get("features") or []),
        **gen_stats,
    }
    return result, stats
