"""Ordered, zero-global-state runner for the Colorado Bike Map vector-tile pipeline.

Every stage obeys the uniform contract:
    ``stage_fn(geojson: dict, config: dict) -> tuple[dict, dict]``

Stages execute in canonical order:
  1. ``ingest_gis``          -> ``01_ingest_gis.geojson``
  2. ``gis_hygiene``         -> ``02_gis_hygiene.geojson``
  3. ``conflate_gis_to_osm`` -> ``03_conflate_gis_to_osm.geojson``
  4. ``overview_select``     -> ``04_overview_select.geojson``
  5. ``overview_optimize``   -> ``05_overview_optimize.geojson``
  6. ``compile_pmtiles``     -> compiles PMTiles via tippecanoe
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import json
import os
import time

from . import (
    compile_pmtiles,
    gis_hygiene,
    ingest_gis,
    osm_conflation,
    overview_optimize,
    overview_select,
)
from .common import copy_geojson

StageFn = Callable[[dict | None, dict], tuple[dict, dict]]

STAGE_ORDER: tuple[str, ...] = (
    "ingest_gis",
    "gis_hygiene",
    "conflate_gis_to_osm",
    "overview_select",
    "overview_optimize",
    "compile_pmtiles",
)

STAGE_DUMP_FILENAMES: dict[str, str] = {
    "ingest_gis": "01_ingest_gis.geojson",
    "gis_hygiene": "02_gis_hygiene.geojson",
    "conflate_gis_to_osm": "03_conflate_gis_to_osm.geojson",
    "overview_select": "04_overview_select.geojson",
    "overview_optimize": "05_overview_optimize.geojson",
}

DEFAULT_STAGE_REGISTRY: dict[str, StageFn] = {
    "ingest_gis": ingest_gis.run,
    "gis_hygiene": gis_hygiene.run,
    "conflate_gis_to_osm": osm_conflation.run,
    "overview_select": overview_select.run,
    "overview_optimize": overview_optimize.run,
    "compile_pmtiles": compile_pmtiles.run,
}

VALID_SOURCES: frozenset[str] = frozenset({"osm_conflated", "gis"})


def _json_safe(obj: object) -> object:
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items() if not callable(v) and k != "osm_data"}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


def resolve_active_stages(
    *,
    source: str = "osm_conflated",
    skip_stages: Iterable[str] | None = None,
    only_stages: Iterable[str] | None = None,
    stage_order: tuple[str, ...] = STAGE_ORDER,
) -> list[str]:
    """Validate stage flags and return the ordered list of stages to execute."""
    if source not in VALID_SOURCES:
        raise ValueError(f"Unsupported pipeline source {source!r}; expected one of {sorted(VALID_SOURCES)}")

    known = set(stage_order)
    skip_set = {s.strip() for s in (skip_stages or ()) if s and s.strip()}
    unknown_skip = sorted(skip_set - known)
    if unknown_skip:
        raise ValueError(f"Unknown stage(s) in skip_stages: {', '.join(unknown_skip)}")

    only_list = [s.strip() for s in (only_stages or ()) if s and s.strip()]
    if only_list:
        unknown_only = sorted(set(only_list) - known)
        if unknown_only:
            raise ValueError(f"Unknown stage(s) in only_stages: {', '.join(unknown_only)}")
        active = [s for s in stage_order if s in only_list]
    else:
        active = list(stage_order)

    if source == "gis":
        skip_set.add("conflate_gis_to_osm")

    return [s for s in active if s not in skip_set]


def run_pipeline(
    geojson: dict | None = None,
    *,
    source: str = "osm_conflated",
    skip_stages: Iterable[str] | None = None,
    only_stages: Iterable[str] | None = None,
    global_config: dict | None = None,
    stage_configs: dict[str, dict] | None = None,
    dump_stages_dir: str | None = None,
    stage_registry: dict[str, StageFn] | None = None,
    stage_order: tuple[str, ...] = STAGE_ORDER,
) -> tuple[dict, dict]:
    """Execute the vector-tile pipeline cleanly with zero global state and zero input mutation.

    Returns ``(final_geojson, pipeline_summary)``.
    """
    t_total = time.monotonic()
    registry = dict(DEFAULT_STAGE_REGISTRY)
    if stage_registry:
        registry.update(stage_registry)

    active_stages = resolve_active_stages(
        source=source,
        skip_stages=skip_stages,
        only_stages=only_stages,
        stage_order=stage_order,
    )
    active_set = set(active_stages)

    g_cfg = dict(global_config or {})
    s_cfgs = {k: dict(v) for k, v in (stage_configs or {}).items()}

    if dump_stages_dir:
        os.makedirs(dump_stages_dir, exist_ok=True)

    # Protect caller input from any mutation even if a custom stage misbehaves
    current: dict | None = copy_geojson(geojson) if geojson is not None else None

    stage_records: list[dict] = []
    for stage_name in stage_order:
        if stage_name not in active_set:
            if dump_stages_dir and stage_name in STAGE_DUMP_FILENAMES:
                stale_path = os.path.join(dump_stages_dir, STAGE_DUMP_FILENAMES[stage_name])
                if os.path.isfile(stale_path):
                    os.unlink(stale_path)
            stage_records.append({
                "stage": stage_name,
                "status": "skipped",
                "elapsed_seconds": 0.0,
            })
            continue

        fn = registry.get(stage_name)
        if fn is None:
            raise ValueError(f"No stage function registered for {stage_name!r}")

        # If ingest_gis was skipped and current is None, load input_geojson if given
        if current is None and stage_name != "ingest_gis":
            input_path = g_cfg.get("input_geojson")
            if input_path:
                with open(os.path.abspath(str(input_path)), "r", encoding="utf-8") as handle:
                    current = json.load(handle)
            else:
                raise ValueError(
                    f"Stage {stage_name!r} requires input GeoJSON (include 'ingest_gis', pass geojson, or set input_geojson)."
                )

        merged_cfg = {**g_cfg, **s_cfgs.get(stage_name, {})}
        in_count = len((current or {}).get("features") or [])

        t0 = time.monotonic()
        current, stage_stats = fn(current, merged_cfg)
        elapsed = round(time.monotonic() - t0, 4)

        out_count = len((current or {}).get("features") or [])
        dump_path = None
        if dump_stages_dir and stage_name in STAGE_DUMP_FILENAMES and current is not None:
            dump_path = os.path.join(dump_stages_dir, STAGE_DUMP_FILENAMES[stage_name])
            with open(dump_path, "w", encoding="utf-8") as handle:
                json.dump(current, handle, separators=(",", ":"))

        stage_records.append({
            "stage": stage_name,
            "status": "completed",
            "elapsed_seconds": elapsed,
            "input_features": in_count,
            "output_features": out_count,
            "dump_path": dump_path,
            "config": _json_safe(merged_cfg),
            "stats": _json_safe(stage_stats or {}),
        })

    if current is None:
        current = {"type": "FeatureCollection", "features": []}

    summary = {
        "source": source,
        "active_stages": active_stages,
        "total_elapsed_seconds": round(time.monotonic() - t_total, 4),
        "final_feature_count": len(current.get("features") or []),
        "stages": stage_records,
    }

    if dump_stages_dir:
        summary_path = os.path.join(dump_stages_dir, "pipeline_summary.json")
        with open(summary_path, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2)
            handle.write("\n")
        summary["summary_path"] = summary_path

    return current, summary
