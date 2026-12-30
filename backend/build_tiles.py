#!/usr/bin/env python3
"""Export official bike-routes GeoJSON through the modular tile_pipeline and compile backend/bike-routes.pmtiles."""

import argparse
import json
import os
import sys

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from tile_pipeline.common import (
    DEFAULT_LAYER_NAME,
    DEFAULT_MAX_ZOOM,
    DEFAULT_MIN_ZOOM,
    DEFAULT_TIER_MIN_ZOOM,
)
from tile_pipeline.compile_pmtiles import (
    DEFAULT_OUTPUT_PATH,
    DEFAULT_PAVEMENT_OUTPUT_PATH,
    compile_geojson_file_to_pmtiles,
)
from tile_pipeline.ingest_gis import attach_base_tippecanoe_zooms
from tile_pipeline.runner import STAGE_ORDER, VALID_SOURCES, run_pipeline


def attach_tippecanoe_zooms(geojson, layer_name=DEFAULT_LAYER_NAME, min_zoom=DEFAULT_MIN_ZOOM):
    """Attach per-feature tippecanoe minzoom from bike_tier for road-map progressive disclosure."""
    return attach_base_tippecanoe_zooms(
        geojson,
        layer_name=layer_name,
        min_zoom=min_zoom,
    )


def _print_pipeline_summary(summary):
    parts = []
    for rec in summary.get("stages") or []:
        name = rec["stage"]
        if rec["status"] == "skipped":
            parts.append(f"{name}=skipped")
        else:
            parts.append(
                f"{name}:{rec.get('input_features', 0)}->{rec.get('output_features', 0)}"
                f"({rec.get('elapsed_seconds', 0.0):.2f}s)"
            )
    print(
        f"Tile pipeline [{summary.get('source')}] finished in "
        f"{summary.get('total_elapsed_seconds', 0.0):.2f}s "
        f"({summary.get('final_feature_count', 0)} features): " + " | ".join(parts)
    )


def export_bike_routes_geojson(
    region_id=None,
    output_path=None,
    layer_name=DEFAULT_LAYER_NAME,
    min_zoom=DEFAULT_MIN_ZOOM,
    max_zoom=DEFAULT_MAX_ZOOM,
    generalize_corridors=True,
    *,
    source="osm_conflated",
    skip_stages=None,
    only_stages=None,
    input_geojson=None,
    dump_stages_dir=None,
    stage_configs=None,
    return_summary=False,
):
    """Run the modular tile pipeline (without compile_pmtiles) and return the GeoJSON."""
    skips = list(skip_stages or [])
    if "compile_pmtiles" not in skips:
        skips.append("compile_pmtiles")
    if not generalize_corridors:
        for st in ("overview_select", "overview_optimize"):
            if st not in skips:
                skips.append(st)

    global_cfg = {
        "region_id": region_id,
        "input_geojson": input_geojson,
        "layer_name": layer_name,
        "min_zoom": int(min_zoom),
        "max_zoom": int(max_zoom),
    }
    geojson, summary = run_pipeline(
        source=source,
        skip_stages=skips,
        only_stages=only_stages,
        global_config=global_cfg,
        stage_configs=stage_configs,
        dump_stages_dir=dump_stages_dir,
    )
    _print_pipeline_summary(summary)

    if output_path:
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as handle:
            json.dump(geojson, handle, separators=(",", ":"))
    if return_summary:
        return geojson, summary
    return geojson


def compile_geojson_to_pmtiles(
    geojson_path,
    output_path=DEFAULT_OUTPUT_PATH,
    layer_name=DEFAULT_LAYER_NAME,
    min_zoom=DEFAULT_MIN_ZOOM,
    max_zoom=DEFAULT_MAX_ZOOM,
):
    """Compile a GeoJSON FeatureCollection file into a PMTiles v3 archive via tippecanoe."""
    out_path, _size_bytes = compile_geojson_file_to_pmtiles(
        geojson_path,
        output_path=output_path,
        layer_name=layer_name,
        min_zoom=min_zoom,
        max_zoom=max_zoom,
    )
    return out_path


