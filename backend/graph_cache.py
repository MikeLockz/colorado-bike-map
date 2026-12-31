import os
import sys
import json
import hashlib
import pickle
import gzip
import tempfile
import datetime
try:
    import networkx as nx
except Exception:
    nx = None

# --- Constants & Versioning ---
# GRAPH_CACHE_FORMAT_VERSION should be bumped whenever the structure of the serialized bundle changes.
GRAPH_CACHE_FORMAT_VERSION = 2

# GRAPH_BUILD_VERSION should be bumped whenever the graph building or weighting logic in app.py changes.
GRAPH_BUILD_VERSION = 27
DEFAULT_BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS = "1.5"

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
GRAPH_CACHE_DIR = os.path.join(BACKEND_DIR, ".graph_cache")

# --- Configuration & Defaults ---
# Moved from app.py to prevent circular imports during CLI/sync usage.
UNIFIED_GRAPH_ID = "front_range"
UNIFIED_SERVICE_BBOX = (39.52, -105.30, 40.42, -104.70)

# Unified graph configuration merges clipped OSM PBF and pluggable municipal/county/regional GIS
# overlays into a single connected routing graph covering Boulder, Superior, Louisville,
# Lafayette, Erie, Gunbarrel, Broomfield, Westminster, Arvada, Golden, Wheat Ridge,
# Lakewood, Denver, Englewood, Sheridan, Littleton, Greenwood Village, Centennial,
# Highlands Ranch, Aurora, Thornton, Northglenn, Commerce City, Brighton, Longmont,
# Lyons, Berthoud, Loveland, and surrounding corridors.
UNIFIED_GRAPH_CONFIG = {
    "id": UNIFIED_GRAPH_ID,
    "name": "Boulder, Broomfield, Denver Metro & North Front Range",
    "bbox": UNIFIED_SERVICE_BBOX,
    "center": (39.97, -105.00),
    "default_zoom": 10,
    "capabilities": {"playgrounds": True, "official_routes": True},
    "osm_cache_files": [
        os.path.join(BACKEND_DIR, "front_range.osm.pbf"),
    ],
    "stress_cache_files": [
        os.path.join(BACKEND_DIR, "boulder_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "broomfield_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "denver_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "westminster_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "arvada_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "lakewood_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "erie_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "englewood_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "sheridan_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "littleton_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "greenwood_village_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "centennial_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "aurora_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "thornton_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "brighton_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "longmont_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "berthoud_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "loveland_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "boulder_county_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "jeffco_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "adams_county_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "arapahoe_county_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "larimer_county_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "weld_county_bike_stress_data.json"),
        os.path.join(BACKEND_DIR, "drcog_bike_stress_data.json"),
    ],
    "offstreet_cache_files": [
        os.path.join(BACKEND_DIR, "boulder_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "broomfield_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "denver_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "westminster_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "arvada_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "lakewood_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "erie_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "englewood_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "sheridan_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "littleton_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "greenwood_village_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "centennial_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "ssprd_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "aurora_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "thornton_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "brighton_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "longmont_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "lyons_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "berthoud_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "loveland_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "boulder_county_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "jeffco_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "adams_county_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "douglas_county_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "drcog_bike_offstreet_data.json"),
        os.path.join(BACKEND_DIR, "cotrex_bike_offstreet_data.json"),
    ],
    "elevation_grid_file": os.path.join(BACKEND_DIR, "front_range_elevation_grid.bin"),
    "drcog_counts_file": os.path.join(BACKEND_DIR, "drcog_bike_counts.json"),
    "drcog_corridors_file": os.path.join(BACKEND_DIR, "drcog_active_corridors.json"),
    "playgrounds_cache_files": [
        os.path.join(BACKEND_DIR, "boulder_playground_data.json"),
        os.path.join(BACKEND_DIR, "broomfield_playground_data.json"),
        os.path.join(BACKEND_DIR, "westminster_playground_data.json"),
        os.path.join(BACKEND_DIR, "denver_playground_data.json"),
        os.path.join(BACKEND_DIR, "greenwood_village_playground_data.json"),
        os.path.join(BACKEND_DIR, "ssprd_playground_data.json"),
        os.path.join(BACKEND_DIR, "douglas_county_playground_data.json"),
        os.path.join(BACKEND_DIR, "aurora_playground_data.json"),
        os.path.join(BACKEND_DIR, "northglenn_playground_data.json"),
        os.path.join(BACKEND_DIR, "commerce_city_playground_data.json"),
        os.path.join(BACKEND_DIR, "adams_county_playground_data.json"),
    ],
    "place_cache_files": [
        os.path.join(BACKEND_DIR, "boulder_place_osm_data.json"),
        os.path.join(BACKEND_DIR, "broomfield_place_osm_data.json"),
        os.path.join(BACKEND_DIR, "corridor_place_osm_data.json"),
        os.path.join(BACKEND_DIR, "north_front_range_place_osm_data.json"),
    ],
}

# Named map areas / bookmarks. All areas share the unified routing graph so routes
# can seamlessly cross municipal boundaries while preserving region-scoped API aliases.
REGIONS = {
    "boulder": {
        "name": "Boulder",
        "display_order": 0,
        "bbox": (39.96, -105.30, 40.09, -105.18),
        "center": (40.015, -105.24),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 0,
        "osm_cache_file": os.path.join(BACKEND_DIR, "boulder_osm_data.json"),
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "boulder_playground_data.json"),
        "stress_cache_file": os.path.join(BACKEND_DIR, "boulder_bike_stress_data.json"),
        "offstreet_cache_file": os.path.join(BACKEND_DIR, "boulder_bike_offstreet_data.json"),
        "playground_url": "https://opendata.arcgis.com/datasets/b1297c2328b343528f70dfd78c6de459_1.geojson",
        "stress_url": "https://opendata.arcgis.com/datasets/e20bc9b72c3b4d0fac167d722a7cf1b7_0.geojson",
        "offstreet_url": "https://opendata.arcgis.com/datasets/8cae0bbbd3154abe8264fa349b8f245f_0.geojson",
    },
    "broomfield": {
        "name": "Broomfield",
        "display_order": 1,
        "bbox": (39.88, -105.17, 40.03, -104.98),
        "center": (39.94, -105.075),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 1,
        "osm_cache_file": os.path.join(BACKEND_DIR, "broomfield_osm_data.json"),
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "broomfield_playground_data.json"),
        "stress_cache_file": os.path.join(BACKEND_DIR, "broomfield_bike_stress_data.json"),
        "offstreet_cache_file": os.path.join(BACKEND_DIR, "broomfield_bike_offstreet_data.json"),
        "playground_url": None,
        "stress_url": None,
        "offstreet_url": "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Trails/FeatureServer/0/query?where=1%3D1&outFields=*&returnGeometry=true&outSR=4326&f=geojson",
    },
    "louisville_lafayette": {
        "name": "Louisville & Lafayette",
        "display_order": 2,
        "bbox": (39.96, -105.17, 40.02, -105.07),
        "center": (39.985, -105.115),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 2,
    },
    "superior": {
        "name": "Superior",
        "display_order": 3,
        "bbox": (39.915, -105.195, 39.962, -105.125),
        "center": (39.946, -105.162),
        "default_zoom": 14,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 3,
    },
    "erie": {
        "name": "Erie",
        "display_order": 4,
        "bbox": (40.02, -105.095, 40.085, -104.995),
        "center": (40.050, -105.050),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 4,
    },
    "westminster": {
        "name": "Westminster",
        "display_order": 5,
        "bbox": (39.85, -105.12, 39.91, -104.99),
        "center": (39.885, -105.055),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 5,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "westminster_playground_data.json"),
    },
    "arvada": {
        "name": "Arvada",
        "display_order": 6,
        "bbox": (39.77, -105.19, 39.86, -105.03),
        "center": (39.810, -105.100),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 6,
    },
    "golden": {
        "name": "Golden",
        "display_order": 7,
        "bbox": (39.71, -105.26, 39.79, -105.15),
        "center": (39.755, -105.221),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 7,
    },
    "lakewood": {
        "name": "Lakewood & Wheat Ridge",
        "display_order": 8,
        "bbox": (39.66, -105.17, 39.79, -105.04),
        "center": (39.725, -105.095),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 8,
    },
    "denver": {
        "name": "Denver",
        "display_order": 9,
        "bbox": (39.65, -105.06, 39.80, -104.88),
        "center": (39.745, -104.990),
        "default_zoom": 12,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 9,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "denver_playground_data.json"),
    },
    "englewood": {
        "name": "Englewood & Sheridan",
        "display_order": 10,
        "bbox": (39.62, -105.05, 39.675, -104.96),
        "center": (39.648, -104.995),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 10,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "ssprd_playground_data.json"),
    },
    "littleton": {
        "name": "Littleton",
        "display_order": 11,
        "bbox": (39.565, -105.08, 39.635, -104.96),
        "center": (39.608, -105.017),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 11,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "ssprd_playground_data.json"),
    },
    "greenwood_village": {
        "name": "Greenwood Village & Cherry Creek",
        "display_order": 12,
        "bbox": (39.595, -104.97, 39.665, -104.80),
        "center": (39.622, -104.890),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 12,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "greenwood_village_playground_data.json"),
    },
    "centennial": {
        "name": "Centennial",
        "display_order": 13,
        "bbox": (39.555, -105.00, 39.605, -104.80),
        "center": (39.580, -104.895),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 13,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "ssprd_playground_data.json"),
    },
    "highlands_ranch": {
        "name": "Highlands Ranch",
        "display_order": 14,
        "bbox": (39.52, -105.06, 39.575, -104.88),
        "center": (39.550, -104.970),
        "default_zoom": 13,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 14,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "douglas_county_playground_data.json"),
    },
    "aurora": {
        "name": "Aurora",
        "display_order": 15,
        "bbox": (39.595, -104.88, 39.775, -104.70),
        "center": (39.710, -104.810),
        "default_zoom": 12,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 15,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "aurora_playground_data.json"),
    },
    "thornton_northglenn": {
        "name": "Thornton & Northglenn",
        "display_order": 16,
        "bbox": (39.85, -105.01, 39.99, -104.87),
        "center": (39.905, -104.965),
        "default_zoom": 12,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 16,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "northglenn_playground_data.json"),
    },
    "brighton_commerce_city": {
        "name": "Brighton & Commerce City",
        "display_order": 17,
        "bbox": (39.775, -104.96, 40.04, -104.70),
        "center": (39.885, -104.845),
        "default_zoom": 12,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 17,
        "playgrounds_cache_file": os.path.join(BACKEND_DIR, "commerce_city_playground_data.json"),
    },
    "longmont": {
        "name": "Longmont & Lyons",
        "display_order": 18,
        "bbox": (40.10, -105.30, 40.25, -104.96),
        "center": (40.167, -105.102),
        "default_zoom": 12,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 18,
    },
    "loveland_berthoud": {
        "name": "Loveland & Berthoud",
        "display_order": 19,
        "bbox": (40.27, -105.26, 40.42, -104.93),
        "center": (40.380, -105.075),
        "default_zoom": 12,
        "capabilities": {"playgrounds": True, "official_routes": True},
        "build_priority": 19,
    },
}

