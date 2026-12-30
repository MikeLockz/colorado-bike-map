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
DEFAULT_PAVEMENT_OUTPUT_PATH = os.path.join(BACKEND_DIR, "road-pavement.pmtiles")

DEFAULT_CONFIG: dict = {
    "output_path": DEFAULT_OUTPUT_PATH,
    "pavement_output_path": DEFAULT_PAVEMENT_OUTPUT_PATH,
    "layer_name": DEFAULT_LAYER_NAME,
    "min_zoom": DEFAULT_MIN_ZOOM,
    "max_zoom": DEFAULT_MAX_ZOOM,
    "pavement_path": DEFAULT_PAVEMENT_PATH,
    "enable_pavement": True,
    "enable_road_markings": True,
    "skip_pavement_tiles": False,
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


def compile_pavement_geojson_to_pmtiles(
    pavement_geojson_path: str,
    *,
    output_path: str = DEFAULT_PAVEMENT_OUTPUT_PATH,
    pavement_layer_name: str = PAVEMENT_LAYER_NAME,
    markings_geojson_path: str | None = None,
    markings_layer_name: str = MARKINGS_LAYER_NAME,
    min_zoom: int = 15,
    max_zoom: int = 15,
) -> tuple[str, int]:
    """Compile surveyed road pavement & lane-marking GeoJSON files into a standalone PMTiles v3 archive."""
    tippecanoe_bin = shutil.which("tippecanoe")
    if not tippecanoe_bin:
        raise RuntimeError(
            "`tippecanoe` CLI is required to build road-pavement.pmtiles "
            "(install via `brew install tippecanoe`)."
        )

    abs_out = os.path.abspath(output_path)
    out_dir = os.path.dirname(abs_out)
    os.makedirs(out_dir, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".road-pavement.", suffix=".pmtiles", dir=out_dir)
    os.close(fd)
    try:
        cmd = [
            tippecanoe_bin,
            "--force",
            "-o",
            tmp_path,
            f"-Z{int(min_zoom)}",
            f"-z{int(max_zoom)}",
            "--name=Colorado Bike Map Road Pavement & Markings",
            "--description=DRCOG 2024 surveyed edge-of-pavement polygons, medians, and high-zoom road & intersection markings",
            "--coalesce-densest-as-needed",
            "--extend-zooms-if-still-dropping",
            "--detect-shared-borders",
            "--simplification=1",
            f"--named-layer={pavement_layer_name}:{pavement_geojson_path}",
        ]
        if markings_geojson_path:
            cmd.append(f"--named-layer={markings_layer_name}:{markings_geojson_path}")
        subprocess.run(cmd, check=True)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, abs_out)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    size_bytes = os.path.getsize(abs_out)
    extras = f"+{markings_layer_name}" if markings_geojson_path else ""
    print(f"Built {abs_out} ({size_bytes / 1024.0:.1f} KiB, z{min_zoom}-z{max_zoom}, layer={pavement_layer_name}{extras})")
    return abs_out, size_bytes


def run(geojson: dict, config: dict | None = None) -> tuple[dict, dict]:
    """Compile ``geojson`` into split PMTiles archives without mutating ``geojson``."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    features = geojson.get("features") or []
    if not features:
        raise RuntimeError("No official bike route features available to compile into PMTiles.")

    output_path = str(cfg["output_path"])
    pavement_output_path = cfg.get("pavement_output_path")
    layer_name = str(cfg["layer_name"])
    min_zoom = int(cfg["min_zoom"])
    max_zoom = int(cfg["max_zoom"])
    enable_pavement = bool(cfg.get("enable_pavement", True))
    enable_markings = bool(cfg.get("enable_road_markings", True))
    skip_pavement_tiles = bool(cfg.get("skip_pavement_tiles", False))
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

    rust_pave_idx = None
    rust_pave_writer = None
    pavement_features: list[dict] = []
    pavement_polygon_count = 0
    if pavement_path and os.path.isfile(str(pavement_path)):
        try:
            import bike_routing_core  # type: ignore

            if hasattr(bike_routing_core, "RustPavementCurbIndex"):
                rust_pave_idx = bike_routing_core.RustPavementCurbIndex.from_pavement_file(str(pavement_path))
                pavement_polygon_count = int(rust_pave_idx.polygon_count())
                if hasattr(bike_routing_core, "rust_write_pavement_geojson_from_file"):
                    rust_pave_writer = bike_routing_core.rust_write_pavement_geojson_from_file
        except Exception:
            rust_pave_idx = None
            rust_pave_writer = None

    if rust_pave_idx is None and pavement_path:
        pavement_features = load_pavement_features(pavement_path)
        pavement_polygon_count = len(pavement_features)

    has_pavement = pavement_polygon_count > 0
    marking_features: list[dict] = []
    marking_stats: dict = {}
    if enable_markings and has_pavement:
        marking_features, marking_stats = build_road_markings_features(
            pavement_features if rust_pave_idx is None else None,
            osm_paths=cfg.get("osm_paths"),
            osm_data=cfg.get("osm_data"),
            curb_index=rust_pave_idx,
        )

    curb_stats: dict = {}
    if has_pavement:
        valid_features, curb_stats = prepare_curb_snapped_bike_features(
            valid_features,
            pavement_features,
            marking_features=marking_features,
            curb_index=rust_pave_idx,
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

    pavement_out_path = None
    pavement_size_bytes = 0
    with tempfile.TemporaryDirectory(prefix="bike-routes-tiles-") as tmpdir:
        tmp_geojson = os.path.join(tmpdir, "bike_routes.geojson")
        with open(tmp_geojson, "w", encoding="utf-8") as handle:
            json.dump(compile_fc, handle, separators=(",", ":"))

        out_path, size_bytes = compile_geojson_file_to_pmtiles(
            tmp_geojson,
            output_path=output_path,
            layer_name=layer_name,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
        )

        if has_pavement and pavement_output_path and not skip_pavement_tiles:
            tmp_pavement_geojson = os.path.join(tmpdir, "road_pavement.geojson")
            if rust_pave_writer is not None and pavement_path:
                rust_pave_writer(str(pavement_path), tmp_pavement_geojson, PAVEMENT_LAYER_NAME, 15, 15)
            else:
                if not pavement_features and pavement_path:
                    pavement_features = load_pavement_features(pavement_path)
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

            pavement_out_path, pavement_size_bytes = compile_pavement_geojson_to_pmtiles(
                tmp_pavement_geojson,
                output_path=str(pavement_output_path),
                markings_geojson_path=tmp_markings_geojson,
            )
        elif pavement_output_path and not skip_pavement_tiles and not has_pavement:
            stale_pavement_path = os.path.abspath(str(pavement_output_path))
            if os.path.isfile(stale_pavement_path):
                os.unlink(stale_pavement_path)

    stats = {
        "input_features": len(features),
        "output_features": len(valid_features),
        "pavement_polygons": pavement_polygon_count,
        "output_path": out_path,
        "pmtiles_bytes": size_bytes,
        "pavement_output_path": pavement_out_path,
        "pavement_pmtiles_bytes": pavement_size_bytes,
        **curb_stats,
        **marking_stats,
    }
    return geojson, stats
