"""Stage 1: Ingest official GIS bike inventory and attach base tippecanoe tier minzooms.

Contract: ``run(geojson: dict | None, config: dict) -> tuple[dict, dict]`` (zero input mutation).

Supports three input modes (in precedence order):
  1. ``geojson`` already provided in memory (copied cleanly).
  2. ``config["input_geojson"]`` file path (reuses cached ``01_ingest_gis.geojson`` for fast iteration).
  3. Fresh export via ``app.build_bike_routes_geojson(region_id, simplify=False, store=False)``.
"""

from __future__ import annotations

import json
import os
import sys

from .common import (
    DEFAULT_LAYER_NAME,
    DEFAULT_MIN_ZOOM,
    DEFAULT_TIER_MIN_ZOOM,
    copy_geojson,
    resolve_bike_route_width_m,
)

DEFAULT_CONFIG: dict = {
    "region_id": None,
    "input_geojson": None,
    "layer_name": DEFAULT_LAYER_NAME,
    "min_zoom": DEFAULT_MIN_ZOOM,
    "include_official_loops": True,
}


def attach_base_tippecanoe_zooms(
    geojson: dict,
    *,
    layer_name: str = DEFAULT_LAYER_NAME,
    min_zoom: int = DEFAULT_MIN_ZOOM,
    tier_zooms: dict[int, int] | None = None,
    preserve_existing_minzoom: bool = False,
) -> dict:
    """Attach per-feature tippecanoe minzoom & layer from bike_tier (in place on a fresh copy)."""
    if tier_zooms is None:
        app_mod = sys.modules.get("app")
        tier_zooms = getattr(app_mod, "BIKE_TIER_MIN_ZOOM", DEFAULT_TIER_MIN_ZOOM) if app_mod is not None else DEFAULT_TIER_MIN_ZOOM

    floor_zoom = int(min_zoom)
    for feat in geojson.get("features") or []:
        props = feat.get("properties")
        if not isinstance(props, dict):
            props = {}
            feat["properties"] = props
        props["width_m"] = resolve_bike_route_width_m(props)
        try:
            tier = int(props.get("bike_tier") or 4)
        except (TypeError, ValueError):
            tier = 4
        tip_meta = dict(feat.get("tippecanoe") or {})
        if preserve_existing_minzoom and tip_meta.get("minzoom") is not None:
            feat_min_zoom = max(floor_zoom, int(tip_meta["minzoom"]))
        else:
            feat_min_zoom = max(floor_zoom, int(tier_zooms.get(tier, 13)))
        tip_meta["minzoom"] = feat_min_zoom
        tip_meta["layer"] = layer_name
        feat["tippecanoe"] = tip_meta
    return geojson


def run(geojson: dict | None, config: dict | None = None) -> tuple[dict, dict]:
    """Ingest official GIS bike inventory and attach base tier minzoom metadata."""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    layer_name = str(cfg.get("layer_name") or DEFAULT_LAYER_NAME)
    min_zoom = int(cfg.get("min_zoom", DEFAULT_MIN_ZOOM))
    input_path = cfg.get("input_geojson")
    region_id = cfg.get("region_id")
    include_official_loops = bool(cfg.get("include_official_loops", True))

    if geojson is not None:
        out = copy_geojson(geojson)
        source_mode = "memory"
    elif input_path:
        abs_path = os.path.abspath(str(input_path))
        with open(abs_path, "r", encoding="utf-8") as handle:
            out = json.load(handle)
        source_mode = "input_geojson"
    else:
        from app import UNIFIED_GRAPH_ID, build_bike_routes_geojson

        target_region = region_id or UNIFIED_GRAPH_ID
        out = build_bike_routes_geojson(
            target_region,
            simplify=False,
            store=False,
            include_official_loops=include_official_loops,
        )
        source_mode = "app_export"

    attach_base_tippecanoe_zooms(
        out,
        layer_name=layer_name,
        min_zoom=min_zoom,
        preserve_existing_minzoom=bool(cfg.get("preserve_existing_minzoom", False)),
    )

    stats = {
        "source_mode": source_mode,
        "region_id": region_id or "front_range",
        "output_features": len(out.get("features") or []),
    }
    return out, stats