DEFAULT_WEIGHTS = {
    "separated_path": 0.5,
    "sharrow_minor": 1.5,
    "sidewalk": 2.0,
    "residential": 0.7,
    "busy_with_lane": 5.0,
    "busy_with_sharrow": 8.0,
    "busy_undesignated": 15.0,
    "sidewalk_forced": 6.0,
    "crossing_safe": 1.0,
    "crossing_unsafe": 6.0,
    "stress_low": 0.7,
    "stress_high": 2.0,
    "offstreet_multiuse": 0.8,
    "offstreet_soft_surface": 1.0,
    "ebike_restricted": 1.0,
    "facility_designated_route": 0.55,
    "facility_protected_lane": 0.20,
    "facility_onstreet_lane": 0.55,
    "facility_bikeable_shoulder": 0.65,
    "facility_contraflow": 0.45,
    "hill_penalty": 1.0,
    "signed_bike_route": 0.90,
}

# --- Cache Utilities ---

def hash_file(filepath):
    """Compute SHA-256 hash of a file in 64KB chunks to keep memory usage low."""
    if not filepath or not os.path.exists(filepath):
        return None
    sha256 = hashlib.sha256()
    try:
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                sha256.update(chunk)
        return sha256.hexdigest()
    except Exception as e:
        print(f"[Cache] Error hashing file {filepath}: {e}")
        return None