def build_bike_routes_tiles(
    output_path=DEFAULT_OUTPUT_PATH,
    region_id=None,
    geojson_path=None,
    min_zoom=DEFAULT_MIN_ZOOM,
    max_zoom=DEFAULT_MAX_ZOOM,
    generalize_corridors=True,
    *,
    pavement_output_path=DEFAULT_PAVEMENT_OUTPUT_PATH,
    skip_pavement_tiles=False,
    source="osm_conflated",
    skip_stages=None,
    only_stages=None,
    input_geojson=None,
    dump_stages_dir=None,
    stage_configs=None,
):
    """Run the full modular tile pipeline (or compile pre-exported --geojson directly) into PMTiles."""
    if geojson_path:
        return compile_geojson_to_pmtiles(
            geojson_path,
            output_path=output_path,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
        )

    skips = list(skip_stages or [])
    if not generalize_corridors:
        for st in ("overview_select", "overview_optimize"):
            if st not in skips:
                skips.append(st)

    global_cfg = {
        "region_id": region_id,
        "input_geojson": input_geojson,
        "output_path": output_path,
        "pavement_output_path": pavement_output_path,
        "skip_pavement_tiles": bool(skip_pavement_tiles),
        "layer_name": DEFAULT_LAYER_NAME,
        "min_zoom": int(min_zoom),
        "max_zoom": int(max_zoom),
    }
    _geojson, summary = run_pipeline(
        source=source,
        skip_stages=skips,
        only_stages=only_stages,
        global_config=global_cfg,
        stage_configs=stage_configs,
        dump_stages_dir=dump_stages_dir,
    )
    _print_pipeline_summary(summary)
    compile_rec = next(
        (
            rec
            for rec in (summary.get("stages") or [])
            if rec.get("stage") == "compile_pmtiles" and rec.get("status") == "completed"
        ),
        None,
    )
    if compile_rec is None:
        return None
    reported_out = (compile_rec.get("stats") or {}).get("output_path") or output_path
    return os.path.abspath(str(reported_out))


def _parse_only_stages(raw):
    if not raw:
        return None
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build backend/bike-routes.pmtiles via the modular vector-tile pipeline."
    )
    parser.add_argument("--output", default=DEFAULT_OUTPUT_PATH, help="Output bike-routes PMTiles path")
    parser.add_argument(
        "--pavement-output",
        default=DEFAULT_PAVEMENT_OUTPUT_PATH,
        help="Output road-pavement PMTiles path (road_pavement + road_markings layers)",
    )
    parser.add_argument(
        "--skip-pavement-tiles",
        action="store_true",
        help="Skip compiling road-pavement.pmtiles (fast bike-routes-only rebuild while preserving curb snapping)",
    )
    parser.add_argument("--region", default=None, help="Region ID (defaults to unified front_range)")
    parser.add_argument(
        "--geojson",
        default=None,
        help="Optional pre-exported final GeoJSON path to compile directly via tippecanoe",
    )
    parser.add_argument(
        "--input-geojson",
        default=None,
        help="Optional cached Stage 1 GeoJSON (e.g. 01_ingest_gis.geojson) to feed into the pipeline",
    )
    parser.add_argument(
        "--export-geojson",
        default=None,
        help="Export final GeoJSON to this path and exit without running tippecanoe",
    )
    parser.add_argument(
        "--source",
        choices=sorted(VALID_SOURCES),
        default="osm_conflated",
        help="Pipeline geometry source: osm_conflated (default) or raw gis",
    )
    parser.add_argument(
        "--skip-stage",
        action="append",
        default=[],
        metavar="STAGE",
        help=f"Skip a pipeline stage (repeatable; choices: {', '.join(STAGE_ORDER)})",
    )
    parser.add_argument(
        "--only-stages",
        default=None,
        metavar="STAGES",
        help=f"Comma-separated subset of stages to run (choices: {', '.join(STAGE_ORDER)})",
    )
    parser.add_argument(
        "--dump-stages",
        default=None,
        metavar="DIR",
        help="Directory to dump 01..05 stage GeoJSONs and pipeline_summary.json",
    )
    parser.add_argument("--min-zoom", type=int, default=DEFAULT_MIN_ZOOM)
    parser.add_argument("--max-zoom", type=int, default=DEFAULT_MAX_ZOOM)
    parser.add_argument(
        "--no-generalize",
        action="store_true",
        help="Disable overview selection and iterative minzoom optimization stages",
    )
    args = parser.parse_args(argv)

    generalize_corridors = not args.no_generalize
    only_stages = _parse_only_stages(args.only_stages)

    if args.export_geojson:
        geojson = export_bike_routes_geojson(
            region_id=args.region,
            output_path=args.export_geojson,
            min_zoom=args.min_zoom,
            max_zoom=args.max_zoom,
            generalize_corridors=generalize_corridors,
            source=args.source,
            skip_stages=args.skip_stage,
            only_stages=only_stages,
            input_geojson=args.input_geojson,
            dump_stages_dir=args.dump_stages,
        )
        print(f"Exported {len(geojson.get('features') or [])} features to {args.export_geojson}")
        return 0

    build_bike_routes_tiles(
        output_path=args.output,
        region_id=args.region,
        geojson_path=args.geojson,
        min_zoom=args.min_zoom,
        max_zoom=args.max_zoom,
        generalize_corridors=generalize_corridors,
        pavement_output_path=args.pavement_output,
        skip_pavement_tiles=args.skip_pavement_tiles,
        source=args.source,
        skip_stages=args.skip_stage,
        only_stages=only_stages,
        input_geojson=args.input_geojson,
        dump_stages_dir=args.dump_stages,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
