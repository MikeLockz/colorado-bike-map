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

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUTPUT_PATH = os.path.join(BACKEND_DIR, "bike-routes.pmtiles")

DEFAULT_CONFIG: dict = {
    "output_path": DEFAULT_OUTPUT_PATH,
    "layer_name": DEFAULT_LAYER_NAME,
    "min_zoom": DEFAULT_MIN_ZOOM,
    "max_zoom": DEFAULT_MAX_ZOOM,
}


def compile_geojson_file_to_pmtiles(
    geojson_path: str,
    *,
    output_path: str = DEFAULT_OUTPUT_PATH,
    layer_name: str = DEFAULT_LAYER_NAME,
    min_zoom: int = DEFAULT_MIN_ZOOM,
    max_zoom: int = DEFAULT_MAX_ZOOM,
) -> tuple[str, int]:
    """Compile a GeoJSON file on disk into PMTiles v3 via ``tippecanoe``."""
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
            f"--layer={layer_name}",
            "--name=Colorado Bike Map Official Bike Routes",
            "--description=Official Front Range bike paths, protected lanes, bike lanes, and designated bike routes",
            "--order-descending-by=bike_tier",
            "--coalesce-densest-as-needed",
            "--extend-zooms-if-still-dropping",
            geojson_path,
        ]
        subprocess.run(cmd, check=True)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, abs_out)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    size_bytes = os.path.getsize(abs_out)
    print(f"Built {abs_out} ({size_bytes / 1024.0:.1f} KiB, z{min_zoom}-z{max_zoom}, layer={layer_name})")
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

    compile_fc = {"type": "FeatureCollection", "features": valid_features}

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

    stats = {
        "input_features": len(features),
        "output_features": len(features),
        "output_path": out_path,
        "pmtiles_bytes": size_bytes,
    }
    return geojson, stats