def make_config_fingerprint(region_id, region_config, weights):
    """Generate a stable fingerprint from region configuration and default weights."""
    relevant_config = {
        "name": region_config.get("name"),
        "bbox": region_config.get("bbox"),
        "capabilities": region_config.get("capabilities"),
        "bike_route_simplification_tolerance_meters": os.environ.get(
            "BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS",
            DEFAULT_BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS,
        ),
    }
    payload = {
        "region_id": region_id,
        "region_config": relevant_config,
        "weights": weights
    }
    dumped = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()

def get_cache_dir():
    """Get the target cache directory, prioritizing GRAPH_CACHE_DIR environment variable."""
    return os.environ.get("GRAPH_CACHE_DIR", GRAPH_CACHE_DIR)

def get_cache_path(region_id):
    """Get absolute path to the cached bundle file for a region."""
    return os.path.join(get_cache_dir(), f"{region_id}.graph-cache.pkl")

def get_rust_cache_path(region_id):
    """Get absolute path to the Rust binary cached graph file for a region."""
    return os.path.join(get_cache_dir(), f"{region_id}.graph-cache.bin")

SOURCE_FILE_GROUPS = [
    ("osm_cache_file", "osm_cache_files"),
    ("stress_cache_file", "stress_cache_files"),
    ("offstreet_cache_file", "offstreet_cache_files"),
    ("elevation_grid_file", "elevation_grid_files"),
]

