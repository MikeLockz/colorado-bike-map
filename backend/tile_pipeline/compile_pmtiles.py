"""Stage 6: Compile GeoJSON FeatureCollection into PMTiles v3 via tippecanoe.

Contract: ``run(geojson: dict, config: dict) -> tuple[dict, dict]`` (zero input mutation).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

from .common import DEFAULT_LAYER_NAME, DEFAULT_MAX_ZOOM, DEFAULT_MIN_ZOOM
from .pavement import (
    DEFAULT_PAVEMENT_PATH,
    PAVEMENT_LAYER_NAME,
    align_aerial_bike_crosswalks,
    load_pavement_features,
    prepare_curb_snapped_bike_features,
    prune_turn_arrows_on_bike_lanes,
)
from .road_markings import (
    MARKINGS_LAYER_NAME,
    build_road_markings_features,
)

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUTPUT_PATH = os.path.join(BACKEND_DIR, "bike-routes.pmtiles")

DEFAULT_CONFIG: dict = {
    "output_path": DEFAULT_OUTPUT_PATH,
    "layer_name": DEFAULT_LAYER_NAME,
    "min_zoom": DEFAULT_MIN_ZOOM,
    "max_zoom": DEFAULT_MAX_ZOOM,
    "pavement_path": DEFAULT_PAVEMENT_PATH,
    "enable_pavement": True,
    "enable_road_markings": True,
}


def compile_geojson_file_to_pmtiles(
    geojson_path: str,
    *,
    output_path: str = DEFAULT_OUTPUT_PATH,
    layer_name: str = DEFAULT_LAYER_NAME,
    min_zoom: int = DEFAULT_MIN_ZOOM,
    max_zoom: int = DEFAULT_MAX_ZOOM,
    pavement_geojson_path: str | None = None,
    pavement_layer_name: str = PAVEMENT_LAYER_NAME,
    markings_geojson_path: str | None = None,
    markings_layer_name: str = MARKINGS_LAYER_NAME,
) -> tuple[str, int]:
    """Compile GeoJSON file(s) on disk into PMTiles v3 via ``tippecanoe``."""
    tippecanoe_bin = shutil.which("tippecanoe")
    if not tippecanoe_bin:
        raise RuntimeError(
            "`tippecanoe` CLI is required to build bike-routes.pmtiles "
            "(install via `brew install tippecanoe`)."
        )

    abs_out = os.path.abspath(output_path)
    out_dir = os.path.dirname(abs_out)
    os.makedirs(out_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".bike-routes.", suffix=".pmtiles", dir=out_dir)
    os.close(fd)
    try:
        cmd = [
            tippecanoe_bin,
            "--force",
            "-o",
            tmp_path,
            f"-Z{int(min_zoom)}",
            f"-z{int(max_zoom)}",
            "--name=Colorado Bike Map Official Bike Routes",
            "--description=Official Front Range bike paths, protected lanes, bike lanes, designated bike routes, surveyed road pavement, and lane markings",
            "--order-descending-by=bike_tier",
            "--coalesce-densest-as-needed",
            "--extend-zooms-if-still-dropping",
        ]
        if pavement_geojson_path or markings_geojson_path:
            cmd.extend([
                "--detect-shared-borders",
                "--simplification=1",
                f"--named-layer={layer_name}:{geojson_path}",
            ])
            if pavement_geojson_path:
                cmd.append(f"--named-layer={pavement_layer_name}:{pavement_geojson_path}")
            if markings_geojson_path:
                cmd.append(f"--named-layer={markings_layer_name}:{markings_geojson_path}")
        else:
            cmd.extend([
                f"--layer={layer_name}",
                geojson_path,
            ])
        subprocess.run(cmd, check=True)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, abs_out)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    size_bytes = os.path.getsize(abs_out)
    extras = ""
    if pavement_geojson_path:
        extras += f"+{pavement_layer_name}"
    if markings_geojson_path:
        extras += f"+{markings_layer_name}"
    print(f"Built {abs_out} ({size_bytes / 1024.0:.1f} KiB, z{min_zoom}-z{max_zoom}, layer={layer_name}{extras})")
    return abs_out, size_bytes


def run(geojson: dict, config: dict | None = None) -> tuple[dict, dict]:
    """Compile ``geojson`` into PMTiles at ``config['output_path']`` without mutating ``geojson``."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    features = geojson.get("features") or []
    if not features:
        raise RuntimeError("No official bike route features available to compile into PMTiles.")

    output_path = str(cfg["output_path"])
    layer_name = str(cfg["layer_name"])
    min_zoom = int(cfg["min_zoom"])
    max_zoom = int(cfg["max_zoom"])
    enable_pavement = bool(cfg.get("enable_pavement", True))
    enable_markings = bool(cfg.get("enable_road_markings", True))
    pavement_path = cfg.get("pavement_path") if enable_pavement else None

    valid_features = []
    for feat in features:
        tip = feat.get("tippecanoe") or {}
        mz_min = tip.get("minzoom")
        mz_max = tip.get("maxzoom")
        if mz_min is not None and mz_max is not None and int(mz_min) > int(mz_max):
            continue
        valid_features.append(feat)
    if not valid_features:
        raise RuntimeError("No visible bike route features available to compile into PMTiles.")

    pavement_features = load_pavement_features(pavement_path) if pavement_path else []
    marking_features: list[dict] = []
    marking_stats: dict = {}
    if enable_markings and pavement_features:
        marking_features, marking_stats = build_road_markings_features(
            pavement_features,
            osm_paths=cfg.get("osm_paths"),
            osm_data=cfg.get("osm_data"),
        )

    curb_stats: dict = {}
    if pavement_features:
        valid_features, curb_stats = prepare_curb_snapped_bike_features(
            valid_features,
            pavement_features,
            marking_features=marking_features,
        )
        if marking_features:
            curb_stats["aerial_bike_crosswalks_aligned"] = align_aerial_bike_crosswalks(
                marking_features,
                valid_features,
            )
            curb_stats["turn_arrows_pruned_on_bike_lanes"] = prune_turn_arrows_on_bike_lanes(
                marking_features,
                valid_features,
            )

    compile_fc = {"type": "FeatureCollection", "features": valid_features}

    with tempfile.TemporaryDirectory(prefix="bike-routes-tiles-") as tmpdir:
        tmp_geojson = os.path.join(tmpdir, "bike_routes.geojson")
        with open(tmp_geojson, "w", encoding="utf-8") as handle:
            json.dump(compile_fc, handle, separators=(",", ":"))

        tmp_pavement_geojson = None
        if pavement_features:
            tmp_pavement_geojson = os.path.join(tmpdir, "road_pavement.geojson")
            with open(tmp_pavement_geojson, "w", encoding="utf-8") as handle:
                json.dump(
                    {"type": "FeatureCollection", "features": pavement_features},
                    handle,
                    separators=(",", ":"),
                )

        tmp_markings_geojson = None
        if marking_features:
            tmp_markings_geojson = os.path.join(tmpdir, "road_markings.geojson")
            with open(tmp_markings_geojson, "w", encoding="utf-8") as handle:
                json.dump(
                    {"type": "FeatureCollection", "features": marking_features},
                    handle,
                    separators=(",", ":"),
                )

        out_path, size_bytes = compile_geojson_file_to_pmtiles(
            tmp_geojson,
            output_path=output_path,
            layer_name=layer_name,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            pavement_geojson_path=tmp_pavement_geojson,
            markings_geojson_path=tmp_markings_geojson,
        )

    stats = {
        "input_features": len(features),
        "output_features": len(valid_features),
        "pavement_polygons": len(pavement_features),
        "output_path": out_path,
        "pmtiles_bytes": size_bytes,
        **curb_stats,
        **marking_stats,
    }
    return geojson, stats