# Optional supplemental datasets that degrade gracefully if absent on disk
OPTIONAL_SOURCE_BASENAMES = {
    "cotrex_bike_offstreet_data.json",
    "front_range_elevation_grid.bin",
    "denver_bike_stress_data.json",
    "denver_bike_offstreet_data.json",
    "westminster_bike_stress_data.json",
    "westminster_bike_offstreet_data.json",
    "arvada_bike_stress_data.json",
    "arvada_bike_offstreet_data.json",
    "lakewood_bike_stress_data.json",
    "lakewood_bike_offstreet_data.json",
    "erie_bike_stress_data.json",
    "erie_bike_offstreet_data.json",
    "jeffco_bike_stress_data.json",
    "jeffco_bike_offstreet_data.json",
    "adams_county_bike_stress_data.json",
    "adams_county_bike_offstreet_data.json",
    "englewood_bike_stress_data.json",
    "englewood_bike_offstreet_data.json",
    "sheridan_bike_stress_data.json",
    "sheridan_bike_offstreet_data.json",
    "littleton_bike_stress_data.json",
    "littleton_bike_offstreet_data.json",
    "greenwood_village_bike_stress_data.json",
    "greenwood_village_bike_offstreet_data.json",
    "centennial_bike_stress_data.json",
    "centennial_bike_offstreet_data.json",
    "ssprd_bike_offstreet_data.json",
    "arapahoe_county_bike_stress_data.json",
    "douglas_county_bike_offstreet_data.json",
    "aurora_bike_stress_data.json",
    "aurora_bike_offstreet_data.json",
    "thornton_bike_stress_data.json",
    "thornton_bike_offstreet_data.json",
    "brighton_bike_stress_data.json",
    "brighton_bike_offstreet_data.json",
    "longmont_bike_stress_data.json",
    "longmont_bike_offstreet_data.json",
    "lyons_bike_offstreet_data.json",
    "berthoud_bike_stress_data.json",
    "berthoud_bike_offstreet_data.json",
    "loveland_bike_stress_data.json",
    "loveland_bike_offstreet_data.json",
    "larimer_county_bike_stress_data.json",
    "weld_county_bike_stress_data.json",
    "north_front_range_place_osm_data.json",
}


def iter_configured_source_files(region_config, single_key, list_key):
    """Return configured source file paths for a group, supporting both single and multi-source configs."""
    paths = []
    multi = region_config.get(list_key)
    if multi:
        for path in multi:
            if path and path not in paths:
                paths.append(path)
    single = region_config.get(single_key)
    if single and single not in paths:
        paths.append(single)
    return paths


def get_source_hashes(region_config):
    """Capture hashes for every graph-affecting source configured for a region or unified graph."""
    hashes = {}
    for single_key, list_key in SOURCE_FILE_GROUPS:
        paths = iter_configured_source_files(region_config, single_key, list_key)
        if region_config.get(list_key) is not None:
            hashes[list_key] = [
                {"file": os.path.basename(path), "sha256": hash_file(path)}
                for path in paths
            ]
        else:
            hashes[single_key] = hash_file(paths[0]) if paths else None
    return hashes


def _find_unhashed_configured_source(region_config, source_hashes):
    """Return the first required configured source filename whose SHA-256 hash is None, or None if all hashed cleanly."""
    for single_key, list_key in SOURCE_FILE_GROUPS:
        if region_config.get(list_key) is not None:
            entries = source_hashes.get(list_key) or []
            for entry in entries:
                fname = entry.get("file") if isinstance(entry, dict) else list_key
                if fname in OPTIONAL_SOURCE_BASENAMES:
                    continue
                if not isinstance(entry, dict) or not entry.get("sha256"):
                    return fname
        else:
            filepath = region_config.get(single_key)
            if filepath and os.path.basename(filepath) not in OPTIONAL_SOURCE_BASENAMES and not source_hashes.get(single_key):
                return os.path.basename(filepath)
    return None


def save_graph_bundle(
    region_id,
    G,
    nodes,
    safe_crossings,
    four_lane_nodes,
    bike_routes_geojson,
    region_config,
    weights,
    expected_source_hashes=None,
    created_at=None,
):
    """Atomically write the graph and companion state to a gzipped pickle cache bundle."""
    try:
        cache_dir = get_cache_dir()
        os.makedirs(cache_dir, exist_ok=True)
        cache_path = get_cache_path(region_id)

        source_hashes = get_source_hashes(region_config)
        unhashed = _find_unhashed_configured_source(region_config, source_hashes)
        if unhashed is not None:
            return False, f"source_hash_failed: {unhashed}"
        if expected_source_hashes is not None and source_hashes != expected_source_hashes:
            return False, "source_files_changed_during_build"

        metadata = {
            "cache_format_version": GRAPH_CACHE_FORMAT_VERSION,
            "graph_build_version": GRAPH_BUILD_VERSION,
            "region_id": region_id,
            "created_at": created_at or datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "python_version": sys.version_info[:2],
            "networkx_version": nx.__version__ if nx is not None else "unknown",
            "source_file_hashes": source_hashes,
            "node_count": G.number_of_nodes() if G is not None else 0,
            "edge_count": G.number_of_edges() if G is not None else 0,
            "config_fingerprint": make_config_fingerprint(region_id, region_config, weights),
        }

        bundle = {
            "G": G,
            "nodes": nodes,
            "safe_crossings": safe_crossings,
            "four_lane_nodes": four_lane_nodes,
            "bike_routes_geojson": bike_routes_geojson,
            "metadata": metadata
        }

        # Write to temporary file first to ensure atomicity.
        # Store uncompressed pickle for maximum local/CI serialization and load speed
        # (CI caches compress the directory automatically with zstd; load_graph_bundle
        # still detects gzip magic bytes for legacy caches).
        fd, temp_path = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f_raw:
                pickle.dump(bundle, f_raw, protocol=pickle.HIGHEST_PROTOCOL)
                f_raw.flush()
                os.fsync(f_raw.fileno())
            if expected_source_hashes is not None and get_source_hashes(region_config) != expected_source_hashes:
                os.remove(temp_path)
                return False, "source_files_changed_during_build"
            os.replace(temp_path, cache_path)
            print(f"[Cache] Successfully serialized graph bundle for {region_id} to {cache_path}")
            return True, "success"
        except Exception as e:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass
            raise e
    except Exception as e:
        print(f"[Cache] Error saving graph bundle for {region_id}: {e}")
        return False, str(e)

def load_graph_bundle(region_id, region_config, weights):
    """Load and validate the graph cache bundle for a region.
    Returns (bundle, "hit" or miss_reason_string)."""
    cache_path = get_cache_path(region_id)
    if not os.path.exists(cache_path):
        return None, "cache_missing"

    try:
        with open(cache_path, "rb") as f_raw:
            magic = f_raw.read(2)
            f_raw.seek(0)
            if magic == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=f_raw, mode="rb") as f_gz:
                    bundle = pickle.load(f_gz)
            else:
                bundle = pickle.load(f_raw)
    except Exception as e:
        print(f"[Cache] Failed to load/unpickle cache bundle for {region_id}: {e}")
        try:
            os.remove(cache_path)
        except Exception as remove_err:
            print(f"[Cache] Failed to delete corrupted cache file {cache_path}: {remove_err}")
        return None, f"pickle_load_failed: {str(e)}"

    metadata = bundle.get("metadata", {})

    # 1. Version validation
    if metadata.get("cache_format_version") != GRAPH_CACHE_FORMAT_VERSION:
        return None, f"format_version_mismatch: got {metadata.get('cache_format_version')}, expected {GRAPH_CACHE_FORMAT_VERSION}"
    if metadata.get("graph_build_version") != GRAPH_BUILD_VERSION:
        return None, f"build_version_mismatch: got {metadata.get('graph_build_version')}, expected {GRAPH_BUILD_VERSION}"

    # 2. Environment compatibility
    if tuple(metadata.get("python_version", [])) != sys.version_info[:2]:
        return None, f"python_version_mismatch: got {metadata.get('python_version')}, expected {sys.version_info[:2]}"
    expected_nx = nx.__version__ if nx is not None else "unknown"
    if metadata.get("networkx_version") != expected_nx:
        return None, f"networkx_version_mismatch: got {metadata.get('networkx_version')}, expected {expected_nx}"

    # 3. Region metadata matching
    if metadata.get("region_id") != region_id:
        return None, f"region_id_mismatch: got {metadata.get('region_id')}, expected {region_id}"

    # 4. Configuration Fingerprint validation
    current_fingerprint = make_config_fingerprint(region_id, region_config, weights)
    if metadata.get("config_fingerprint") != current_fingerprint:
        return None, "config_fingerprint_mismatch"

    # 5. Content hash validation of every configured source file
    source_hashes = metadata.get("source_file_hashes", {})
    for single_key, list_key in SOURCE_FILE_GROUPS:
        if region_config.get(list_key) is not None:
            paths = iter_configured_source_files(region_config, single_key, list_key)
            expected_entries = source_hashes.get(list_key)
            if not isinstance(expected_entries, list) or len(expected_entries) != len(paths):
                return None, f"source_file_config_mismatch for {list_key}"
            for path, expected_entry in zip(paths, expected_entries):
                basename = os.path.basename(path)
                expected_sha = expected_entry.get("sha256") if isinstance(expected_entry, dict) else None
                if not os.path.exists(path):
                    if basename in OPTIONAL_SOURCE_BASENAMES and expected_sha is None:
                        continue
                    return None, f"source_file_missing: {basename}"
                current_hash = hash_file(path)
                if (
                    not isinstance(expected_entry, dict)
                    or expected_entry.get("file") != basename
                    or not expected_sha
                    or not current_hash
                    or current_hash != expected_sha
                ):
                    return None, f"hash_mismatch for {basename}"
        else:
            filepath = region_config.get(single_key)
            expected_hash = source_hashes.get(single_key)
            if filepath:
                basename = os.path.basename(filepath)
                if not os.path.exists(filepath):
                    if basename in OPTIONAL_SOURCE_BASENAMES and expected_hash is None:
                        continue
                    return None, f"source_file_missing: {basename}"
                current_hash = hash_file(filepath)
                if not expected_hash or not current_hash or current_hash != expected_hash:
                    return None, f"hash_mismatch for {basename}"
            else:
                if expected_hash is not None:
                    return None, f"source_file_config_mismatch for {single_key}"

    return bundle, "hit"

def invalidate_graph_cache(region_id):
    """Proactively remove cached bundle files (.pkl and .bin) for a region."""
    removed_any = False
    errors = []
    for cache_path in (get_cache_path(region_id), get_rust_cache_path(region_id)):
        if os.path.exists(cache_path):
            try:
                os.remove(cache_path)
                print(f"[Cache] Proactively invalidated cache file: {cache_path}")
                removed_any = True
            except Exception as e:
                print(f"[Cache] Failed to delete cache file {cache_path}: {e}")
                errors.append(str(e))
    if errors:
        return False, "; ".join(errors)
    if removed_any:
        return True, "invalidated"
    return False, "no_cache_to_invalidate"
