import os
import json
import math
import sys
import datetime
import re
import difflib
import threading
import hashlib
import hmac
import secrets
import time
from collections import OrderedDict

try:
    import requests
    import networkx as nx
    from flask import Flask, request, jsonify, g, Response
    from prometheus_client import Counter, Gauge, Histogram, CollectorRegistry, generate_latest, CONTENT_TYPE_LATEST
except ImportError as e:
    missing_module = getattr(e, "name", "dependencies")
    print(f"\n[ERROR] Missing required library: '{missing_module}'")
    print("It looks like you are running the app with the system Python instead of the virtual environment.")
    print("Please run the app using the virtual environment:")
    print("  source venv/bin/activate")
    print("  python backend/app.py")
    print("Or run it directly using the venv executable:")
    print("  ./venv/bin/python3 backend/app.py\n")
    sys.exit(1)

app = Flask(__name__)

from route_preview import render_route_preview_png
from graph_cache import (
    GRAPH_BUILD_VERSION,
    OPTIONAL_SOURCE_BASENAMES,
    REGIONS,
    UNIFIED_GRAPH_ID,
    UNIFIED_GRAPH_CONFIG,
    UNIFIED_SERVICE_BBOX,
    DEFAULT_WEIGHTS,
    DEFAULT_BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS,
    get_rust_cache_path,
    get_source_hashes,
    iter_configured_source_files,
    load_graph_bundle,
    make_config_fingerprint,
    save_graph_bundle,
    _find_unhashed_configured_source,
)
from golden_routes import (
    GOLDEN_LAYER_INSPECTIONS,
    GOLDEN_ROUTE_SCENARIOS,
    INFRA_COLORS as GOLDEN_INFRA_COLORS,
    OFFICIAL_LAYER_COLORS as GOLDEN_OFFICIAL_LAYER_COLORS,
    OFFICIAL_LAYER_COLORS_DAYLIGHT as GOLDEN_OFFICIAL_LAYER_COLORS_DAYLIGHT,
    compress_segments_for_map,
    evaluate_layer_inspection as evaluate_golden_layer_inspection,
    evaluate_scenario as evaluate_golden_scenario,
    scenario_group as golden_scenario_group,
)
from analytics_summary import (
    ALLOWED_SECTIONS,
    DEFAULT_LIMIT,
    DEFAULT_TOP,
    MAX_LIMIT,
    MAX_TOP,
    build_analytics_summary,
    fetch_pocketbase_window_records,
    parse_bounded_int,
    resolve_time_window,
    verify_analytics_summary_auth,
)
from map_tiles import create_map_tiles_blueprint, get_map_config_metadata
from elevation_grid import (
    ElevationGrid,
    build_route_elevation_data,
    compute_grade_modifier,
    compute_smoothed_edge_grade,
)
from calibration_index import get_calibration_index
from navigation_import import (
    DEFAULT_API_TOKEN_SCOPE,
    DEFAULT_MAX_TICKS_PER_ROUTE,
    MAX_IMPORT_BATCH_SIZE,
    MAX_TICKS_PER_ROUTE_LIMIT,
    authenticate_scoped_api_token,
    build_imported_route_payload,
    create_user_api_token,
    fetch_existing_external_routes,
    is_scoped_api_token,
    list_user_api_tokens,
    normalize_external_source,
    normalize_transport_mode,
    revoke_user_api_token,
)

app.register_blueprint(create_map_tiles_blueprint())


def _extract_way_bike_route(tags):
    """Extract (bike_route_network, bike_route_name) matching Rust builder.rs."""
    if not tags:
        return "", ""
    raw_net = str(tags.get("bike_route_network") or "").strip().lower()
    if raw_net not in {"lcn", "rcn", "ncn"}:
        if str(tags.get("ncn") or "").strip().lower() == "yes" or tags.get("ncn_ref"):
            raw_net = "ncn"
        elif str(tags.get("rcn") or "").strip().lower() == "yes" or tags.get("rcn_ref"):
            raw_net = "rcn"
        elif str(tags.get("lcn") or "").strip().lower() == "yes" or tags.get("lcn_ref"):
            raw_net = "lcn"
        else:
            raw_net = ""
    route_name = ""
    for k in ("bike_route_name", "bike_route_ref", "ncn_ref", "rcn_ref", "lcn_ref"):
        val = str(tags.get(k) or "").strip()
        if val:
            route_name = val
            break
    return raw_net, route_name

try:
    import bike_routing_core as _rust_routing
except ImportError:
    _rust_routing = None


def use_rust_routing():
    """Return True when the compiled Rust PyO3 routing engine is available and not disabled."""
    if _rust_routing is None:
        return False
    raw = os.environ.get("USE_RUST_ROUTING", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _is_rust_graph(graph):
    return _rust_routing is not None and isinstance(graph, _rust_routing.RustRoutingGraph)

DEFAULT_REGION_ID = "boulder"
VALID_REGION_IDS = set(REGIONS.keys()) | {UNIFIED_GRAPH_ID}
PERSISTED_NAVIGATION_REGIONS = {"boulder", "broomfield", UNIFIED_GRAPH_ID}


def normalize_persisted_region(region_id):
    """Map named Front Range map bookmarks to PocketBase-allowed navigation_routes.region values."""
    if region_id in PERSISTED_NAVIGATION_REGIONS:
        return region_id
    return UNIFIED_GRAPH_ID


def get_region_config(region_id):
    if region_id == UNIFIED_GRAPH_ID:
        return UNIFIED_GRAPH_CONFIG
    return REGIONS[region_id]

# No user IDs, coordinates, request URLs or tokens in metrics labels.
app_metrics_registry = CollectorRegistry()
route_requests = Counter("colorado_bike_map_route_requests_total", "Route calculation responses", ["region", "status_class"], registry=app_metrics_registry)
route_duration = Histogram("colorado_bike_map_route_duration_seconds", "Route calculation duration", ["region"],
                          buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60), registry=app_metrics_registry)
http_requests_total = Counter(
    "colorado_bike_map_http_requests_total",
    "API HTTP responses by bounded endpoint and status class",
    ["endpoint", "method", "status_class"],
    registry=app_metrics_registry,
)
http_request_duration = Histogram(
    "colorado_bike_map_http_request_duration_seconds",
    "API HTTP request duration by bounded endpoint",
    ["endpoint"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
    registry=app_metrics_registry,
)
analytics_events_total = Counter(
    "colorado_bike_map_analytics_events_total",
    "First-party route and navigation analytics events",
    ["event_type", "source", "route_type", "auth_mode"],
    registry=app_metrics_registry,
)
place_searches_total = Counter(
    "colorado_bike_map_place_searches_total",
    "Place autocomplete and selection analytics events",
    ["source", "outcome", "target", "auth_mode"],
    registry=app_metrics_registry,
)
navigation_sessions_total = Counter(
    "colorado_bike_map_navigation_sessions_total",
    "Navigation session lifecycle events",
    ["event", "source", "auth_mode"],
    registry=app_metrics_registry,
)
navigation_ticks_total = Counter(
    "colorado_bike_map_navigation_ticks_total",
    "Navigation GPS telemetry ticks received",
    ["source", "status"],
    registry=app_metrics_registry,
)
analytics_writes_total = Counter(
    "colorado_bike_map_analytics_writes_total",
    "PocketBase analytics persistence attempts",
    ["collection", "status"],
    registry=app_metrics_registry,
)
graph_ready_gauge = Gauge(
    "colorado_bike_map_graph_ready",
    "Whether a routing region graph is ready to serve requests (1=ready, 0=not ready)",
    ["region"],
    registry=app_metrics_registry,
)
graph_builds_total = Counter(
    "colorado_bike_map_graph_builds_total",
    "Routing graph build and cache-load executions",
    ["region", "engine", "source", "outcome"],
    registry=app_metrics_registry,
)
graph_build_duration_seconds = Histogram(
    "colorado_bike_map_graph_build_duration_seconds",
    "Routing graph build and cache-load duration in seconds",
    ["region", "engine", "source", "outcome"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300),
    registry=app_metrics_registry,
)
graph_building_gauge = Gauge(
    "colorado_bike_map_graph_building",
    "Whether a routing graph build is currently in progress (1=building, 0=idle)",
    ["region"],
    registry=app_metrics_registry,
)
graph_last_build_duration_seconds = Gauge(
    "colorado_bike_map_graph_last_build_duration_seconds",
    "Duration in seconds of the most recent graph build or cache load",
    ["region"],
    registry=app_metrics_registry,
)
graph_last_build_timestamp_seconds = Gauge(
    "colorado_bike_map_graph_last_build_timestamp_seconds",
    "Unix timestamp of the most recent completed graph build or cache load",
    ["region"],
    registry=app_metrics_registry,
)
graph_build_cache_hit_gauge = Gauge(
    "colorado_bike_map_graph_build_cache_hit",
    "Whether the active routing graph was loaded from cache (1=cache hit, 0=full build)",
    ["region"],
    registry=app_metrics_registry,
)
graph_nodes_gauge = Gauge(
    "colorado_bike_map_graph_nodes",
    "Node count of the active routing graph",
    ["region"],
    registry=app_metrics_registry,
)
graph_edges_gauge = Gauge(
    "colorado_bike_map_graph_edges",
    "Edge count of the active routing graph",
    ["region"],
    registry=app_metrics_registry,
)
route_distance_meters = Histogram(
    "colorado_bike_map_route_distance_meters",
    "Calculated route distance in meters",
    ["region", "route_type"],
    buckets=(500, 1000, 2000, 3000, 5000, 8000, 12000, 16000, 25000, 40000, 65000, 100000),
    registry=app_metrics_registry,
)
route_waypoints_histogram = Histogram(
    "colorado_bike_map_route_waypoints",
    "Waypoints per calculated route",
    ["region"],
    buckets=(0, 1, 2, 3, 5, 10),
    registry=app_metrics_registry,
)
internal_analytics_requests_total = Counter(
    "colorado_bike_map_internal_analytics_requests_total",
    "Internal analytics summary endpoint responses",
    ["status_class"],
    registry=app_metrics_registry,
)

METRIC_ENDPOINT_MAP = {
    "get_route": "route",
    "autocomplete_places": "autocomplete",
    "get_nearest_place": "nearest_place",
    "get_config": "config",
    "get_current_weights": "weights",
    "get_crossings": "crossings",
    "get_playgrounds": "playgrounds",
    "get_bike_routes": "bike_routes",
    "analytics_place_search": "analytics_place_search",
    "analytics_route_event": "analytics_route_event",
    "nav_start": "navigation_start",
    "nav_tick": "navigation_tick",
    "nav_end": "navigation_end",
    "nav_history": "navigation_history",
    "nav_detail": "navigation_detail",
    "nav_sync": "navigation_sync",
    "home_location_settings": "settings_home",
    "map_layer_settings": "settings_map_layers",
    "user_api_tokens": "settings_api_tokens",
    "user_api_token_detail": "settings_api_tokens",
    "nav_import_status": "navigation_import_status",
    "nav_import": "navigation_import",
    "route_tuning_profiles": "tuning_profiles",
    "route_tuning_profile_detail": "tuning_profiles",
    "route_tuning_profiles_sync": "tuning_profiles",
    "saved_routes": "saved_routes",
    "saved_route_detail": "saved_routes",
    "saved_routes_sync": "saved_routes",
    "shared_routes": "shared_routes",
    "shared_route_detail": "shared_routes",
    "shared_route_preview": "shared_routes",
    "stateless_route_preview": "shared_routes",
    "api_health": "health",
    "graph_status": "graph_status",
    "pocketbase_status": "pocketbase_status",
    "inspect_edge": "inspect_edge",
    "get_golden_routes": "golden_routes",
}
METRIC_METHODS = {"GET", "POST", "PATCH", "PUT", "DELETE"}
METRIC_SOURCES = {"web", "ios", "backend"}
METRIC_ROUTE_EVENTS = {
    "route_created",
    "route_rendered",
    "official_route_selected",
    "route_previewed",
    "navigation_started",
    "navigation_ended",
}
METRIC_ROUTE_TYPES = {"dynamic", "b180", "b360", "broomfield_loop", "us36_corridor", "corridor_loop", "playgrounds", "custom"}
METRIC_SEARCH_TARGETS = {"start", "end", "waypoint"}
METRIC_ANALYTICS_COLLECTIONS = {"place_search_events", "route_analytics_events"}


def normalize_metric_source(source):
    raw = str(source or "").strip().lower()
    if raw in METRIC_SOURCES:
        return raw
    if raw in {"iphone", "ipad", "apple", "watch", "watchos"} or raw.startswith("ios"):
        return "ios"
    if raw in {"browser", "safari", "chrome", "firefox"} or raw.startswith("web"):
        return "web"
    return "other"


def normalize_metric_route_type(route_type):
    raw = str(route_type or "").strip().lower()
    if not raw:
        return "unknown"
    return raw if raw in METRIC_ROUTE_TYPES else "other"


def normalize_metric_route_event(event_type):
    raw = str(event_type or "").strip().lower()
    return raw if raw in METRIC_ROUTE_EVENTS else "other"


def normalize_metric_search_target(target):
    raw = str(target or "").strip().lower()
    return raw if raw in METRIC_SEARCH_TARGETS else "other"


@app.before_request
def begin_route_metrics():
    if request.path.startswith("/api/") and request.method != "OPTIONS":
        g.api_request_started = time.monotonic()
    if request.path == "/api/route" and request.method == "POST":
        g.route_started = time.monotonic()


@app.after_request
def finish_route_metrics(response):
    api_started = getattr(g, "api_request_started", None)
    if api_started is not None:
        endpoint = METRIC_ENDPOINT_MAP.get(request.endpoint or "", "other")
        method = request.method if request.method in METRIC_METHODS else "OTHER"
        status_class = f"{response.status_code // 100}xx"
        http_requests_total.labels(endpoint, method, status_class).inc()
        http_request_duration.labels(endpoint).observe(time.monotonic() - api_started)

    started = getattr(g, "route_started", None)
    if started is not None:
        body = request.get_json(silent=True)
        region = body.get("region", DEFAULT_REGION_ID) if isinstance(body, dict) else "invalid"
        region = region if isinstance(region, str) and region in VALID_REGION_IDS else "invalid"
        route_requests.labels(region, f"{response.status_code // 100}xx").inc()
        route_duration.labels(region).observe(time.monotonic() - started)
    return response


@app.route("/internal/metrics", methods=["GET"])
def internal_metrics():
    # Production Compose publishes no backend port; frontend explicitly denies
    # /internal/. Only the separate internal collector network reaches this.
    for r_id in list(REGIONS.keys()) + [UNIFIED_GRAPH_ID]:
        try:
            graph_ready_gauge.labels(r_id).set(1.0 if get_graph_build_status(r_id).get("ready") else 0.0)
        except Exception:
            graph_ready_gauge.labels(r_id).set(0.0)
    return Response(generate_latest(app_metrics_registry), content_type=CONTENT_TYPE_LATEST)


def _internal_analytics_response(payload, status_code, extra_headers=None):
    internal_analytics_requests_total.labels(f"{status_code // 100}xx").inc()
    resp = jsonify(payload)
    resp.status_code = status_code
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["X-Robots-Tag"] = "noindex"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if extra_headers:
        for key, value in extra_headers.items():
            resp.headers[key] = value
    return resp


@app.route("/internal/analytics-summary", methods=["GET"])
def internal_analytics_summary():
    # Defense-in-depth: frontend nginx denies /internal/, production Traefik restricts
    # source IPs strictly to Grafana, and Flask enforces fail-closed Bearer token auth.
    ok, auth_status, auth_error = verify_analytics_summary_auth(request.headers.get("Authorization"))
    if not ok:
        headers = {"WWW-Authenticate": "Bearer"} if auth_status == 401 else None
        return _internal_analytics_response({"error": auth_error}, auth_status, extra_headers=headers)

    region_param = (request.args.get("region") or "all").strip().lower()
    if region_param != "all" and region_param not in VALID_REGION_IDS:
        return _internal_analytics_response({"error": "invalid_region"}, 400)

    source_param = (request.args.get("source") or "all").strip().lower()
    if source_param != "all" and source_param not in METRIC_SOURCES:
        return _internal_analytics_response({"error": "invalid_source"}, 400)

    section_param = (request.args.get("section") or "").strip().lower()
    if section_param and section_param not in ALLOWED_SECTIONS:
        return _internal_analytics_response({"error": "invalid_section"}, 400)

    start_dt, end_dt = resolve_time_window(request.args)
    limit = parse_bounded_int(request.args.get("limit"), DEFAULT_LIMIT, 1, MAX_LIMIT)
    top_n = parse_bounded_int(request.args.get("top"), DEFAULT_TOP, 1, MAX_TOP)

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    try:
        route_events = fetch_pocketbase_window_records(
            pb_url, "route_analytics_events", "occurred_at", start_dt, end_dt
        )
        search_events = fetch_pocketbase_window_records(
            pb_url, "place_search_events", "occurred_at", start_dt, end_dt
        )
        navigation_routes = fetch_pocketbase_window_records(
            pb_url, "navigation_routes", "started_at", start_dt, end_dt
        )
    except Exception as exc:
        print(f"[-] Internal analytics summary query failed: {exc}")
        return _internal_analytics_response({"error": "analytics_store_unavailable"}, 502)

    summary = build_analytics_summary(
        route_events=route_events,
        search_events=search_events,
        navigation_routes=navigation_routes,
        start_dt=start_dt,
        end_dt=end_dt,
        limit=limit,
        top_n=top_n,
        region_filter=region_param,
        source_filter=source_param,
    )
    payload = summary[section_param] if section_param else summary
    return _internal_analytics_response(payload, 200)

NAV_METRIC_FILTER = {
    "max_accuracy_meters": 75.0,
    "stationary_radius_meters": 65.0,
    "idle_auto_end_seconds": 2700.0,
    "max_step_speed_mps": 15.0,
}

class NodeGridIndex:
    """Pure-Python spatial grid index for sub-millisecond nearest graph node lookup."""

    def __init__(self, graph, cell_size=0.002):
        self.graph = graph
        self.cell_size = cell_size
        self.grid = {}
        for node_id, data in graph.nodes(data=True):
            lat = data.get("lat")
            lon = data.get("lon")
            if lat is None or lon is None:
                continue
            key = (int(math.floor(lat / cell_size)), int(math.floor(lon / cell_size)))
            self.grid.setdefault(key, []).append((node_id, lat, lon))

    def find_nearest(self, lat, lon, max_rings=25):
        if not self.grid:
            return None, float("inf")
        cx = int(math.floor(lat / self.cell_size))
        cy = int(math.floor(lon / self.cell_size))
        # Lower-bound distance (meters) per grid ring at this latitude.
        lat_step_m = self.cell_size * 111000.0
        lon_step_m = self.cell_size * 111000.0 * max(0.1, math.cos(math.radians(lat)))
        min_cell_m = min(lat_step_m, lon_step_m) * 0.99

        best_node = None
        best_dist = float("inf")

        for ring in range(max_rings + 1):
            if best_node is not None and ring >= 1 and ((ring - 1) * min_cell_m) > best_dist:
                return best_node, best_dist
            if ring == 0:
                cells = [(cx, cy)]
            else:
                cells = []
                for dx in range(-ring, ring + 1):
                    cells.append((cx + dx, cy - ring))
                    cells.append((cx + dx, cy + ring))
                for dy in range(-ring + 1, ring):
                    cells.append((cx - ring, cy + dy))
                    cells.append((cx + ring, cy + dy))
            for cell in cells:
                bucket = self.grid.get(cell)
                if not bucket:
                    continue
                for node_id, nlat, nlon in bucket:
                    dist = haversine_distance((lat, lon), (nlat, nlon))
                    if dist < best_dist:
                        best_dist = dist
                        best_node = node_id

        # If max_rings was reached without proving no closer node exists outside the search box,
        # signal caller to fall back to an exact full scan.
        if best_node is not None and (max_rings * min_cell_m) > best_dist:
            return best_node, best_dist
        return None, float("inf")


class RegionGraphManager:
    """Owns built graph data and exposes validated region/unified lookups."""

    def __init__(self, regions):
        self.regions = regions
        self.graphs = {}
        self.nodes = {}
        self.safe_crossings = {}
        self.four_lane_nodes = {}
        self.bike_routes_geojson = {}
        self.node_indexes = {}

    def is_valid_region(self, region_id):
        return region_id in self.regions or region_id == UNIFIED_GRAPH_ID

    def graph_for(self, region_id):
        graph = self.graphs.get(region_id)
        if graph is None and region_id in self.regions:
            graph = self.graphs.get(UNIFIED_GRAPH_ID)
        return graph

    def node_index_for(self, graph):
        if graph is None:
            return None
        graph_key = id(graph)
        idx = self.node_indexes.get(graph_key)
        if idx is not None and idx.graph is graph:
            return idx
        return None

    def register_node_index(self, graph):
        if graph is None or _is_rust_graph(graph):
            return None
        idx = NodeGridIndex(graph)
        self.node_indexes[id(graph)] = idx
        return idx


region_graphs = RegionGraphManager(REGIONS)

# Compatibility aliases keep graph construction code localized while all endpoint
# access goes through the manager.
graphs_by_region = region_graphs.graphs
nodes_by_region = region_graphs.nodes
safe_crossings_by_region = region_graphs.safe_crossings
four_lane_nodes_by_region = region_graphs.four_lane_nodes
bike_routes_geojson_by_region = region_graphs.bike_routes_geojson

# Build statuses per region
graph_build_statuses = {}
_graph_build_started_monotonic = {}
graph_build_lock = threading.Lock()

METRIC_GRAPH_ENGINES = {"rust", "python"}
METRIC_GRAPH_SOURCES = {"cache", "build"}


def _metric_graph_region(region_id):
    if isinstance(region_id, str) and (region_id == UNIFIED_GRAPH_ID or region_id in REGIONS):
        return region_id
    return "other"


def _metric_graph_engine(engine):
    raw = str(engine or "").strip().lower()
    return raw if raw in METRIC_GRAPH_ENGINES else "unknown"


def _metric_graph_source(source):
    raw = str(source or "").strip().lower()
    return raw if raw in METRIC_GRAPH_SOURCES else "unknown"

def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")

def get_default_build_status():
    return {
        "state": "not_started",
        "started_at": None,
        "finished_at": None,
        "last_success_at": None,
        "duration_seconds": None,
        "error": None,
        "nodes": 0,
        "edges": 0,
        "build_id": 0,
        "source": None,
        "cache_hit": None,
        "cache_miss_reason": None,
        "cache_creation_time": None,
        "engine": None,
    }

def _status_targets(region_id):
    if region_id == UNIFIED_GRAPH_ID:
        return [UNIFIED_GRAPH_ID, *REGIONS.keys()]
    return [region_id]


def mark_graph_build_started(region_id):
    now_iso = utc_now_iso()
    now_mono = time.monotonic()
    metric_region = _metric_graph_region(region_id)
    with graph_build_lock:
        _graph_build_started_monotonic[region_id] = now_mono
        for target in _status_targets(region_id):
            if target not in graph_build_statuses:
                graph_build_statuses[target] = get_default_build_status()
            graph_build_statuses[target].update({
                "state": "building",
                "started_at": now_iso,
                "finished_at": None,
                "duration_seconds": None,
                "error": None,
                "nodes": 0,
                "edges": 0,
                "build_id": graph_build_statuses[target]["build_id"] + 1,
            })
    graph_building_gauge.labels(metric_region).set(1.0)

def mark_graph_build_ready(region_id, graph):
    finished_at = datetime.datetime.now(datetime.timezone.utc)
    finished_iso = finished_at.isoformat().replace("+00:00", "Z")
    node_count = graph.number_of_nodes() if graph is not None else 0
    edge_count = graph.number_of_edges() if graph is not None else 0
    engine_name = "rust" if _is_rust_graph(graph) else "python"
    with graph_build_lock:
        existing_status = graph_build_statuses.get(region_id, {})
        started_mono = _graph_build_started_monotonic.pop(region_id, None)
        started_at = parse_navigation_date(existing_status.get("started_at"))
        duration_seconds = None
        if started_mono is not None:
            duration_seconds = round(max(0.0, time.monotonic() - started_mono), 3)
        elif started_at:
            duration_seconds = round(max(0.0, (finished_at - started_at).total_seconds()), 3)
        source_name = existing_status.get("source")
        cache_hit = existing_status.get("cache_hit")
        for target in _status_targets(region_id):
            if target not in graph_build_statuses:
                graph_build_statuses[target] = get_default_build_status()
            graph_build_statuses[target].update({
                "state": "ready",
                "finished_at": finished_iso,
                "last_success_at": finished_iso,
                "duration_seconds": duration_seconds,
                "error": None,
                "nodes": node_count,
                "edges": edge_count,
                "engine": engine_name,
            })

    metric_region = _metric_graph_region(region_id)
    metric_engine = _metric_graph_engine(engine_name)
    metric_source = _metric_graph_source(source_name)
    graph_builds_total.labels(metric_region, metric_engine, metric_source, "success").inc()
    if duration_seconds is not None:
        graph_build_duration_seconds.labels(metric_region, metric_engine, metric_source, "success").observe(duration_seconds)
        graph_last_build_duration_seconds.labels(metric_region).set(duration_seconds)
    graph_last_build_timestamp_seconds.labels(metric_region).set(finished_at.timestamp())
    graph_build_cache_hit_gauge.labels(metric_region).set(1.0 if (cache_hit is True or metric_source == "cache") else 0.0)
    graph_nodes_gauge.labels(metric_region).set(float(node_count))
    graph_edges_gauge.labels(metric_region).set(float(edge_count))
    graph_building_gauge.labels(metric_region).set(0.0)

def mark_graph_build_error(region_id, error, engine=None, source=None):
    finished_at = datetime.datetime.now(datetime.timezone.utc)
    finished_iso = finished_at.isoformat().replace("+00:00", "Z")
    with graph_build_lock:
        existing_status = graph_build_statuses.get(region_id, {})
        started_mono = _graph_build_started_monotonic.pop(region_id, None)
        started_at = parse_navigation_date(existing_status.get("started_at"))
        duration_seconds = None
        if started_mono is not None:
            duration_seconds = round(max(0.0, time.monotonic() - started_mono), 3)
        elif started_at:
            duration_seconds = round(max(0.0, (finished_at - started_at).total_seconds()), 3)
        resolved_engine = engine or existing_status.get("engine")
        resolved_source = source or existing_status.get("source")
        for target in _status_targets(region_id):
            if target not in graph_build_statuses:
                graph_build_statuses[target] = get_default_build_status()
            graph_build_statuses[target].update({
                "state": "error",
                "finished_at": finished_iso,
                "duration_seconds": duration_seconds,
                "error": str(error),
                "nodes": 0,
                "edges": 0,
            })

    metric_region = _metric_graph_region(region_id)
    metric_engine = _metric_graph_engine(resolved_engine)
    metric_source = _metric_graph_source(resolved_source)
    graph_builds_total.labels(metric_region, metric_engine, metric_source, "error").inc()
    if duration_seconds is not None:
        graph_build_duration_seconds.labels(metric_region, metric_engine, metric_source, "error").observe(duration_seconds)
        graph_last_build_duration_seconds.labels(metric_region).set(duration_seconds)
    graph_last_build_timestamp_seconds.labels(metric_region).set(finished_at.timestamp())
    graph_building_gauge.labels(metric_region).set(0.0)

def get_graph_build_status(region_id):
    with graph_build_lock:
        if region_id in graph_build_statuses:
            status = dict(graph_build_statuses[region_id])
        elif region_id in REGIONS and UNIFIED_GRAPH_ID in graph_build_statuses:
            status = dict(graph_build_statuses[UNIFIED_GRAPH_ID])
        else:
            status = get_default_build_status()
    status["ready"] = region_graphs.graph_for(region_id) is not None and status.get("state") == "ready"
    return status

def haversine_distance(coord1, coord2):
    """Calculate the great-circle distance between two points in meters."""
    lat1, lon1 = coord1
    lat2, lon2 = coord2
    R = 6371000  # Earth's radius in meters
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = math.sin(delta_phi/2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    return R * c

def parse_navigation_date(value):
    """Parse PocketBase/client ISO timestamps as UTC datetimes."""
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        date_value = value
    else:
        date_str = str(value).strip()
        if not date_str:
            return None
        date_str = date_str.replace("Z", "+00:00")
        if " " in date_str and "T" not in date_str:
            date_str = date_str.replace(" ", "T", 1)
        try:
            date_value = datetime.datetime.fromisoformat(date_str)
        except ValueError:
            if "." in date_str:
                try:
                    date_value = datetime.datetime.fromisoformat(date_str.split(".")[0] + "+00:00")
                except ValueError:
                    return None
            else:
                return None
    if date_value.tzinfo is None:
        date_value = date_value.replace(tzinfo=datetime.timezone.utc)
    return date_value.astimezone(datetime.timezone.utc)

def route_date_sort_key(item):
    parsed = parse_navigation_date(item.get("started_at"))
    return parsed or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)

def sorted_navigation_ticks(ticks):
    return sorted(
        [tick for tick in ticks if isinstance(tick, dict)],
        key=lambda tick: parse_navigation_date(tick.get("timestamp")) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    )

def usable_navigation_tick(tick):
    lat = tick.get("lat")
    lon = tick.get("lon")
    timestamp = parse_navigation_date(tick.get("timestamp"))
    if lat is None or lon is None or not timestamp:
        return None
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    accuracy = tick.get("accuracy")
    if accuracy is not None:
        try:
            if float(accuracy) > NAV_METRIC_FILTER["max_accuracy_meters"]:
                return None
        except (TypeError, ValueError):
            pass
    return {**tick, "lat": lat, "lon": lon, "_parsed_timestamp": timestamp}

def filtered_navigation_tick_summary(ticks):
    """Apply the shared navigation metric filter to remove stale idle jitter."""
    usable_ticks = [tick for tick in (usable_navigation_tick(t) for t in sorted_navigation_ticks(ticks)) if tick]
    if not usable_ticks:
        return {"ticks": [], "distance_meters": 0.0, "started_at": None, "ended_at": None, "idle_cutoff_at": None}

    kept_ticks = [usable_ticks[0]]
    anchor_tick = usable_ticks[0]
    distance_meters = 0.0
    idle_cutoff_at = None

    for tick in usable_ticks[1:]:
        anchor_time = anchor_tick["_parsed_timestamp"]
        tick_time = tick["_parsed_timestamp"]
        elapsed = max(0.0, (tick_time - anchor_time).total_seconds())
        step_distance = haversine_distance((anchor_tick["lat"], anchor_tick["lon"]), (tick["lat"], tick["lon"]))

        if elapsed > 0 and (step_distance / elapsed) > NAV_METRIC_FILTER["max_step_speed_mps"]:
            continue

        if step_distance <= NAV_METRIC_FILTER["stationary_radius_meters"]:
            if elapsed >= NAV_METRIC_FILTER["idle_auto_end_seconds"]:
                idle_cutoff_at = anchor_time + datetime.timedelta(seconds=NAV_METRIC_FILTER["idle_auto_end_seconds"])
                break
            kept_ticks.append(tick)
            continue

        distance_meters += step_distance
        anchor_tick = tick
        kept_ticks.append(tick)

    return {
        "ticks": kept_ticks,
        "distance_meters": distance_meters,
        "started_at": kept_ticks[0]["_parsed_timestamp"] if kept_ticks else None,
        "ended_at": kept_ticks[-1]["_parsed_timestamp"] if kept_ticks else None,
        "idle_cutoff_at": idle_cutoff_at
    }

def calculate_tick_distance_meters(ticks):
    return filtered_navigation_tick_summary(ticks).get("distance_meters", 0.0)

def calculate_route_duration_seconds(route, ended_at=None, ticks=None):
    sorted_ticks = sorted_navigation_ticks(ticks or [])
    if len(sorted_ticks) >= 2:
        first_tick = parse_navigation_date(sorted_ticks[0].get("timestamp"))
        last_tick = parse_navigation_date(sorted_ticks[-1].get("timestamp"))
        if first_tick and last_tick:
            duration = (last_tick - first_tick).total_seconds()
            if duration > 0:
                return duration
    return 0.0

def calculate_navigation_metrics(route, ticks=None, ended_at=None, status=None):
    """Return canonical actual and presentation metrics for a navigation route."""
    ticks = ticks or []
    tick_summary = filtered_navigation_tick_summary(ticks)
    actual_distance = tick_summary["distance_meters"]
    effective_ended_at = ended_at
    if tick_summary.get("idle_cutoff_at"):
        parsed_ended_at = parse_navigation_date(ended_at)
        if not parsed_ended_at or parsed_ended_at > tick_summary["idle_cutoff_at"]:
            effective_ended_at = tick_summary["idle_cutoff_at"].isoformat().replace("+00:00", "Z")
    actual_duration = calculate_route_duration_seconds(route, ended_at=effective_ended_at or ended_at, ticks=tick_summary["ticks"])

    average_speed = actual_distance / actual_duration if actual_duration > 0 else 0.0

    stored_actual_distance = float(route.get("actual_distance_meters") or 0.0)
    stored_actual_duration = float(route.get("actual_duration_seconds") or 0.0)
    display_distance = actual_distance if actual_distance > 0 else stored_actual_distance
    display_duration = actual_duration if actual_duration > 0 else stored_actual_duration
    display_average_speed = display_distance / display_duration if display_duration > 0 else 0.0

    return {
        "actual_distance_meters": actual_distance,
        "actual_duration_seconds": actual_duration,
        "average_speed": average_speed,
        "display_distance_meters": display_distance,
        "display_duration_seconds": display_duration,
        "display_average_speed": display_average_speed,
        "_idle_cutoff_at": tick_summary["idle_cutoff_at"].isoformat().replace("+00:00", "Z") if tick_summary.get("idle_cutoff_at") else None
    }

def navigation_metrics_payload(metrics):
    return {key: value for key, value in metrics.items() if not key.startswith("_")}

def route_with_display_metrics(route):
    route_copy = dict(route)
    route_copy.pop("guest_owner_hash", None)

    if isinstance(route_copy.get("ticks"), list) and not route_copy.get("external_source"):
        metrics = navigation_metrics_payload(
            calculate_navigation_metrics(
                route_copy,
                ticks=route_copy.get("ticks") or [],
                ended_at=route_copy.get("ended_at"),
                status=route_copy.get("status")
            )
        )
        route_copy.update(metrics)

    display_distance = float(route_copy.get("actual_distance_meters") or 0.0)
    display_duration = float(route_copy.get("actual_duration_seconds") or 0.0)
    display_average_speed = float(route_copy.get("average_speed") or 0.0)
    if display_average_speed <= 0 and display_duration > 0:
        display_average_speed = display_distance / display_duration

    route_copy["display_distance_meters"] = display_distance
    route_copy["display_duration_seconds"] = display_duration
    route_copy["display_average_speed"] = display_average_speed
    return route_copy

def _load_merged_osm_files(cache_files):
    """Merge multiple OSM caches (.osm.pbf via Rust or Overpass JSON), deduplicating by OSM id."""
    existing = [p for p in cache_files if p and os.path.exists(p)]
    if existing and any(p.lower().endswith(".pbf") for p in existing):
        if _rust_routing is not None and hasattr(_rust_routing, "rust_load_filtered_osm_files"):
            nodes_map, node_tags_map, ways_list = _rust_routing.rust_load_filtered_osm_files(existing, True)
            merged_elements = []
            for nid, (lon, lat) in nodes_map.items():
                el = {"type": "node", "id": nid, "lat": lat, "lon": lon}
                tags = node_tags_map.get(nid)
                if tags:
                    el["tags"] = tags
                merged_elements.append(el)
            merged_elements.extend(ways_list)
            return {"elements": merged_elements}
        raise RuntimeError("Native .osm.pbf input requires the compiled bike_routing_core extension")

    seen_elements = set()
    merged_elements = []
    for path in existing:
        with open(path, "r") as f:
            payload = json.load(f)
        for element in payload.get("elements", []):
            el_type = element.get("type")
            el_id = element.get("id")
            if el_type is not None and el_id is not None:
                key = (el_type, el_id)
                if key in seen_elements:
                    continue
                seen_elements.add(key)
            merged_elements.append(element)
    return {"elements": merged_elements}


def fetch_osm_data(region_id):
    """Fetch OpenStreetMap data for specified region or unified graph from cache or Overpass API."""
    config = get_region_config(region_id)
    cache_files = iter_configured_source_files(config, "osm_cache_file", "osm_cache_files")
    if config.get("osm_cache_files") is not None:
        missing = [
            os.path.basename(path)
            for path in cache_files
            if not os.path.exists(path) and os.path.basename(path) not in OPTIONAL_SOURCE_BASENAMES
        ]
        if missing:
            raise FileNotFoundError(
                f"Missing required OSM tile(s) for {region_id}: {', '.join(missing)}"
            )
        present_files = [path for path in cache_files if os.path.exists(path)]
        print(f"Loading and merging {len(present_files)} OSM cache files for {region_id}...")
        return _load_merged_osm_files(present_files)

    existing_files = [path for path in cache_files if os.path.exists(path)]
    if existing_files:
        print(f"Loading {region_id} OSM data from cache...")
        with open(existing_files[0], "r") as f:
            return json.load(f)

    cache_file = cache_files[0] if cache_files else None
    if not cache_file:
        raise ValueError(f"No OSM cache file configured for {region_id}")

    print(f"Fetching {region_id} OSM data from Overpass API (this may take a few seconds)...")
    s, w, n, e = config["bbox"]
    overpass_url = "https://overpass-api.de/api/interpreter"
    overpass_query = f"""
    [out:json][timeout:180];
    (
      way["highway"]({s},{w},{n},{e});
    );
    out body;
    >;
    out body qt;
    """
    
    headers = {
        "User-Agent": "ColoradoBikeMap/1.0 (contact: support@coloradobikemap.local)"
    }
    response = requests.post(overpass_url, data={"data": overpass_query}, headers=headers)
    response.raise_for_status()
    data = response.json()
    
    # Save cache
    with open(cache_file, "w") as f:
        json.dump(data, f)
        
    return data


def _load_merged_geojson_files(cache_files, label):
    """Load and concatenate GeoJSON FeatureCollections from one or more local files."""
    features = []
    for path in cache_files:
        if not path or not os.path.exists(path):
            continue
        try:
            with open(path, "r") as f:
                data = json.load(f)
            features.extend(data.get("features", []))
        except Exception as e:
            print(f"Error reading {label} cache {os.path.basename(path)}: {e}")
    return {"type": "FeatureCollection", "features": features}


def fetch_playground_data(region_id):
    """Fetch playground locations data for specified region or unified area from cache."""
    config = get_region_config(region_id)
    cache_files = iter_configured_source_files(config, "playgrounds_cache_file", "playgrounds_cache_files")
    if config.get("playgrounds_cache_files") is not None:
        return _load_merged_geojson_files(cache_files, f"{region_id} playgrounds")

    cache_file = config.get("playgrounds_cache_file")
    url = config.get("playground_url")
    
    if not cache_file or not url:
        return {"type": "FeatureCollection", "features": []}

    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error reading playgrounds cache for {region_id}: {e}")
            
    print(f"Fetching playground data from Open Data portal for {region_id}...")
    headers = {
        "User-Agent": "ColoradoBikeMap/1.0 (contact: support@coloradobikemap.local)"
    }
    try:
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        data = response.json()
        
        # Save cache
        with open(cache_file, "w") as f:
            json.dump(data, f)
        return data
    except Exception as e:
        print(f"Error fetching playground data for {region_id}: {e}")
        # Return cache if available as a fallback
        if os.path.exists(cache_file):
            with open(cache_file, "r") as f:
                return json.load(f)
        raise e

def fetch_stress_data(region_id):
    """Fetch bike stress data for specified region or unified area from cache."""
    config = get_region_config(region_id)
    cache_files = iter_configured_source_files(config, "stress_cache_file", "stress_cache_files")
    if config.get("stress_cache_files") is not None:
        return _load_merged_geojson_files(cache_files, f"{region_id} stress")

    cache_file = config.get("stress_cache_file")
    url = config.get("stress_url")
    
    if not cache_file or not url:
        return {"type": "FeatureCollection", "features": []}

    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error reading stress cache for {region_id}: {e}")
            
    print(f"Fetching bike stress data from Open Data portal for {region_id}...")
    headers = {
        "User-Agent": "ColoradoBikeMap/1.0 (contact: support@coloradobikemap.local)"
    }
    try:
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        data = response.json()
        with open(cache_file, "w") as f:
            json.dump(data, f)
        return data
    except Exception as e:
        print(f"Error fetching bike stress data for {region_id}: {e}")
        if os.path.exists(cache_file):
            with open(cache_file, "r") as f:
                return json.load(f)
        raise e

def fetch_offstreet_data(region_id):
    """Fetch bike off-street data for specified region or unified area from cache."""
    config = get_region_config(region_id)
    cache_files = iter_configured_source_files(config, "offstreet_cache_file", "offstreet_cache_files")
    if config.get("offstreet_cache_files") is not None:
        return _load_merged_geojson_files(cache_files, f"{region_id} offstreet")

    cache_file = config.get("offstreet_cache_file")
    url = config.get("offstreet_url")
    
    if not cache_file or not url:
        return {"type": "FeatureCollection", "features": []}

    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"Error reading off-street cache for {region_id}: {e}")
            
    print(f"Fetching bike off-street data from Open Data portal for {region_id}...")
    headers = {
        "User-Agent": "ColoradoBikeMap/1.0 (contact: support@coloradobikemap.local)"
    }
    try:
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()
        data = response.json()
        with open(cache_file, "w") as f:
            json.dump(data, f)
        return data
    except Exception as e:
        print(f"Error fetching bike off-street data for {region_id}: {e}")
        if os.path.exists(cache_file):
            with open(cache_file, "r") as f:
                return json.load(f)
        raise e


def point_to_segment_distance(pt, seg_start, seg_end):
    lat, lon = pt
    lat1, lon1 = seg_start
    lat2, lon2 = seg_end
    
    avg_lat = math.radians((lat + lat1 + lat2) / 3.0)
    lat_scale = 111000.0
    lon_scale = 111000.0 * math.cos(avg_lat)
    
    py = (lat - lat1) * lat_scale
    px = (lon - lon1) * lon_scale
    
    sey = (lat2 - lat1) * lat_scale
    sex = (lon2 - lon1) * lon_scale
    
    seg_len_sq = sex*sex + sey*sey
    if seg_len_sq == 0.0:
        return math.sqrt(px*px + py*py)
        
    t = (px * sex + py * sey) / seg_len_sq
    t = max(0.0, min(1.0, t))
    
    cpx = t * sex
    cpy = t * sey
    
    dx = px - cpx
    dy = py - cpy
    return math.sqrt(dx*dx + dy*dy)

def get_segment_bearing(lat1, lon1, lat2, lon2):
    dlon = math.radians(lon2 - lon1)
    lat1_r = math.radians(lat1)
    lat2_r = math.radians(lat2)
    
    y = math.sin(dlon) * math.cos(lat2_r)
    x = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon)
    bearing = math.atan2(y, x)
    return (math.degrees(bearing) + 360) % 360

def bearing_difference_undirected(b1, b2):
    diff = abs(b1 - b2) % 360
    if diff > 180:
        diff = 360 - diff
    if diff > 90:
        diff = 180 - diff
    return diff

class SpatialGridIndex:
    def __init__(self, cell_size=0.001):
        self.cell_size = cell_size
        self.grid = {}

    def _get_cell(self, lat, lon):
        return int(lat / self.cell_size), int(lon / self.cell_size)

    def add_segment(self, lat1, lon1, lat2, lon2, feature_idx, properties):
        # Prevent indexing segments with invalid lat/lon or extreme coordinates
        if not (-90.0 <= lat1 <= 90.0) or not (-180.0 <= lon1 <= 180.0):
            return
        if not (-90.0 <= lat2 <= 90.0) or not (-180.0 <= lon2 <= 180.0):
            return
            
        # Protect against long lines (e.g. diagonal lines spanning the globe)
        if abs(lat1 - lat2) > 0.05 or abs(lon1 - lon2) > 0.05:
            return

        min_lat, max_lat = min(lat1, lat2), max(lat1, lat2)
        min_lon, max_lon = min(lon1, lon2), max(lon1, lon2)
        
        start_cell_x, start_cell_y = self._get_cell(min_lat, min_lon)
        end_cell_x, end_cell_y = self._get_cell(max_lat, max_lon)
        
        # Double check cell span is reasonable
        if (end_cell_x - start_cell_x > 50) or (end_cell_y - start_cell_y > 50):
            return
            
        # Precalculate bearing once
        bearing = get_segment_bearing(lat1, lon1, lat2, lon2)
        segment_data = (lat1, lon1, lat2, lon2, feature_idx, properties, bearing)
        
        for x in range(start_cell_x, end_cell_x + 1):
            for y in range(start_cell_y, end_cell_y + 1):
                cell_key = (x, y)
                if cell_key not in self.grid:
                    self.grid[cell_key] = []
                self.grid[cell_key].append(segment_data)

    def query_nearest_with_bearing(
        self,
        lat,
        lon,
        osm_bearing,
        max_dist_meters=15.0,
        bearing_tolerance=30.0,
        use_source_priority=False,
        deprioritize_facility_types=None,
    ):
        cell_x, cell_y = self._get_cell(lat, lon)
        candidates = []
        
        for dx in [-1, 0, 1]:
            for dy in [-1, 0, 1]:
                cell_key = (cell_x + dx, cell_y + dy)
                if cell_key in self.grid:
                    candidates.extend(self.grid[cell_key])
                    
        if not candidates:
            return None
            
        best_candidate = None
        best_rank = (999999, 999999, float("inf"))
        checked_segments = set()
        
        for lat1, lon1, lat2, lon2, feat_idx, props, gis_bearing in candidates:
            seg_key = (lat1, lon1, lat2, lon2, feat_idx)
            if seg_key in checked_segments:
                continue
            checked_segments.add(seg_key)
            
            if bearing_difference_undirected(osm_bearing, gis_bearing) > bearing_tolerance:
                continue
                
            dist = point_to_segment_distance((lat, lon), (lat1, lon1), (lat2, lon2))
            if dist > max_dist_meters:
                continue
            priority = int(props.get("SOURCE_PRIORITY") or 10) if use_source_priority else 10
            deprioritized = 0
            if deprioritize_facility_types:
                eff_fac = _effective_offstreet_facility(props)
                if eff_fac in deprioritize_facility_types:
                    deprioritized = 1
            rank = (deprioritized, priority, dist)
            if rank < best_rank:
                best_rank = rank
                best_candidate = (props, dist)
                
        return best_candidate


def calculate_centroid(pts):
    """Calculate exact centroid of a 2D polygon using shifted coordinates to avoid floating point cancellation."""
    if not pts:
        return 0.0, 0.0
    # Use first point as offset to prevent precision loss with large coordinates
    offset_x, offset_y = pts[0]
    shifted_pts = [[x - offset_x, y - offset_y] for x, y in pts]
    A = 0.0
    Cx = 0.0
    Cy = 0.0
    for i in range(len(shifted_pts) - 1):
        x0, y0 = shifted_pts[i]
        x1, y1 = shifted_pts[i+1]
        factor = (x0 * y1 - x1 * y0)
        A += factor
        Cx += (x0 + x1) * factor
        Cy += (y0 + y1) * factor
    A = 0.5 * A
    if A == 0.0:
        # Fallback to average of unique vertices
        unique_pts = pts[:-1] if len(pts) > 1 and pts[0] == pts[-1] else pts
        return sum(p[1] for p in unique_pts) / len(unique_pts), sum(p[0] for p in unique_pts) / len(unique_pts)
    
    Cx = Cx / (6 * A) + offset_x  # Longitude (x)
    Cy = Cy / (6 * A) + offset_y  # Latitude (y)
    return Cy, Cx  # Returns (lat, lon)

def _parse_osm_layer(tags):
    """Parse vertical OSM layer integer from layer/tunnel/bridge tags (matches Rust parse_osm_layer)."""
    raw = str((tags or {}).get("layer") or "").strip()
    if raw:
        try:
            val = float(raw.split(";")[0].strip())
            if math.isfinite(val):
                return int(val)
        except ValueError:
            pass
    tunnel = str((tags or {}).get("tunnel") or "").strip().lower()
    if tunnel in {"yes", "building_passage", "culvert", "underpass"}:
        return -1
    bridge = str((tags or {}).get("bridge") or "").strip().lower()
    if bridge in {"yes", "viaduct", "boardwalk"}:
        return 1
    return 0


def _is_grade_separated_way(tags):
    """Return True for bridges, tunnels, or non-zero OSM layer ways."""
    tunnel = str((tags or {}).get("tunnel") or "").strip().lower()
    if tunnel in {"yes", "building_passage", "culvert", "underpass"}:
        return True
    bridge = str((tags or {}).get("bridge") or "").strip().lower()
    if bridge in {"yes", "viaduct", "boardwalk"}:
        return True
    return _parse_osm_layer(tags) != 0


def _is_golf_path_way(tags):
    """Return True for OSM golf course cart paths that should never be routed as bike infrastructure."""
    golf = str(tags.get("golf", "")).strip().lower()
    if golf in {"cartpath", "path"}:
        return True
    highway = str(tags.get("highway", "")).strip().lower()
    if highway not in {"path", "footway", "track", "service"}:
        return False
    golf_cart = str(tags.get("golf_cart", "")).strip().lower()
    if golf_cart in {"designated", "only", "yes"}:
        return True
    note = str(tags.get("note", "")).strip().lower()
    description = str(tags.get("description", "")).strip().lower()
    for text in (note, description):
        if any(neg in text for neg in ("no golf", "prohibited", "not allowed", "crossing")):
            continue
        if "golf cart path" in text or "cartpath" in text or "cart path" in text:
            return True
    return False


def get_way_class_and_multiplier(tags, weights, way_nodes=None, safe_crossing_nodes=None, node_highways=None):
    """Categorize the way and return its infrastructure type and weighting multiplier."""
    if _is_golf_path_way(tags):
        return "blocked", 999999.0

    highway = str(tags.get("highway", "")).strip().lower()
    cycleway = tags.get("cycleway", "")
    cycleway_left = tags.get("cycleway:left", "")
    cycleway_right = tags.get("cycleway:right", "")
    cycleway_both = tags.get("cycleway:both", "")
    sidewalk = tags.get("sidewalk", "")
    bicycle = str(tags.get("bicycle", "")).strip().lower()

    # Explicitly prohibited or illegal ways must never leak into the routable graph.
    if bicycle in {"no", "prohibited"}:
        return "blocked", 999999.0
    if highway in {"motorway", "motorway_link", "trunk", "trunk_link", "steps", "construction", "proposed"}:
        return "blocked", 999999.0
    if highway == "busway":
        if bicycle in {"yes", "designated", "permissive"}:
            return "busy_with_lane", weights.get("busy_with_lane", 5.0)
        return "blocked", 999999.0

    # Check for crossings first
    is_crossing = (tags.get("footway") == "crossing" or tags.get("cycleway") == "crossing" or highway == "crossing")
    if is_crossing and way_nodes and safe_crossing_nodes is not None and node_highways is not None:
        intersects_busy = False
        intersects_safe_node = False
        
        for node_id in way_nodes:
            # Check if this node touches a busy street
            busy_types = ["primary", "primary_link", "secondary", "secondary_link", "tertiary", "tertiary_link"]
            node_ways = node_highways.get(node_id, set())
            if any(bt in node_ways for bt in busy_types):
                intersects_busy = True
            if node_id in safe_crossing_nodes:
                intersects_safe_node = True
                
        if intersects_busy:
            way_crossing = tags.get("crossing", "")
            way_is_safe = (
                way_crossing in {"traffic_signals", "toucan", "pelican", "pegasus", "controlled", "marked", "zebra"}
                or tags.get("crossing:signals") == "yes"
                or tags.get("crossing:signals:pedestrian") == "yes"
                or tags.get("flashing_lights") in {"yes", "button"}
                or tags.get("crossing:bicycle") in {"yes", "designated"}
                or tags.get("crossing:markings") in {"yes", "marked", "zebra", "surface"}
            )
            if intersects_safe_node or way_is_safe:
                return "crossing_safe", weights.get("crossing_safe", 1.0)
            else:
                return "crossing_unsafe", weights.get("crossing_unsafe", 3.0)
        else:
            # Crosses a quiet street or footpath connector: comfortable
            return "crossing_safe", weights.get("crossing_safe", 1.0)
        
    # Check lanes count
    lanes_str = tags.get("lanes", "")
    try:
        if ";" in lanes_str:
            lanes = max([int(x) for x in lanes_str.split(";") if x.isdigit()])
        else:
            lanes = int(lanes_str) if lanes_str.isdigit() else 2
    except:
        lanes = 2

    # Check forward/backward lanes
    try:
        lanes_fwd = int(tags.get("lanes:forward", "0"))
        lanes_bwd = int(tags.get("lanes:backward", "0"))
        if lanes_fwd + lanes_bwd > 0:
            lanes = lanes_fwd + lanes_bwd
    except:
        pass

    has_sidewalk = (sidewalk in ["yes", "both", "left", "right", "shared"]) or \
                   ("sidewalk:left" in tags) or ("sidewalk:right" in tags) or ("sidewalk:both" in tags)

    has_track = (cycleway == "track") or (cycleway_left == "track") or (cycleway_right == "track") or (cycleway_both == "track")

    # Check for standard bike lanes (on-street painted)
    has_bike_lane = (cycleway in ["lane", "opposite_lane"]) or \
                    (cycleway_left in ["lane", "opposite_lane"]) or \
                    (cycleway_right in ["lane", "opposite_lane"]) or \
                    (cycleway_both in ["lane", "opposite_lane"])

    # Check for separated cycle tracks or dedicated paths first.
    # Explicit sidewalks (footway=sidewalk) stay classified as sidewalk unless GIS
    # confirms they are a Multi-Use Path or Bike Park Path.
    is_sidewalk_way = tags.get("footway") == "sidewalk"
    surface = str(tags.get("surface", "")).lower()
    access_tag = str(tags.get("access", "")).strip().lower()
    has_explicit_bike_allow = bicycle in {"yes", "designated", "permissive"}
    is_private_path = access_tag in {"private", "no"} and not has_explicit_bike_allow
    is_shared_or_paved_path = (
        highway == "path"
        and not is_sidewalk_way
        and not is_private_path
        and bicycle not in {"no", "private"}
        and (
            tags.get("segregated") in {"no", "yes"}
            or surface in {"paved", "asphalt", "concrete"}
        )
    )
    if (
        highway == "cycleway"
        or (highway in ["path", "footway"] and not is_sidewalk_way and bicycle in ["yes", "designated"])
        or is_shared_or_paved_path
        or has_track
    ):
        return "separated_path", weights.get("separated_path", 0.5)

    # 4+ Lane Block Rules
    if lanes >= 4:
        if has_bike_lane:
            return "busy_with_lane", weights.get("busy_with_lane", 5.0)
        elif not has_sidewalk:
            return "blocked", 999999.0
        else:
            return "sidewalk_forced", weights.get("sidewalk_forced", 6.0)

    # Check for sharrows
    has_sharrow = (cycleway == "shared_lane") or (cycleway_left == "shared_lane") or (cycleway_right == "shared_lane") or (cycleway_both == "shared_lane")

    # Separate sidewalks / footways / pedestrian paths
    if highway in ["footway", "pedestrian", "path"] or tags.get("footway") == "sidewalk":
        return "sidewalk", weights.get("sidewalk", 2.0)

    # Quiet residential streets
    if highway in ["residential", "living_street", "service"]:
        if has_sharrow:
            return "sharrow_minor", weights.get("sharrow_minor", 1.5)
        else:
            # Keep quiet streets (even with painted lanes) in the residential class so
            # car-free separated paths remain strictly preferred over roadways.
            return "residential", weights.get("residential", 1.0)

    # Busy streets (primary, secondary, tertiary)
    if highway in ["primary", "primary_link", "secondary", "secondary_link", "tertiary", "tertiary_link"]:
        if has_bike_lane:
            is_designated = bicycle in ["yes", "designated"]
            if is_designated and lanes <= 2 and highway in ["tertiary", "tertiary_link", "unclassified"]:
                # Dedicated painted bike lanes + designated on a low-speed tertiary
                # → treat as sharrow_minor quality
                return "sharrow_minor", weights.get("sharrow_minor", 1.5)
            else:
                # Primary/secondary or high-lane-count: still a busy road with lane
                return "busy_with_lane", weights.get("busy_with_lane", 3.0)
        elif has_sharrow:
            is_designated = bicycle in ["yes", "designated"]
            if is_designated and lanes <= 2 and highway in ["tertiary", "tertiary_link", "unclassified"]:
                return "sharrow_minor", weights.get("sharrow_minor", 1.3)
            else:
                return "busy_with_sharrow", weights.get("busy_with_sharrow", 6.0)
        elif has_sidewalk:
            return "sidewalk", weights.get("sidewalk", 2.0)
        else:
            return "busy_undesignated", weights.get("busy_undesignated", 15.0)

    # Fall-through defaults
    if has_bike_lane:
        return "busy_with_lane", weights.get("busy_with_lane", 3.0)
    return "residential", weights.get("residential", 1.2)



NON_ROADWAY_HIGHWAYS = {"footway", "path", "pedestrian", "steps", "cycleway"}
OFFSTREET_MULTIUSE_TYPES = {"Multi-Use Path", "Bike Park Path"}
OFFSTREET_TRAIL_TYPES = {"Multi-Use Path", "Bike Park Path", "Soft Surface Trail"}
ARTERIAL_SIGNAL_WAIT_METERS = 110.0
MAJOR_CROSSING_WAIT_METERS = 180.0
MAJOR_INTERSECTION_WAIT_METERS = 300.0
MIN_EFFECTIVE_EDGE_MULTIPLIER = 0.32

QUALITY_COLORS = {
    "great": "#00e676",
    "good": "#84cc16",
    "fair": "#facc15",
    "caution": "#ff7a00",
    "poor": "#ff1744",
}

_CORRIDOR_DIR_TOKENS = {"n", "s", "e", "w", "north", "south", "east", "west"}
_CORRIDOR_SUFFIX_TOKENS = {
    "st", "street", "ave", "avenue", "blvd", "boulevard", "rd", "road",
    "pkwy", "parkway", "dr", "drive", "ln", "lane", "way", "ct", "court",
    "cir", "circle", "pl", "place", "trl", "trail", "hwy", "highway",
    "n", "s", "e", "w", "north", "south", "east", "west",
}


def parse_maxspeed_mph(tags):
    raw = str((tags or {}).get("maxspeed", "")).strip().lower()
    if not raw:
        return 0
    is_kph = ("km/h" in raw) or ("kph" in raw) or ("kmh" in raw)
    m = re.search(r"\d+(?:\.\d+)?", raw)
    if not m:
        return 0
    try:
        val = float(m.group(0))
    except ValueError:
        return 0
    if not math.isfinite(val) or val <= 0.0:
        return 0
    mph = round(val * 0.621371) if is_kph else round(val)
    if mph < 5 or mph > 80:
        return 0
    return int(mph)


def effective_roadway_speed_mph(tags):
    explicit = parse_maxspeed_mph(tags)
    if explicit > 0:
        return explicit
    hw = str((tags or {}).get("highway", "")).strip().lower()
    if hw in {"primary", "primary_link"}:
        return 40
    if hw in {"secondary", "secondary_link"}:
        return 35
    if hw in {"tertiary", "tertiary_link"}:
        return 30
    if hw in {"unclassified", "residential", "living_street", "service"}:
        return 25
    return 0


def normalize_road_corridor_name(name):
    tokens = [t for t in re.split(r"[^a-z0-9]+", str(name or "").lower()) if t]
    if not tokens:
        return ""
    start = 0
    while start + 1 < len(tokens) and tokens[start] in _CORRIDOR_DIR_TOKENS:
        start += 1
    end = len(tokens)
    while end > start + 1 and tokens[end - 1] in _CORRIDOR_SUFFIX_TOKENS:
        end -= 1
    return " ".join(tokens[start:end])


def _bearing_diff_undirected(b1, b2):
    d = abs(b1 - b2) % 360.0
    if d > 180.0:
        d = 360.0 - d
    return min(d, 180.0 - d)


class RoadwaySpatialIndex:
    """Grid spatial index over busy/major OSM roadways for parallel sidewalk and crossing context."""

    def __init__(self, cell_size=0.001):
        self.cell_size = cell_size
        self.segments = []
        self.grid = {}

    def _cell(self, lat, lon):
        return (int(lat / self.cell_size), int(lon / self.cell_size))

    def add_segment(self, lat1, lon1, lat2, lon2, speed_mph, is_major, is_high_stress_arterial, layer, corridor, display_name):
        if not (-90.0 <= lat1 <= 90.0 and -180.0 <= lon1 <= 180.0 and -90.0 <= lat2 <= 90.0 and -180.0 <= lon2 <= 180.0):
            return
        if abs(lat1 - lat2) > 0.05 or abs(lon1 - lon2) > 0.05:
            return
        sx, sy = self._cell(min(lat1, lat2), min(lon1, lon2))
        ex, ey = self._cell(max(lat1, lat2), max(lon1, lon2))
        if (ex - sx) > 50 or (ey - sy) > 50:
            return
        seg_idx = len(self.segments)
        self.segments.append((
            lat1, lon1, lat2, lon2,
            get_segment_bearing(lat1, lon1, lat2, lon2),
            int(speed_mph), bool(is_major), bool(is_high_stress_arterial),
            int(layer), corridor, display_name,
        ))
        for x in range(sx, ex + 1):
            for y in range(sy, ey + 1):
                self.grid.setdefault((x, y), []).append(seg_idx)

    def match_parallel_roadway(self, lat_u, lon_u, lat_v, lon_v, edge_layer=0):
        mid_lat = (lat_u + lat_v) * 0.5
        mid_lon = (lon_u + lon_v) * 0.5
        osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v)
        cx, cy = self._cell(mid_lat, mid_lon)
        max_speed = 0
        arterial_adj = False
        checked = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for seg_idx in self.grid.get((cx + dx, cy + dy), ()):
                    if seg_idx in checked:
                        continue
                    checked.add(seg_idx)
                    lat1, lon1, lat2, lon2, brg, spd, _maj, high_art, layer, _cor, _disp = self.segments[seg_idx]
                    if layer != edge_layer:
                        continue
                    if _bearing_diff_undirected(osm_bearing, brg) > 30.0:
                        continue
                    if point_to_segment_distance((mid_lat, mid_lon), (lat1, lon1), (lat2, lon2)) > 24.0:
                        continue
                    if spd > max_speed:
                        max_speed = spd
                    if high_art:
                        arterial_adj = True
        return max_speed, arterial_adj

    def classify_crossing_context(self, lat, lon, edge_layer=0):
        cx, cy = self._cell(lat, lon)
        checked = set()
        close_major = []
        wide_major = []
        max_speed = 0
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for seg_idx in self.grid.get((cx + dx, cy + dy), ()):
                    if seg_idx in checked:
                        continue
                    checked.add(seg_idx)
                    seg = self.segments[seg_idx]
                    lat1, lon1, lat2, lon2, _brg, spd, is_major, _ha, layer, _cor, _disp = seg
                    if layer != edge_layer:
                        continue
                    dist = point_to_segment_distance((lat, lon), (lat1, lon1), (lat2, lon2))
                    if dist <= 18.0 and spd > max_speed:
                        max_speed = spd
                    if is_major and dist <= 42.0:
                        wide_major.append((dist, seg))
                        if dist <= 18.0:
                            close_major.append((dist, seg))
        if not close_major:
            return 0, max_speed, []

        corridors = []

        def add_if_new(seg):
            nonlocal max_speed
            brg, spd, cor, disp = seg[4], seg[5], seg[9], seg[10]
            already = any(
                (cor == ec) if (cor and ec) else (_bearing_diff_undirected(brg, eb) < 35.0)
                for ec, eb, _ in corridors
            )
            if not already:
                corridors.append((cor, brg, disp))
            if spd > max_speed:
                max_speed = spd

        close_major.sort(key=lambda item: item[0])
        for _, seg in close_major:
            add_if_new(seg)

        wide_major.sort(key=lambda item: item[0])
        for _, seg in wide_major:
            if len(corridors) >= 2:
                break
            brg, cor = seg[4], seg[9]
            is_distinct_cross = all(
                ((bool(cor and ec and cor != ec) and _bearing_diff_undirected(brg, eb) >= 35.0)
                 or ((not cor or not ec) and _bearing_diff_undirected(brg, eb) >= 35.0))
                for ec, eb, _ in corridors
            )
            if is_distinct_cross:
                add_if_new(seg)

        road_names = sorted({disp for _, _, disp in corridors if disp and disp != "Unnamed Path"})
        return min(len(corridors), 2), max_speed, road_names


def compute_speed_modifier(infra_type, facility_type, is_four_lane, arterial_adjacent, speed_mph):
    speed_mph = int(speed_mph or 0)
    if speed_mph <= 0:
        return 1.0
    if infra_type == "sidewalk":
        if speed_mph <= 30:
            return 1.0
        if speed_mph <= 35:
            return 1.35 if arterial_adjacent else 1.20
        if speed_mph <= 40:
            return 2.00 if arterial_adjacent else 1.50
        if speed_mph <= 45:
            return 2.40 if arterial_adjacent else 1.80
        return 2.80 if arterial_adjacent else 2.10
    if infra_type == "sidewalk_forced":
        if speed_mph <= 30:
            return 0.90
        if speed_mph <= 35:
            return 1.00
        if speed_mph <= 40:
            return 1.30
        if speed_mph <= 45:
            return 1.55
        return 1.80
    if infra_type == "busy_with_lane":
        if not is_four_lane and speed_mph <= 35:
            if speed_mph <= 25:
                return 0.45
            if speed_mph <= 30:
                return 0.55
            return 0.70
        if speed_mph <= 25:
            return 0.70
        if speed_mph <= 30:
            return 0.80
        if speed_mph <= 35:
            return 0.95
        if speed_mph <= 40:
            return 1.35
        if speed_mph <= 45:
            return 1.70
        return 2.10
    if infra_type in {"sharrow_minor", "busy_with_sharrow", "busy_undesignated"}:
        if facility_type in {"Protected Bike Lane", "Separated Bike Lane"}:
            return 1.0
        if speed_mph <= 25:
            return 0.75
        if speed_mph <= 30:
            return 0.85
        if speed_mph <= 35:
            return 1.00
        if speed_mph <= 40:
            return 1.35
        if speed_mph <= 45:
            return 1.70
        return 2.10
    return 1.0


def compute_edge_quality(edge_data):
    """Return objective `(quality_tier, quality_color)` matching Rust `compute_edge_quality`."""
    infra = edge_data.get("type", "residential")
    if edge_data.get("bicycles_allowed", "Yes") == "No" or infra == "blocked":
        return "poor", QUALITY_COLORS["poor"]
    facility = edge_data.get("facility_type", "None")
    stress = edge_data.get("bikestress", "None")
    offstreet = edge_data.get("offstreet_type", "None")
    speed_mph = int(edge_data.get("speed_mph") or 0)
    is_four_lane = bool(edge_data.get("four_lane"))
    arterial_adjacent = bool(edge_data.get("arterial_adjacent"))
    crossing_major_roads = int(edge_data.get("crossing_major_roads") or 0)
    is_protected = facility in {"Protected Bike Lane", "Separated Bike Lane"}

    if infra == "crossing_unsafe":
        tier = "poor"
    elif infra == "crossing_safe":
        if crossing_major_roads >= 2:
            tier = "poor"
        elif crossing_major_roads == 1:
            tier = "caution"
        elif speed_mph >= 30:
            tier = "fair"
        else:
            tier = "good"
    elif infra == "separated_path":
        tier = "great"
    elif infra == "residential":
        tier = "great" if is_protected else "good"
    elif infra == "sharrow_minor":
        if is_protected:
            tier = "great"
        elif speed_mph >= 40 or is_four_lane:
            tier = "caution"
        else:
            tier = "fair"
    elif infra == "sidewalk":
        tier = "caution" if (arterial_adjacent or speed_mph >= 40) else "fair"
    elif infra == "sidewalk_forced":
        if is_protected:
            tier = "great"
        else:
            tier = "poor" if speed_mph >= 45 else "caution"
    elif infra == "busy_with_lane":
        if is_protected:
            tier = "great"
        elif 0 < speed_mph <= 25 and not is_four_lane:
            tier = "good"
        elif 0 < speed_mph <= 35 and not is_four_lane:
            tier = "fair"
        elif speed_mph >= 40 or is_four_lane or stress == "High":
            tier = "poor"
        else:
            tier = "caution"
    elif infra == "busy_with_sharrow":
        if is_protected:
            tier = "great"
        elif 0 < speed_mph <= 30 and not is_four_lane:
            tier = "caution"
        else:
            tier = "poor"
    elif infra == "busy_undesignated":
        if is_protected or offstreet in OFFSTREET_TRAIL_TYPES:
            tier = "great"
        else:
            tier = "poor"
    else:
        tier = "poor"
    return tier, QUALITY_COLORS[tier]


def compute_crossing_quality(crossing_type, major_road_count, max_speed_mph):
    major_road_count = int(major_road_count or 0)
    max_speed_mph = int(max_speed_mph or 0)
    if crossing_type == "crosswalk":
        tier = "poor" if (major_road_count >= 1 or max_speed_mph >= 35) else "caution"
    elif crossing_type in {"bike_signal", "flashing_beacon"}:
        if major_road_count >= 2:
            tier = "caution"
        elif major_road_count == 1:
            tier = "fair"
        else:
            tier = "great"
    else:
        if major_road_count >= 2:
            tier = "poor"
        elif major_road_count == 1 and max_speed_mph >= 40:
            tier = "caution"
        elif major_road_count == 1:
            tier = "fair"
        else:
            tier = "good"
    return tier, QUALITY_COLORS[tier]


_ENHANCED_CROSSING_RANK = {
    "Crossing Enhanced - Type E": (5, "E"),
    "Crossing Enhanced - Type D": (4, "D"),
    "Crossing Enhanced - Type B": (3, "B"),
    "Crossing Enhanced - Type C": (2, "C"),
    "Crossing Enhanced - Type A": (1, "A"),
}


def match_enhanced_crossing_near(lat, lon, spatial_index, max_dist_meters=18.0):
    """Return strongest Boulder-style Crossing Enhanced letter ('A'..'E') near (lat, lon)."""
    if not spatial_index:
        return None
    cell_x, cell_y = spatial_index._get_cell(lat, lon)
    checked = set()
    best_rank = 0
    best_dist = max_dist_meters + 1.0
    best_letter = None
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for lat1, lon1, lat2, lon2, feat_idx, props, _gis_bearing in spatial_index.grid.get((cell_x + dx, cell_y + dy), ()):
                seg_key = (lat1, lon1, lat2, lon2, feat_idx)
                if seg_key in checked:
                    continue
                checked.add(seg_key)
                rank_info = _ENHANCED_CROSSING_RANK.get(props.get("FACILITYTYPE"))
                if not rank_info:
                    continue
                dist = point_to_segment_distance((lat, lon), (lat1, lon1), (lat2, lon2))
                if dist > max_dist_meters:
                    continue
                rank, letter = rank_info
                if rank > best_rank or (rank == best_rank and dist < best_dist):
                    best_rank = rank
                    best_dist = dist
                    best_letter = letter
    return best_letter


def infer_osm_roadway_stress(tags, is_major_way):
    """Fallback Low/High stress inference from OSM tags when no municipal GIS stress matches."""
    highway = (tags or {}).get("highway", "")
    if is_major_way or highway in {"primary", "primary_link", "secondary", "secondary_link"}:
        return "High"
    if highway in {"residential", "living_street"}:
        return "Low"
    return "None"


def match_stress_for_edge(u, v, nodes, spatial_index):
    """Returns (stress_level, facility_type) from canonical GIS stress/facility layers.

    Uses source-priority precedence (City GIS=10 < County BLTS=20 < Regional DRCOG=30)
    with nearest distance tie-breaking within each tier, while independently merging
    non-None stress and facility attributes across layers.
    """
    if not spatial_index or u not in nodes or v not in nodes:
        return "None", "None"
    lat_u, lon_u = nodes[u]["lat"], nodes[u]["lon"]
    lat_v, lon_v = nodes[v]["lat"], nodes[v]["lon"]

    midpoint = ((lat_u + lat_v) / 2.0, (lon_u + lon_v) / 2.0)
    osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v)
    cell_x, cell_y = spatial_index._get_cell(midpoint[0], midpoint[1])

    best_stress = "None"
    best_stress_rank = (999999, 15.0)
    best_facility = "None"
    best_facility_rank = (999999, 15.0)
    checked_segments = set()

    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for lat1, lon1, lat2, lon2, feat_idx, props, gis_bearing in spatial_index.grid.get((cell_x + dx, cell_y + dy), []):
                seg_key = (lat1, lon1, lat2, lon2, feat_idx)
                if seg_key in checked_segments:
                    continue
                checked_segments.add(seg_key)

                if bearing_difference_undirected(osm_bearing, gis_bearing) > 30.0:
                    continue

                dist = point_to_segment_distance(midpoint, (lat1, lon1), (lat2, lon2))
                if dist > 15.0:
                    continue

                priority = int(props.get("SOURCE_PRIORITY") or 10)
                rank = (priority, dist)
                stress = props.get("BIKESTRESS") or "None"
                facility = props.get("FACILITYTYPE") or "None"
                if stress != "None" and rank < best_stress_rank:
                    best_stress_rank = rank
                    best_stress = stress
                if facility != "None" and rank < best_facility_rank:
                    best_facility_rank = rank
                    best_facility = facility

    return best_stress, best_facility


def has_nearby_stress_facility_for_edge(u, v, nodes, spatial_index, facility_type, max_dist_meters=15.0, bearing_tolerance=30.0):
    """Return True when any nearby parallel stress feature has the requested facility type."""
    if not spatial_index or u not in nodes or v not in nodes:
        return False

    lat_u, lon_u = nodes[u]["lat"], nodes[u]["lon"]
    lat_v, lon_v = nodes[v]["lat"], nodes[v]["lon"]
    midpoint = ((lat_u + lat_v) / 2.0, (lon_u + lon_v) / 2.0)
    osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v)
    cell_x, cell_y = spatial_index._get_cell(midpoint[0], midpoint[1])
    checked_segments = set()

    for dx in [-1, 0, 1]:
        for dy in [-1, 0, 1]:
            for lat1, lon1, lat2, lon2, feat_idx, props, gis_bearing in spatial_index.grid.get((cell_x + dx, cell_y + dy), []):
                if props.get("FACILITYTYPE") != facility_type:
                    continue

                seg_key = (lat1, lon1, lat2, lon2, feat_idx)
                if seg_key in checked_segments:
                    continue
                checked_segments.add(seg_key)

                if bearing_difference_undirected(osm_bearing, gis_bearing) > bearing_tolerance:
                    continue

                dist = point_to_segment_distance(midpoint, (lat1, lon1), (lat2, lon2))
                if dist <= max_dist_meters:
                    return True

    return False


PEDESTRIAN_ONLY_OFFSTREET_TYPES = {
    "Sidewalk",
    "Pedestrian Path",
    "Pedestrian Overpass",
    "Pedestrian Underpass",
    "Plaza Path",
}


def _effective_offstreet_facility(props):
    """Promote official detached trail sidepaths (e.g. Broomfield Trail) to Multi-Use Path."""
    facility_type = (props.get("FACILITYTYPE", "None") or "None")
    if facility_type == "Sidewalk":
        source_trail_type = str(props.get("SOURCE_TRAIL_TYPE") or "").strip().lower()
        source_bat_type = str(props.get("SOURCE_BAT_TRAILTYPE") or "").strip().lower()
        bicycles = str(props.get("BICYCLES") or "Yes").strip().lower()
        if (source_trail_type == "detached sidewalk" or source_bat_type == "trail") and bicycles != "no":
            return "Multi-Use Path"
    return facility_type


def match_offstreet_for_edge(u, v, nodes, spatial_index):
    if not spatial_index or u not in nodes or v not in nodes:
        return "None", "Yes", "Yes"
    lat_u, lon_u = nodes[u]["lat"], nodes[u]["lon"]
    lat_v, lon_v = nodes[v]["lat"], nodes[v]["lon"]

    midpoint = ((lat_u + lat_v) / 2.0, (lon_u + lon_v) / 2.0)
    osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v)

    match = spatial_index.query_nearest_with_bearing(
        midpoint[0], midpoint[1], osm_bearing,
        max_dist_meters=15.0, bearing_tolerance=30.0,
        use_source_priority=True,
        deprioritize_facility_types=PEDESTRIAN_ONLY_OFFSTREET_TYPES,
    )
    if match:
        props, dist = match
        facility_type = _effective_offstreet_facility(props)

        # Sidewalks and pedestrian paths run alongside roads and will naturally
        # snap onto the adjacent road edge. Their BICYCLES=No means the SIDEWALK
        # itself is ped-only — it must NOT block the road running next to it.
        if facility_type in PEDESTRIAN_ONLY_OFFSTREET_TYPES:
            return (facility_type, "Yes", "Yes")

        return (
            facility_type,
            props.get("BICYCLES", "Yes") or "Yes",
            props.get("EBIKE", "Yes") or "Yes"
        )
    return "None", "Yes", "Yes"


def _bike_edge_direction(tags, infra_type, facility_type="None"):
    """
    Determines valid travel direction(s) for a bike on this OSM way.
    Returns: "both" | "forward" | "reverse"
    """
    def tag_value(key):
        return str(tags.get(key, "") or "").strip().lower()

    def is_no(value):
        return value in {"no", "0", "false"}

    def is_yes(value):
        return value in {"yes", "1", "true"}

    oneway = tag_value("oneway")
    bike_oneway = tag_value("oneway:bicycle") or tag_value("bicycle:oneway")
    facility_type = facility_type or "None"

    # OSM contraflow tags explicitly permit bicycle travel against a motor-vehicle one-way.
    cycleway_values = {
        tag_value("cycleway"),
        tag_value("cycleway:left"),
        tag_value("cycleway:right"),
        tag_value("cycleway:both"),
    }
    has_contraflow = any(value in {"opposite", "opposite_lane", "opposite_track", "opposite_share_busway"} for value in cycleway_values)
    has_contraflow = has_contraflow or tag_value("cycleway:oneway") == "no"
    has_contraflow = has_contraflow or tag_value("cycleway:left:oneway") == "no"
    has_contraflow = has_contraflow or tag_value("cycleway:right:oneway") == "no"
    has_contraflow = has_contraflow or tag_value("cycleway:both:oneway") == "no"
    has_contraflow = has_contraflow or tag_value("bicycle:backward") in {"yes", "designated", "permissive"}

    if facility_type == "Contra Flow Bike Lane" or is_no(bike_oneway) or has_contraflow:
        return "both"
    if bike_oneway == "-1":
        return "reverse"
    if is_yes(bike_oneway):
        return "forward"

    if oneway == "-1":
        return "reverse"
    if is_yes(oneway):
        return "forward"

    return "both"


def _iter_geojson_line_paths(geom):
    """Yield coordinate sequences for both LineString and MultiLineString geometries."""
    if not geom:
        return
    geom_type = geom.get("type")
    coords = geom.get("coordinates") or []
    if geom_type == "LineString":
        yield coords
    elif geom_type == "MultiLineString":
        for line in coords:
            if isinstance(line, list):
                yield line


def compute_is_major_from_tags(tags):
    """Precompute whether an OSM way is a major road (4+ lanes or primary/secondary)."""
    if not tags:
        return False
    lane_values = re.findall(r"\d+", str(tags.get("lanes", "")))
    lanes = max((int(value) for value in lane_values), default=2)
    try:
        directional_lanes = int(tags.get("lanes:forward", "0")) + int(tags.get("lanes:backward", "0"))
        if directional_lanes:
            lanes = directional_lanes
    except (TypeError, ValueError):
        pass
    return lanes >= 4 or tags.get("highway", "") in {"primary", "primary_link", "secondary", "secondary_link"}


def install_region_bundle(region_id, bundle):
    """Install a fully loaded/constructed graph bundle and alias named regions for the unified graph."""
    graph = bundle["G"]
    region_graphs.register_node_index(graph)
    targets = _status_targets(region_id)
    for target in targets:
        graphs_by_region[target] = graph
        nodes_by_region[target] = bundle["nodes"]
        safe_crossings_by_region[target] = bundle["safe_crossings"]
        four_lane_nodes_by_region[target] = bundle["four_lane_nodes"]
        bike_routes_geojson_by_region[target] = bundle["bike_routes_geojson"]


def _build_graph_rust(region_id, config, weights):
    """Build or load the unified/regional routing graph using the compiled Rust PyO3 core."""
    osm_files = iter_configured_source_files(config, "osm_cache_file", "osm_cache_files")
    stress_files = iter_configured_source_files(config, "stress_cache_file", "stress_cache_files")
    offstreet_files = iter_configured_source_files(config, "offstreet_cache_file", "offstreet_cache_files")

    # Ensure source cache files exist locally (falling back to network fetchers only if missing on single-region configs)
    if config.get("osm_cache_files") is not None:
        missing_osm = [
            os.path.basename(p)
            for p in osm_files
            if not os.path.exists(p) and os.path.basename(p) not in OPTIONAL_SOURCE_BASENAMES
        ]
        if missing_osm:
            err = FileNotFoundError(f"Missing required OSM tile(s) for {region_id}: {', '.join(missing_osm)}")
            mark_graph_build_error(region_id, err, engine="rust", source="build")
            return None
        osm_files = [p for p in osm_files if os.path.exists(p)]
    elif osm_files and not os.path.exists(osm_files[0]):
        try:
            fetch_osm_data(region_id)
        except Exception as e:
            mark_graph_build_error(region_id, e, engine="rust", source="build")
            return None

    source_hashes = get_source_hashes(config)
    source_hashes_json = json.dumps(source_hashes, sort_keys=True, separators=(",", ":"))
    config_fingerprint = make_config_fingerprint(region_id, config, weights)
    rust_cache_path = get_rust_cache_path(region_id)

    # Attempt fast binary cache load
    rust_graph, created_at, cached_routes_json, cache_status = _rust_routing.RustRoutingGraph.load_cache(
        rust_cache_path,
        GRAPH_BUILD_VERSION,
        region_id,
        config_fingerprint,
        source_hashes_json,
    )
    if rust_graph is not None and cache_status == "hit":
        bike_routes_payload = cached_routes_json if cached_routes_json else build_bike_routes_geojson(region_id)
        install_region_bundle(region_id, {
            "G": rust_graph,
            "nodes": {},
            "safe_crossings": set(),
            "four_lane_nodes": set(),
            "bike_routes_geojson": bike_routes_payload,
        })
        with graph_build_lock:
            for target in _status_targets(region_id):
                graph_build_statuses[target].update({
                    "source": "cache",
                    "cache_hit": True,
                    "cache_miss_reason": None,
                    "cache_creation_time": created_at,
                    "engine": "rust",
                })
        mark_graph_build_ready(region_id, rust_graph)
        print(
            f"[Rust Cache] Loaded {region_id} graph ({rust_graph.number_of_nodes()} nodes, "
            f"{rust_graph.number_of_edges()} edges) from binary cache."
        )
        return

    miss_reason = cache_status
    print(f"[Rust Cache] Cache miss for {region_id}. Reason: {miss_reason}. Building in Rust...")

    try:
        elev_file = config.get("elevation_grid_file")
        elev_path = elev_file if (elev_file and os.path.exists(elev_file)) else None
        rust_graph = _rust_routing.RustRoutingGraph.build_from_files(
            osm_files,
            [p for p in stress_files if os.path.exists(p)],
            [p for p in offstreet_files if os.path.exists(p)],
            {k: float(v) for k, v in (weights or DEFAULT_WEIGHTS).items()},
            elev_path,
        )
    except Exception as e:
        print(f"CRITICAL ERROR: Rust graph build failed for {region_id}: {e}")
        mark_graph_build_error(region_id, e, engine="rust", source="build")
        return None

    geojson = build_bike_routes_geojson(region_id, store=False)
    geojson_json = json.dumps(geojson, separators=(",", ":"))

    install_region_bundle(region_id, {
        "G": rust_graph,
        "nodes": {},
        "safe_crossings": set(),
        "four_lane_nodes": set(),
        "bike_routes_geojson": geojson_json,
    })

    cache_created_at = utc_now_iso()
    cache_saved = False
    try:
        unhashed = _find_unhashed_configured_source(config, source_hashes)
        current_hashes = get_source_hashes(config)
        if unhashed is None and current_hashes == source_hashes:
            rust_graph.save_cache(
                rust_cache_path,
                GRAPH_BUILD_VERSION,
                region_id,
                cache_created_at,
                config_fingerprint,
                source_hashes_json,
                geojson_json,
            )
            cache_saved = True
            print(f"[Rust Cache] Saved binary graph cache for {region_id} to {rust_cache_path}")
        else:
            print(f"[Rust Cache] Skipped saving cache for {region_id}: source files changed or missing")
    except Exception as e:
        print(f"[Rust Cache] Failed to save binary cache for {region_id}: {e}")

    with graph_build_lock:
        for target in _status_targets(region_id):
            if target not in graph_build_statuses:
                graph_build_statuses[target] = get_default_build_status()
            graph_build_statuses[target].update({
                "source": "build",
                "cache_hit": False,
                "cache_miss_reason": miss_reason,
                "cache_creation_time": cache_created_at if cache_saved else None,
                "engine": "rust",
            })

    mark_graph_build_ready(region_id, rust_graph)
    print(
        f"[Rust] Built {region_id} graph: {rust_graph.number_of_nodes()} nodes, "
        f"{rust_graph.number_of_edges()} edges."
    )


def build_graph(region_id=UNIFIED_GRAPH_ID, weights=None):
    """Build the routing graph from OSM + GIS data for the specified region or unified graph."""
    mark_graph_build_started(region_id)
    if weights is None:
        weights = DEFAULT_WEIGHTS

    config = get_region_config(region_id)

    # Use compiled Rust engine unless disabled or mocked out by Python unit tests
    if use_rust_routing() and not hasattr(fetch_osm_data, "assert_called") and not hasattr(load_graph_bundle, "assert_called"):
        return _build_graph_rust(region_id, config, weights)

    # Attempt cache load
    bundle, miss_reason = load_graph_bundle(region_id, config, weights)
    if bundle:
        install_region_bundle(region_id, bundle)
        with graph_build_lock:
            for target in _status_targets(region_id):
                graph_build_statuses[target].update({
                    "source": "cache",
                    "cache_hit": True,
                    "cache_miss_reason": None,
                    "cache_creation_time": bundle["metadata"]["created_at"]
                })
        mark_graph_build_ready(region_id, bundle["G"])
        print(f"[Cache] Loaded {region_id} graph from cache bundle successfully.")
        return

    # Cache miss: build from source
    print(f"[Cache] Cache miss for {region_id}. Reason: {miss_reason}. Rebuilding...")
    source_hashes = get_source_hashes(config)

    try:
        data = fetch_osm_data(region_id)
    except Exception as e:
        print(f"CRITICAL ERROR: Failed to fetch OSM data for {region_id}: {e}")
        print(f"Graph for {region_id} will not be built. Routing will be unavailable.")
        mark_graph_build_error(region_id, e, engine="python", source="build")
        return None

    G = nx.DiGraph()

    # Load stress data and build spatial index (if configured)
    spatial_index = None
    stress_files = iter_configured_source_files(config, "stress_cache_file", "stress_cache_files")
    if stress_files:
        try:
            stress_data = fetch_stress_data(region_id)
            spatial_index = SpatialGridIndex(cell_size=0.001)
            for idx, feature in enumerate(stress_data.get("features", [])):
                geom = feature.get("geometry", {})
                props = feature.get("properties", {})
                for coords in _iter_geojson_line_paths(geom):
                    for i in range(len(coords) - 1):
                        lon1, lat1 = coords[i][:2]
                        lon2, lat2 = coords[i+1][:2]
                        spatial_index.add_segment(lat1, lon1, lat2, lon2, idx, props)
            print(f"Bicycle stress spatial index built successfully for {region_id}.")
        except Exception as e:
            print(f"Error building bicycle stress spatial index for {region_id}: {e}")
            spatial_index = None

    # Load off-street data and build spatial index (if configured)
    offstreet_spatial_index = None
    offstreet_files = iter_configured_source_files(config, "offstreet_cache_file", "offstreet_cache_files")
    if offstreet_files:
        try:
            offstreet_data = fetch_offstreet_data(region_id)
            offstreet_spatial_index = SpatialGridIndex(cell_size=0.001)
            for idx, feature in enumerate(offstreet_data.get("features", [])):
                geom = feature.get("geometry", {})
                props = feature.get("properties", {})
                for coords in _iter_geojson_line_paths(geom):
                    for i in range(len(coords) - 1):
                        lon1, lat1 = coords[i][:2]
                        lon2, lat2 = coords[i+1][:2]
                        offstreet_spatial_index.add_segment(lat1, lon1, lat2, lon2, idx, props)
            print(f"Off-street spatial index built successfully for {region_id}.")
        except Exception as e:
            print(f"Error building off-street spatial index for {region_id}: {e}")
            offstreet_spatial_index = None

    # Load optional compact elevation grid for directional grade & route profiles
    elevation_grid = None
    elev_file = config.get("elevation_grid_file")
    if elev_file and os.path.exists(elev_file):
        try:
            elevation_grid = ElevationGrid.load(elev_file)
            print(f"Elevation grid loaded successfully for {region_id} ({elevation_grid.rows}x{elevation_grid.cols}).")
        except Exception as e:
            print(f"Error loading elevation grid for {region_id}: {e}")
            elevation_grid = None

    # Phase 1: Parse nodes & map network topology for crossings
    node_highways = {}
    safe_crossing_nodes = set()
    nodes = {}
    
    for element in data.get("elements", []):
        if element.get("type") == "node":
            node_id = element["id"]
            elev_m = elevation_grid.sample(element["lat"], element["lon"]) if elevation_grid is not None else None
            nodes[node_id] = {
                "lat": element["lat"],
                "lon": element["lon"],
                "elevation_m": elev_m,
                "tags": element.get("tags", {})
            }
            node_tags = element.get("tags", {})
            highway = node_tags.get("highway", "")
            crossing = node_tags.get("crossing", "")
            
            is_safe = False
            if highway == "traffic_signals":
                is_safe = True
            elif highway == "crossing":
                is_safe = (
                    crossing in ["traffic_signals", "toucan", "pelican", "pegasus", "controlled", "marked", "zebra"] or
                    node_tags.get("crossing:signals") == "yes" or
                    node_tags.get("crossing:signals:pedestrian") == "yes" or
                    node_tags.get("flashing_lights") in ["yes", "button"] or
                    node_tags.get("crossing:bicycle") in ["yes", "designated"] or
                    node_tags.get("crossing:markings") in ["yes", "marked", "zebra", "surface"]
                )
            
            if is_safe:
                safe_crossing_nodes.add(node_id)
                    
        elif element.get("type") == "way":
            way_nodes = element.get("nodes", [])
            way_tags = element.get("tags", {})
            highway = way_tags.get("highway", "")
            if highway:
                for node_id in way_nodes:
                    if node_id not in node_highways:
                        node_highways[node_id] = set()
                    node_highways[node_id].add(highway)

    # Pre-identify all ways that have lanes >= 4 and map arterial layers per OSM node
    four_lane_ways = {}
    four_lane_nodes = set()
    node_to_four_lane_ways = {}
    way_orientations = {}
    node_arterial_layers = {}
    roadway_index = RoadwaySpatialIndex(cell_size=0.001)
    
    for element in data.get("elements", []):
        if element.get("type") == "way":
            way_id = element["id"]
            way_nodes = element.get("nodes", [])
            tags = element.get("tags", {})
            highway = str(tags.get("highway", "")).strip().lower()
            if not highway or highway in {"motorway", "motorway_link", "trunk", "trunk_link", "steps", "busway", "construction", "proposed"}:
                continue
                
            lanes_str = tags.get("lanes", "")
            has_explicit_lanes = False
            lanes = 2
            try:
                if ";" in lanes_str:
                    parsed = [int(x) for x in lanes_str.split(";") if x.isdigit()]
                    if parsed:
                        lanes = max(parsed)
                        has_explicit_lanes = True
                elif lanes_str.isdigit():
                    lanes = int(lanes_str)
                    has_explicit_lanes = True
            except Exception:
                lanes = 2
                
            try:
                lanes_fwd = int(tags.get("lanes:forward", "0"))
                lanes_bwd = int(tags.get("lanes:backward", "0"))
                if lanes_fwd + lanes_bwd > 0:
                    lanes = lanes_fwd + lanes_bwd
                    has_explicit_lanes = True
            except Exception:
                pass
                
            is_divided_arterial = (
                tags.get("oneway") in {"yes", "1", "true", "-1"}
                and has_explicit_lanes
                and lanes >= 2
                and highway in {"primary", "primary_link", "secondary", "secondary_link"}
            )
            is_roadway_way = highway not in NON_ROADWAY_HIGHWAYS
            way_speed_mph = effective_roadway_speed_mph(tags) if is_roadway_way else 0
            is_major_corridor = (
                compute_is_major_from_tags(tags)
                or lanes >= 4
                or is_divided_arterial
                or way_speed_mph >= 40
                or highway in {"primary", "primary_link", "secondary", "secondary_link"}
            )
            is_high_stress_arterial = (
                way_speed_mph >= 40
                or (
                    highway in {"primary", "primary_link"}
                    and (lanes >= 4 or is_divided_arterial)
                )
            )
            if is_roadway_way and (
                is_major_corridor
                or highway in {"primary", "primary_link", "secondary", "secondary_link", "tertiary", "tertiary_link"}
                or way_speed_mph >= 30
            ):
                rd_layer = _parse_osm_layer(tags)
                disp_name = str(tags.get("name") or "").strip()
                corridor = normalize_road_corridor_name(disp_name)
                for idx_n in range(len(way_nodes) - 1):
                    nu_id, nv_id = way_nodes[idx_n], way_nodes[idx_n + 1]
                    if nu_id in nodes and nv_id in nodes:
                        roadway_index.add_segment(
                            nodes[nu_id]["lat"], nodes[nu_id]["lon"],
                            nodes[nv_id]["lat"], nodes[nv_id]["lon"],
                            way_speed_mph, is_major_corridor, is_high_stress_arterial,
                            rd_layer, corridor, disp_name,
                        )
            if is_major_corridor:
                art_layer = _parse_osm_layer(tags)
                art_name = str(tags.get("name") or "").strip().lower()
                for nid in way_nodes:
                    node_arterial_layers.setdefault(nid, []).append((art_layer, highway, art_name))

            if lanes >= 4 or is_divided_arterial:
                four_lane_ways[way_id] = tags
                for nid in way_nodes:
                    four_lane_nodes.add(nid)
                    if nid not in node_to_four_lane_ways:
                        node_to_four_lane_ways[nid] = set()
                    node_to_four_lane_ways[nid].add(way_id)
                
                # Determine orientation
                lats = [nodes[n]["lat"] for n in way_nodes if n in nodes]
                lons = [nodes[n]["lon"] for n in way_nodes if n in nodes]
                if lats and lons:
                    lat_span = max(lats) - min(lats)
                    lon_span = max(lons) - min(lons)
                    orientation = "NS" if lat_span > lon_span else "EW"
                else:
                    orientation = "NS"
                way_orientations[way_id] = orientation

    # Inherit signalized crossing safety for four_lane_nodes sitting inside a signalized
    # intersection box (<= 25 m from an OSM highway=traffic_signals node, e.g. divided boulevards
    # where OSM puts traffic_signals on approach stop bars rather than on the carriageway crossing
    # nodes like 13th St & Canyon Blvd). Does NOT emit synthetic /api/crossings pins.
    signal_grid = {}
    _sig_cell = 0.0005
    for _snid, _sdata in nodes.items():
        if (_sdata.get("tags") or {}).get("highway") == "traffic_signals":
            _slat, _slon = _sdata["lat"], _sdata["lon"]
            signal_grid.setdefault((int(math.floor(_slat / _sig_cell)), int(math.floor(_slon / _sig_cell))), []).append((_slat, _slon))
    if signal_grid:
        for _fnid in four_lane_nodes:
            if _fnid in safe_crossing_nodes or _fnid not in nodes:
                continue
            _flat, _flon = nodes[_fnid]["lat"], nodes[_fnid]["lon"]
            _ci, _cj = int(math.floor(_flat / _sig_cell)), int(math.floor(_flon / _sig_cell))
            _mx = 111320.0 * math.cos(math.radians(_flat))
            _found_sig = False
            for _di in (-1, 0, 1):
                for _dj in (-1, 0, 1):
                    for _slat, _slon in signal_grid.get((_ci + _di, _cj + _dj), ()):
                        if math.hypot((_flon - _slon) * _mx, (_flat - _slat) * 110540.0) <= 25.0:
                            safe_crossing_nodes.add(_fnid)
                            _found_sig = True
                            break
                    if _found_sig:
                        break
                if _found_sig:
                    break

    # Phase 2: Parse ways and create edges
    for element in data.get("elements", []):
        if element.get("type") == "way":
            way_id = element["id"]
            tags = element.get("tags", {})
            way_nodes = element.get("nodes", [])
            
            infra_type, multiplier = get_way_class_and_multiplier(
                tags, weights, way_nodes, safe_crossing_nodes, node_highways
            )
            
            # Skip blocked roads (unless it's a 4-lane way, in which case we still need crossing edges)
            if (infra_type == "blocked" or multiplier >= 100000.0) and way_id not in four_lane_ways:
                continue
                
            way_name = tags.get("name", "Unnamed Path")
            way_name_lower = str(tags.get("name") or "").strip().lower()
            is_major_way = compute_is_major_from_tags(tags)
            way_highway = str(tags.get("highway", "")).strip().lower()
            is_roadway = way_highway not in NON_ROADWAY_HIGHWAYS
            way_speed_mph = effective_roadway_speed_mph(tags) if is_roadway else 0
            way_layer = _parse_osm_layer(tags)
            way_grade_sep = _is_grade_separated_way(tags)
            way_surface = str(tags.get("surface") or "").strip().lower()
            way_unpaved = way_surface in {
                "dirt",
                "gravel",
                "unpaved",
                "ground",
                "earth",
                "rock",
                "grass",
                "sand",
                "mud",
                "fine_gravel",
                "compacted",
                "woodchips",
            }
            bike_route_network, bike_route_name = _extract_way_bike_route(tags)

            def _needs_layer_isolation(nid, is_endpoint=False):
                if way_layer == 0:
                    return False
                arts = node_arterial_layers.get(nid)
                if not arts:
                    return False
                if is_roadway and is_endpoint:
                    # Ground-level portal abutment of the same named road (even if a ramp joins here)
                    if way_name_lower and any(
                        al == 0 and an == way_name_lower for al, _, an in arts
                    ):
                        return False
                    # Elevated non-ramp roadway bridge terminating at a ground-level arterial junction
                    if (
                        way_layer > 0
                        and way_highway not in {"service", "primary_link", "secondary_link", "tertiary_link"}
                        and all(al == 0 for al, _, _ in arts)
                    ):
                        return False
                for art_layer, art_hw, art_name in arts:
                    if art_layer == way_layer:
                        continue
                    if is_roadway and (
                        (way_name_lower and art_name and way_name_lower == art_name)
                        or (not way_name_lower and not art_name and way_highway == art_hw)
                    ):
                        continue
                    return True
                return False
            
            if way_id in four_lane_ways:
                # Reconstruct parallel sides for 4+ lane way (only if not blocked)
                if infra_type != "blocked" and multiplier < 100000.0:
                    for i in range(len(way_nodes) - 1):
                        u = way_nodes[i]
                        v = way_nodes[i+1]
                        if u in nodes and v in nodes:
                            u_side1 = f"{u}_side1"
                            v_side1 = f"{v}_side1"
                            u_side2 = f"{u}_side2"
                            v_side2 = f"{v}_side2"
                            
                            G.add_node(u_side1, lat=nodes[u]["lat"], lon=nodes[u]["lon"], elevation_m=nodes[u].get("elevation_m"))
                            G.add_node(v_side1, lat=nodes[v]["lat"], lon=nodes[v]["lon"], elevation_m=nodes[v].get("elevation_m"))
                            G.add_node(u_side2, lat=nodes[u]["lat"], lon=nodes[u]["lon"], elevation_m=nodes[u].get("elevation_m"))
                            G.add_node(v_side2, lat=nodes[v]["lat"], lon=nodes[v]["lon"], elevation_m=nodes[v].get("elevation_m"))
                            
                            dist = haversine_distance((nodes[u]["lat"], nodes[u]["lon"]), (nodes[v]["lat"], nodes[v]["lon"]))
                            edge_infra_type = infra_type
                            edge_base_multiplier = multiplier
                            has_separate_cycleway = any(
                                str(tags.get(k, "")).strip().lower() == "separate"
                                for k in ("cycleway", "cycleway:left", "cycleway:right", "cycleway:both")
                            )
                            is_dedicated_cycleway = way_highway == "cycleway"
                            if is_roadway:
                                stress_level, facility_type = match_stress_for_edge(u, v, nodes, spatial_index)
                                if has_separate_cycleway and facility_type == "Contra Flow Bike Lane":
                                    facility_type = "None"
                                elif (
                                    not has_separate_cycleway
                                    and facility_type != "Contra Flow Bike Lane"
                                    and tags.get("oneway") in {"yes", "1", "true"}
                                    and has_nearby_stress_facility_for_edge(u, v, nodes, spatial_index, "Contra Flow Bike Lane")
                                ):
                                    facility_type = "Contra Flow Bike Lane"
                            else:
                                stress_level, facility_type = "None", "None"
                            offstreet_type, bicycles_allowed, ebike_allowed = match_offstreet_for_edge(u, v, nodes, offstreet_spatial_index)
                            if (is_dedicated_cycleway or is_roadway) and offstreet_type in PEDESTRIAN_ONLY_OFFSTREET_TYPES:
                                offstreet_type, bicycles_allowed, ebike_allowed = "None", "Yes", "Yes"
                            if is_roadway and offstreet_type in OFFSTREET_TRAIL_TYPES:
                                # Car roadways must not inherit off-street path/trail bonuses from parallel trails.
                                offstreet_type = "None"
                            if is_roadway and facility_type == "None" and offstreet_type == "On-Street Bike Lane":
                                facility_type = "On-Street Bike Lane"
                            if is_roadway and edge_infra_type == "sidewalk_forced" and facility_type in {
                                "Protected Bike Lane",
                                "Separated Bike Lane",
                                "On-Street Bike Lane",
                                "Buffered Bike Lane",
                                "Contra Flow Bike Lane",
                            }:
                                edge_infra_type = "busy_with_lane"
                            if is_roadway and stress_level == "None":
                                stress_level = infer_osm_roadway_stress(tags, is_major_way)
                            is_crossing_edge = edge_infra_type in {"crossing_safe", "crossing_unsafe"}
                            is_osm_sidewalk = edge_infra_type == "sidewalk" or str(tags.get("footway", "")).lower() == "sidewalk"
                            edge_speed_mph = way_speed_mph
                            arterial_adjacent = False
                            crossing_major_roads = 0
                            if not is_roadway and is_crossing_edge and not way_grade_sep:
                                cmaj, cspd, _ = roadway_index.classify_crossing_context(
                                    (nodes[u]["lat"] + nodes[v]["lat"]) * 0.5,
                                    (nodes[u]["lon"] + nodes[v]["lon"]) * 0.5,
                                    way_layer,
                                )
                                crossing_major_roads = cmaj
                                edge_speed_mph = cspd
                            elif not is_roadway and not is_crossing_edge and is_osm_sidewalk and not way_grade_sep:
                                edge_speed_mph, arterial_adjacent = roadway_index.match_parallel_roadway(
                                    nodes[u]["lat"], nodes[u]["lon"], nodes[v]["lat"], nodes[v]["lon"], way_layer
                                )
                            suppress_sidewalk_trail_promotion = is_osm_sidewalk and arterial_adjacent
                            if suppress_sidewalk_trail_promotion and offstreet_type in OFFSTREET_TRAIL_TYPES:
                                offstreet_type = "None"
                            if (
                                not is_roadway
                                and not is_crossing_edge
                                and not suppress_sidewalk_trail_promotion
                                and bicycles_allowed != "No"
                                and offstreet_type in OFFSTREET_TRAIL_TYPES
                            ):
                                edge_infra_type = "separated_path"
                                edge_base_multiplier = weights.get("separated_path", 0.5)
                                stress_level = "Low"
                            
                            # Apply GIS facility type bonus on top of base multiplier
                            edge_multiplier = edge_base_multiplier
                            FACILITY_BONUS = {
                                "Designated Bike Route": weights.get("facility_designated_route", 0.4),
                                "Protected Bike Lane": weights.get("facility_protected_lane", 0.3),
                                "Separated Bike Lane": weights.get("facility_protected_lane", 0.3),
                                "On-Street Bike Lane": weights.get("facility_onstreet_lane", 0.6),
                                "Bikeable Shoulder": weights.get("facility_bikeable_shoulder", 0.75),
                                "Contra Flow Bike Lane": weights.get("facility_contraflow", 0.5),
                            }
                            if facility_type in FACILITY_BONUS:
                                edge_multiplier = edge_base_multiplier * FACILITY_BONUS[facility_type]
                            weight = dist * edge_multiplier

                            direction = _bike_edge_direction(tags, edge_infra_type, facility_type)
                            is_crossing_edge = edge_infra_type in {"crossing_safe", "crossing_unsafe"}
                            is_sep_path = (
                                (
                                    edge_infra_type == "separated_path"
                                    or offstreet_type in OFFSTREET_MULTIUSE_TYPES
                                )
                                and offstreet_type != "Soft Surface Trail"
                                and not way_unpaved
                            )
                            fwd_grade, fwd_gain = compute_smoothed_edge_grade(
                                nodes[u].get("elevation_m"),
                                nodes[v].get("elevation_m"),
                                dist,
                                is_crossing=is_crossing_edge,
                                is_grade_separated=way_grade_sep,
                                is_separated_path=is_sep_path,
                            )
                            rev_grade, rev_gain = compute_smoothed_edge_grade(
                                nodes[v].get("elevation_m"),
                                nodes[u].get("elevation_m"),
                                dist,
                                is_crossing=is_crossing_edge,
                                is_grade_separated=way_grade_sep,
                                is_separated_path=is_sep_path,
                            )
                            base_edge_attrs = dict(
                                weight=weight,
                                length=dist,
                                type=edge_infra_type,
                                multiplier=edge_multiplier,
                                name=way_name,
                                bikestress=stress_level,
                                facility_type=facility_type,
                                offstreet_type=offstreet_type,
                                bicycles_allowed=bicycles_allowed,
                                ebike_allowed=ebike_allowed,
                                bike_route_network=bike_route_network,
                                bike_route_name=bike_route_name,
                                way_id=way_id,
                                is_major=is_major_way,
                                four_lane=True,
                                speed_mph=edge_speed_mph,
                                arterial_adjacent=arterial_adjacent,
                                crossing_major_roads=crossing_major_roads,
                                tags=tags,
                            )
                            if direction in ("both", "forward"):
                                fwd_attrs = dict(base_edge_attrs, grade_pct=fwd_grade, elevation_gain_m=fwd_gain)
                                G.add_edge(u_side1, v_side1, **fwd_attrs)
                                G.add_edge(u_side2, v_side2, **fwd_attrs)
                            if direction in ("both", "reverse"):
                                rev_attrs = dict(base_edge_attrs, grade_pct=rev_grade, elevation_gain_m=rev_gain)
                                G.add_edge(v_side1, u_side1, **rev_attrs)
                                G.add_edge(v_side2, u_side2, **rev_attrs)
                
                # Connect side1 and side2 at each node on this way
                is_divided_carriageway = str(tags.get("oneway", "")).strip().lower() in {"yes", "1", "true", "-1"}
                for nid in way_nodes:
                    if nid in nodes:
                        nid_side1 = f"{nid}_side1"
                        nid_side2 = f"{nid}_side2"
                        
                        length_crossing = 15.0
                        cmaj, cspd, _ = roadway_index.classify_crossing_context(
                            nodes[nid]["lat"], nodes[nid]["lon"], way_layer
                        )
                        crossing_major_roads = max(1, cmaj)
                        crossing_speed_mph = max(cspd, way_speed_mph)
                        if nid in safe_crossing_nodes:
                            crossing_type = "crossing_safe"
                        else:
                            crossing_type = "crossing_unsafe"
                        crossing_edge_template = {
                            "length": length_crossing,
                            "type": crossing_type,
                            "way_id": None,
                            "divided_arterial_crossing": is_divided_carriageway,
                            "crossing_major_roads": crossing_major_roads,
                            "speed_mph": crossing_speed_mph,
                            "tags": nodes[nid].get("tags", {}),
                        }
                        crossing_multiplier, weight_crossing = edge_cost_components(crossing_edge_template, weights)
                            
                        if not G.has_edge(nid_side1, nid_side2):
                            crossing_name = f"{way_name} Crossing"
                            nid_elev = nodes[nid].get("elevation_m")
                            G.add_node(nid_side1, lat=nodes[nid]["lat"], lon=nodes[nid]["lon"], elevation_m=nid_elev)
                            G.add_node(nid_side2, lat=nodes[nid]["lat"], lon=nodes[nid]["lon"], elevation_m=nid_elev)
                            G.add_edge(nid_side1, nid_side2,
                                       weight=weight_crossing,
                                       length=length_crossing,
                                       type=crossing_type,
                                       multiplier=crossing_multiplier,
                                       name=crossing_name,
                                       grade_pct=0.0,
                                       elevation_gain_m=0.0,
                                       bike_route_network="",
                                       bike_route_name="",
                                       way_id=None,
                                       divided_arterial_crossing=is_divided_carriageway,
                                       crossing_major_roads=crossing_major_roads,
                                       speed_mph=crossing_speed_mph,
                                       arterial_adjacent=False,
                                       four_lane=False,
                                       tags=nodes[nid].get("tags", {}))
                            G.add_edge(nid_side2, nid_side1,
                                       weight=weight_crossing,
                                       length=length_crossing,
                                       type=crossing_type,
                                       multiplier=crossing_multiplier,
                                       name=crossing_name,
                                       grade_pct=0.0,
                                       elevation_gain_m=0.0,
                                       bike_route_network="",
                                       bike_route_name="",
                                       way_id=None,
                                       divided_arterial_crossing=is_divided_carriageway,
                                       crossing_major_roads=crossing_major_roads,
                                       speed_mph=crossing_speed_mph,
                                       arterial_adjacent=False,
                                       four_lane=False,
                                       tags=nodes[nid].get("tags", {}))
            else:
                # For other streets, connect to side1 or side2 if they touch a 4+ lane node
                n_way_nodes = len(way_nodes)
                for i in range(n_way_nodes - 1):
                    u = way_nodes[i]
                    v = way_nodes[i+1]
                    if u in nodes and v in nodes:
                        u_name = u
                        v_name = v
                        u_is_endpoint = (i == 0)
                        v_is_endpoint = (i + 1 == n_way_nodes - 1)
                        
                        if _needs_layer_isolation(u, u_is_endpoint):
                            u_name = f"{u}_L{way_layer}"
                        elif u in four_lane_nodes:
                            parent_way_id = list(node_to_four_lane_ways[u])[0]
                            orientation = way_orientations[parent_way_id]
                            if orientation == "NS":
                                if nodes[v]["lon"] > nodes[u]["lon"]:
                                    u_name = f"{u}_side1"
                                else:
                                    u_name = f"{u}_side2"
                            else:
                                if nodes[v]["lat"] > nodes[u]["lat"]:
                                    u_name = f"{u}_side1"
                                else:
                                    u_name = f"{u}_side2"
                                    
                        if _needs_layer_isolation(v, v_is_endpoint):
                            v_name = f"{v}_L{way_layer}"
                        elif v in four_lane_nodes:
                            parent_way_id = list(node_to_four_lane_ways[v])[0]
                            orientation = way_orientations[parent_way_id]
                            if orientation == "NS":
                                if nodes[u]["lon"] > nodes[v]["lon"]:
                                    v_name = f"{v}_side1"
                                else:
                                    v_name = f"{v}_side2"
                            else:
                                if nodes[u]["lat"] > nodes[v]["lat"]:
                                    v_name = f"{v}_side1"
                                else:
                                    v_name = f"{v}_side2"
                                    
                        G.add_node(u_name, lat=nodes[u]["lat"], lon=nodes[u]["lon"], elevation_m=nodes[u].get("elevation_m"))
                        G.add_node(v_name, lat=nodes[v]["lat"], lon=nodes[v]["lon"], elevation_m=nodes[v].get("elevation_m"))
                        
                        dist = haversine_distance((nodes[u]["lat"], nodes[u]["lon"]), (nodes[v]["lat"], nodes[v]["lon"]))
                        edge_infra_type = infra_type
                        edge_base_multiplier = multiplier
                        has_separate_cycleway = any(
                            str(tags.get(k, "")).strip().lower() == "separate"
                            for k in ("cycleway", "cycleway:left", "cycleway:right", "cycleway:both")
                        )
                        is_dedicated_cycleway = way_highway == "cycleway"
                        if is_roadway:
                            stress_level, facility_type = match_stress_for_edge(u, v, nodes, spatial_index)
                            if has_separate_cycleway and facility_type == "Contra Flow Bike Lane":
                                facility_type = "None"
                            elif (
                                not has_separate_cycleway
                                and facility_type != "Contra Flow Bike Lane"
                                and tags.get("oneway") in {"yes", "1", "true"}
                                and has_nearby_stress_facility_for_edge(u, v, nodes, spatial_index, "Contra Flow Bike Lane")
                            ):
                                facility_type = "Contra Flow Bike Lane"
                        else:
                            stress_level, facility_type = "None", "None"
                        offstreet_type, bicycles_allowed, ebike_allowed = match_offstreet_for_edge(u, v, nodes, offstreet_spatial_index)
                        if (is_dedicated_cycleway or is_roadway) and offstreet_type in PEDESTRIAN_ONLY_OFFSTREET_TYPES:
                            offstreet_type, bicycles_allowed, ebike_allowed = "None", "Yes", "Yes"
                        if is_roadway and offstreet_type in OFFSTREET_TRAIL_TYPES:
                            offstreet_type = "None"
                        if is_roadway and facility_type == "None" and offstreet_type == "On-Street Bike Lane":
                            facility_type = "On-Street Bike Lane"
                        if is_roadway and edge_infra_type == "sidewalk_forced" and facility_type in {
                            "Protected Bike Lane",
                            "Separated Bike Lane",
                            "On-Street Bike Lane",
                            "Buffered Bike Lane",
                            "Contra Flow Bike Lane",
                        }:
                            edge_infra_type = "busy_with_lane"
                        if is_roadway and stress_level == "None":
                            stress_level = infer_osm_roadway_stress(tags, is_major_way)
                        is_crossing_edge = edge_infra_type in {"crossing_safe", "crossing_unsafe"}
                        is_osm_sidewalk = edge_infra_type == "sidewalk" or str(tags.get("footway", "")).lower() == "sidewalk"
                        edge_speed_mph = way_speed_mph
                        arterial_adjacent = False
                        crossing_major_roads = 0
                        if not is_roadway and is_crossing_edge and not way_grade_sep:
                            cmaj, cspd, _ = roadway_index.classify_crossing_context(
                                (nodes[u]["lat"] + nodes[v]["lat"]) * 0.5,
                                (nodes[u]["lon"] + nodes[v]["lon"]) * 0.5,
                                way_layer,
                            )
                            crossing_major_roads = cmaj
                            edge_speed_mph = cspd
                        elif not is_roadway and not is_crossing_edge and is_osm_sidewalk and not way_grade_sep:
                            edge_speed_mph, arterial_adjacent = roadway_index.match_parallel_roadway(
                                nodes[u]["lat"], nodes[u]["lon"], nodes[v]["lat"], nodes[v]["lon"], way_layer
                            )
                        suppress_sidewalk_trail_promotion = is_osm_sidewalk and arterial_adjacent
                        if suppress_sidewalk_trail_promotion and offstreet_type in OFFSTREET_TRAIL_TYPES:
                            offstreet_type = "None"
                        if (
                            not is_roadway
                            and not is_crossing_edge
                            and not suppress_sidewalk_trail_promotion
                            and bicycles_allowed != "No"
                            and offstreet_type in OFFSTREET_TRAIL_TYPES
                        ):
                            edge_infra_type = "separated_path"
                            edge_base_multiplier = weights.get("separated_path", 0.5)
                            stress_level = "Low"
                        
                        # Apply GIS facility type bonus on top of base multiplier
                        edge_multiplier = edge_base_multiplier
                        FACILITY_BONUS = {
                            "Designated Bike Route": weights.get("facility_designated_route", 0.4),
                            "Protected Bike Lane": weights.get("facility_protected_lane", 0.3),
                            "Separated Bike Lane": weights.get("facility_protected_lane", 0.3),
                            "On-Street Bike Lane": weights.get("facility_onstreet_lane", 0.6),
                            "Bikeable Shoulder": weights.get("facility_bikeable_shoulder", 0.75),
                            "Contra Flow Bike Lane": weights.get("facility_contraflow", 0.5),
                        }
                        if facility_type in FACILITY_BONUS:
                            edge_multiplier = edge_base_multiplier * FACILITY_BONUS[facility_type]
                        weight = dist * edge_multiplier
                        
                        direction = _bike_edge_direction(tags, edge_infra_type, facility_type)
                        is_crossing_edge = edge_infra_type in {"crossing_safe", "crossing_unsafe"}
                        is_sep_path = (
                            (
                                edge_infra_type == "separated_path"
                                or offstreet_type in OFFSTREET_MULTIUSE_TYPES
                            )
                            and offstreet_type != "Soft Surface Trail"
                            and not way_unpaved
                        )
                        fwd_grade, fwd_gain = compute_smoothed_edge_grade(
                            nodes[u].get("elevation_m"),
                            nodes[v].get("elevation_m"),
                            dist,
                            is_crossing=is_crossing_edge,
                            is_grade_separated=way_grade_sep,
                            is_separated_path=is_sep_path,
                        )
                        rev_grade, rev_gain = compute_smoothed_edge_grade(
                            nodes[v].get("elevation_m"),
                            nodes[u].get("elevation_m"),
                            dist,
                            is_crossing=is_crossing_edge,
                            is_grade_separated=way_grade_sep,
                            is_separated_path=is_sep_path,
                        )
                        base_edge_attrs = dict(
                            weight=weight,
                            length=dist,
                            type=edge_infra_type,
                            multiplier=edge_multiplier,
                            name=way_name,
                            bikestress=stress_level,
                            facility_type=facility_type,
                            offstreet_type=offstreet_type,
                            bicycles_allowed=bicycles_allowed,
                            ebike_allowed=ebike_allowed,
                            bike_route_network=bike_route_network,
                            bike_route_name=bike_route_name,
                            way_id=way_id,
                            is_major=is_major_way,
                            four_lane=False,
                            speed_mph=edge_speed_mph,
                            arterial_adjacent=arterial_adjacent,
                            crossing_major_roads=crossing_major_roads,
                            tags=tags,
                        )
                        if direction in ("both", "forward"):
                            G.add_edge(u_name, v_name, **dict(base_edge_attrs, grade_pct=fwd_grade, elevation_gain_m=fwd_gain))
                        if direction in ("both", "reverse"):
                            G.add_edge(v_name, u_name, **dict(base_edge_attrs, grade_pct=rev_grade, elevation_gain_m=rev_gain))

    # Attach crossing context onto crossing nodes for /api/crossings Python fallback
    for nid, ndata in nodes.items():
        ntags = ndata.get("tags", {})
        nhw = ntags.get("highway", "")
        if nhw in {"crossing", "traffic_signals"} and (nid in four_lane_nodes or nid in safe_crossing_nodes):
            cmaj, cspd, rnames = roadway_index.classify_crossing_context(ndata["lat"], ndata["lon"], 0)
            if cmaj == 0 and nid in four_lane_nodes:
                cmaj = 1
            ndata["crossing_major_roads"] = cmaj
            ndata["crossing_max_speed_mph"] = cspd
            ndata["crossing_road_names"] = rnames
            ndata["crossing_enhanced_type"] = match_enhanced_crossing_near(ndata["lat"], ndata["lon"], spatial_index, 18.0)

    # Get largest weakly connected component, then prune dead-end one-way sink/source traps
    # by taking the largest strongly connected component when a dominant SCC exists.
    if len(G) > 0:
        largest_cc = max(nx.weakly_connected_components(G), key=len)
        G_wcc = G.subgraph(largest_cc)
        largest_scc = max(nx.strongly_connected_components(G_wcc), key=len)
        if len(largest_scc) >= 2 and len(largest_scc) * 2 >= len(largest_cc):
            G_connected = G_wcc.subgraph(largest_scc).copy()
        else:
            G_connected = G_wcc.copy()
        print(f"Graph loaded successfully for {region_id}: {G_connected.number_of_nodes()} nodes, {G_connected.number_of_edges()} edges.")
    else:
        G_connected = G
        print(f"Warning: Graph for {region_id} is empty.")

    # Pre-build bike routes GeoJSON
    geojson = build_bike_routes_geojson(region_id)

    # Pre-populate graph with default weights so CLI routing tools remain in sync
    print(f"Populating graph for {region_id} with default routing weights...")
    update_graph_weights(G_connected, weights)

    # Install into memory structures
    bundle = {
        "G": G_connected,
        "nodes": nodes,
        "safe_crossings": safe_crossing_nodes,
        "four_lane_nodes": four_lane_nodes,
        "bike_routes_geojson": geojson,
    }
    install_region_bundle(region_id, bundle)

    # Publish only if the source files still match the snapshot used for this build.
    cache_created_at = utc_now_iso()
    cache_saved, cache_save_reason = save_graph_bundle(
        region_id,
        G_connected,
        nodes,
        safe_crossing_nodes,
        four_lane_nodes,
        geojson,
        config,
        weights,
        expected_source_hashes=source_hashes,
        created_at=cache_created_at,
    )
    if not cache_saved:
        print(f"[Cache] Graph for {region_id} is ready in memory but was not cached: {cache_save_reason}")

    with graph_build_lock:
        for target in _status_targets(region_id):
            if target not in graph_build_statuses:
                graph_build_statuses[target] = get_default_build_status()
            graph_build_statuses[target].update({
                "source": "build",
                "cache_hit": False,
                "cache_miss_reason": miss_reason,
                "cache_creation_time": cache_created_at if cache_saved else None
            })

    mark_graph_build_ready(region_id, G_connected)

BIKE_ROUTE_COORDINATE_PRECISION = 5


def get_bike_route_simplification_tolerance_meters():
    """Read display-layer simplification tolerance in meters. Zero disables simplification."""
    raw_value = os.environ.get(
        "BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS",
        DEFAULT_BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS,
    )
    try:
        return max(0.0, float(raw_value))
    except (TypeError, ValueError):
        fallback = float(DEFAULT_BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS)
        print(f"Invalid BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS={raw_value!r}; using {fallback}.")
        return fallback


BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS = get_bike_route_simplification_tolerance_meters()


def _point_to_segment_distance_meters(point, start, end, cos_lat):
    """Fast local equirectangular perpendicular distance in meters for display simplification."""
    px, py = point[0] * cos_lat * 111320.0, point[1] * 111320.0
    ax, ay = start[0] * cos_lat * 111320.0, start[1] * 111320.0
    bx, by = end[0] * cos_lat * 111320.0, end[1] * 111320.0
    dx, dy = bx - ax, by - ay
    if dx == 0.0 and dy == 0.0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _round_and_dedupe_coordinates(coordinates, precision=BIKE_ROUTE_COORDINATE_PRECISION):
    """Round [lon, lat] display coordinates and drop consecutive duplicates while preserving endpoints."""
    if not coordinates:
        return []
    rounded = []
    for coord in coordinates:
        pt = [round(float(coord[0]), precision), round(float(coord[1]), precision)]
        if not rounded or rounded[-1] != pt:
            rounded.append(pt)
    if len(rounded) == 1 and len(coordinates) >= 2:
        end_pt = [round(float(coordinates[-1][0]), precision), round(float(coordinates[-1][1]), precision)]
        rounded.append(end_pt)
    return rounded


def simplify_bike_route_line(
    coordinates,
    tolerance_meters=BIKE_ROUTE_SIMPLIFICATION_TOLERANCE_METERS,
    precision=BIKE_ROUTE_COORDINATE_PRECISION,
):
    """Simplify and round display-only GeoJSON coordinates with iterative Douglas-Peucker."""
    if not coordinates:
        return []

    working = coordinates
    if tolerance_meters > 0 and len(coordinates) > 2:
        cos_lat = math.cos(math.radians(float(coordinates[0][1])))
        keep = [False] * len(coordinates)
        keep[0] = True
        keep[-1] = True
        stack = [(0, len(coordinates) - 1)]
        while stack:
            start_idx, end_idx = stack.pop()
            max_dist = -1.0
            split_idx = -1
            start_pt = coordinates[start_idx]
            end_pt = coordinates[end_idx]
            for idx in range(start_idx + 1, end_idx):
                dist = _point_to_segment_distance_meters(coordinates[idx], start_pt, end_pt, cos_lat)
                if dist > max_dist:
                    max_dist = dist
                    split_idx = idx
            if max_dist > tolerance_meters and split_idx != -1:
                keep[split_idx] = True
                stack.append((start_idx, split_idx))
                stack.append((split_idx, end_idx))
        working = [coord for coord, kept in zip(coordinates, keep) if kept]

    if precision is not None:
        return _round_and_dedupe_coordinates(working, precision=precision)
    return working


BIKE_ROUTE_DISPLAY_CATEGORIES = {
    "paths": {
        "display_name": "Paths",
        "facility_types": ["Multi-Use Path", "Bike Park Path", "Soft Surface Trail", "Sidepath"],
    },
    "protected": {
        "display_name": "Protected Bike Lanes",
        "facility_types": ["Protected Bike Lane", "Separated Bike Lane", "Contra Flow Bike Lane"],
    },
    "lanes": {
        "display_name": "Bike Lanes",
        "facility_types": ["On-Street Bike Lane", "Bikeable Shoulder"],
    },
    "designated": {
        "display_name": "Designated Bike Routes",
        "facility_types": ["Designated Bike Route"],
    },
    "connectors": {
        "display_name": "Trail Crossings",
        "facility_types": ["Trail Crosswalk"],
    },
    "featured": {
        "display_name": "Official Loops",
        "facility_types": ["Official Loop"],
    },
    "other": {
        "display_name": "Other Bike Routes",
        "facility_types": [],
    },
}

BIKE_ROUTE_FEATURED_SPECS = (
    # Official Loops (matches vector style tier color: #f59e0b dark / #d97706 daylight)
    {
        "slug": "b180",
        "label": "Boulder B-180 Loop",
        "tier": "loop",
        "color": "#f59e0b",
        "daylight_color": "#d97706",
        "patterns": (),
    },
    {
        "slug": "b360",
        "label": "Boulder B-360 Loop",
        "tier": "loop",
        "color": "#f59e0b",
        "daylight_color": "#d97706",
        "patterns": (),
    },
    {
        "slug": "se_community_loop",
        "label": "Southeast Community Loop",
        "tier": "loop",
        "color": "#f59e0b",
        "daylight_color": "#d97706",
        "patterns": ("southeast community loop", "southeast community trail"),
    },
    {
        "slug": "north_broomfield_loop",
        "label": "North Broomfield Loop",
        "tier": "loop",
        "color": "#f59e0b",
        "daylight_color": "#d97706",
        "patterns": ("north broomfield loop",),
    },
    # Signature Named Regional & Town Trails (matches vector style tier color: #22d3ee dark / #0369a1 daylight)
    {
        "slug": "lake_link",
        "label": "Lake Link Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("lake link trail", "broomfield lake links"),
    },
    {
        "slug": "us36_bikeway",
        "label": "US 36 Bikeway",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("us-36 bikeway", "us 36 bikeway"),
    },
    {
        "slug": "broomfield_trail",
        "label": "Broomfield Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("broomfield trail", "north community trail"),
    },
    {
        "slug": "boulder_creek",
        "label": "Boulder Creek Path",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("boulder creek",),
    },
    {
        "slug": "coal_creek",
        "label": "Coal Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("coal creek",),
    },
    {
        "slug": "rock_creek",
        "label": "Rock Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("rock creek",),
    },
    {
        "slug": "big_dry_creek",
        "label": "Big Dry Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("big dry creek",),
    },
    {
        "slug": "lobo_trail",
        "label": "LoBo Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("longmont to boulder", "longmont-to-boulder", "lobo"),
    },
    {
        "slug": "farmers_highline",
        "label": "Farmers' High Line Canal Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("farmers' high line", "farmers high line"),
    },
    {
        "slug": "high_line_canal",
        "label": "High Line Canal Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("high line canal", "highline canal"),
    },
    {
        "slug": "clear_creek",
        "label": "Clear Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("clear creek",),
    },
    {
        "slug": "south_platte",
        "label": "South Platte River Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("south platte", "platte river trail", "s platte", "mary carter"),
    },
    {
        "slug": "cherry_creek",
        "label": "Cherry Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("cherry creek",),
    },
    {
        "slug": "bear_creek",
        "label": "Bear Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("bear creek",),
    },
    {
        "slug": "ralston_creek",
        "label": "Ralston Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("ralston creek",),
    },
    {
        "slug": "sand_creek",
        "label": "Sand Creek Regional Greenway",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("sand creek",),
    },
    {
        "slug": "c470_trail",
        "label": "C-470 Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("c-470", "c470", "470 trail"),
    },
    {
        "slug": "lee_gulch",
        "label": "Lee Gulch Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("lee gulch",),
    },
    {
        "slug": "little_dry_creek",
        "label": "Little Dry Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("little dry creek",),
    },
    {
        "slug": "willow_creek",
        "label": "Willow Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("willow creek",),
    },
    {
        "slug": "westerly_creek",
        "label": "Westerly Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("westerly creek",),
    },
    {
        "slug": "toll_gate_creek",
        "label": "Toll Gate Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("toll gate creek", "tollgate creek", "west toll gate", "east toll gate"),
    },
    {
        "slug": "piney_creek",
        "label": "Piney Creek Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("piney creek",),
    },
    {
        "slug": "st_vrain_greenway",
        "label": "St. Vrain Greenway",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("st. vrain greenway", "st vrain greenway", "saint vrain greenway"),
    },
    {
        "slug": "left_hand_greenway",
        "label": "Left Hand Greenway",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("left hand greenway", "lefthand greenway", "left hand creek"),
    },
    {
        "slug": "big_thompson_river",
        "label": "Big Thompson River Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("big thompson", "loveland recreation trail", "loveland loop"),
    },
    {
        "slug": "front_range_trail",
        "label": "Front Range Trail",
        "tier": "signature",
        "color": "#22d3ee",
        "daylight_color": "#0369a1",
        "patterns": ("front range trail", "long view trail", "longview trail"),
    },
)

BIKE_ROUTE_FEATURED_BY_SLUG = {spec["slug"]: spec for spec in BIKE_ROUTE_FEATURED_SPECS}

OFFICIAL_LOOP_GEOJSON_SPECS = (
    ("b180", "official_loops/b180.json", "official_b180.json"),
    ("b360", "official_loops/b360.json", "official_b360.json"),
)

_BIKE_ROUTE_GENERIC_LABELS = {
    "",
    "unnamed",
    "unnamed path",
    "unnamed route",
    "unnamed street",
    "unnamed broomfield trail",
    "not applicable",
    "multi-use path",
    "drcog active corridor",
    "broomfield bike lane",
    "broomfield on-street bike lane",
    "broomfield multi-use path",
    "broomfield soft surface trail",
    "broomfield trail links",
    "neighborhood trail",
    "neighborhood trail connection",
    "boulder county multi-use path",
    "boulder county soft surface trail",
    "boulder multi-use path",
    "boulder soft surface trail",
    "arvada multi-use path",
    "arvada soft surface trail",
    "lafayette multi-use path",
    "lafayette soft surface trail",
    "louisville multi-use path",
    "louisville soft surface trail",
    "westminster multi-use path",
    "westminster soft surface trail",
    "superior multi-use path",
    "superior soft surface trail",
    "erie multi-use path",
    "erie soft surface trail",
    "jeffco soft surface trail",
    "jeffco bikeway",
    "jeffco open space trail",
    "denver bikeway",
    "denver park trail",
    "denver unpaved trail",
    "westminster trail",
    "westminster bikeway",
    "arvada trail",
    "lakewood trail",
    "lakewood bikeway",
    "wheat ridge trail",
    "erie trail",
    "adams county trail",
    "englewood trail",
    "englewood path",
    "englewood bike route",
    "englewood bikeway",
    "englewood street",
    "sheridan trail",
    "sheridan bikeway",
    "littleton trail",
    "littleton bikeway",
    "littleton street",
    "greenwood village trail",
    "greenwood village bikeway",
    "centennial trail",
    "centennial bikeway",
    "centennial street",
    "ssprd trail",
    "south suburban trail",
    "arapahoe county trail",
    "arapahoe county street",
    "douglas county trail",
    "highlands ranch trail",
    "aurora trail",
    "aurora path",
    "aurora bikeway",
    "aurora bike lane",
    "aurora bike route",
    "aurora street",
    "thornton trail",
    "thornton bikeway",
    "northglenn trail",
    "commerce city trail",
    "brighton trail",
    "brighton bikeway",
    "brighton street",
    "longmont trail",
    "longmont bikeway",
    "longmont street",
    "lyons trail",
    "berthoud trail",
    "berthoud street",
    "loveland trail",
    "loveland bikeway",
    "loveland street",
    "larimer county trail",
    "larimer county road",
    "weld county trail",
    "weld county road",
    "drcog bikeway",
    "cotrex trail",
    "access",
    "other",
    "connecting sidewalk",
    "do not add to sea",
    "rt12",
    "equestrian",
    "golf cart path",
    "field",
}

_BIKE_ROUTE_JUNK_EXACT = {
    "",
    "<null>",
    "null",
    "none",
    "nil",
    "n/a",
    "na",
    "not applicable",
    "unknown",
    "unnamed",
    "unnamed path",
    "unnamed trail",
    "unnamed street",
    "unnamed route",
    "unnamed road",
    "tbd",
    "todo",
    "test",
    "temp",
    "do not add",
    "do not add to sea",
    "no name",
    "noname",
    "other",
    "misc",
    "error",
    "undefined",
    "nan",
    "-",
    "--",
    "?",
    "???",
}

_BIKE_ROUTE_JUNK_RE = re.compile(
    r"(^\s*[\d_\-#./]+\s*$"
    r"|\ufffd"
    r"|\?\?+"
    r"|^\s*(not\s+applicable|n/?a|null|none|unnamed\b|do\s+not\s+add)\b"
    r"|[<>{}\[\]|\\])",
    re.IGNORECASE,
)

_BIKE_ROUTE_ACRONYMS = {"us": "US", "sh": "SH", "co": "CO", "lobo": "LoBo", "nw": "NW", "ne": "NE", "sw": "SW", "se": "SE"}


def _is_junk_bike_route_name(text):
    """Return True for placeholder, null, or junk GIS name strings."""
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return True
    low = cleaned.lower()
    if low in _BIKE_ROUTE_JUNK_EXACT:
        return True
    if _BIKE_ROUTE_JUNK_RE.search(cleaned):
        return True
    return False


def _format_bike_route_label(raw_name):
    """Return a clean title-cased label for map display, or '' for generic/placeholder names."""
    text = " ".join(str(raw_name or "").strip().split())
    if _is_junk_bike_route_name(text):
        return ""
    low = text.lower()
    if low in _BIKE_ROUTE_GENERIC_LABELS:
        return ""
    if any(low.endswith(suffix) for suffix in (" multi-use path", " soft surface trail", " bike lane", " bike route")) and any(
        low.startswith(prefix) for prefix in (
            "broomfield ",
            "boulder ",
            "lafayette ",
            "louisville ",
            "westminster ",
            "arvada ",
            "superior ",
            "erie ",
            "jeffco ",
            "denver ",
            "lakewood ",
            "wheat ridge ",
            "adams county ",
            "englewood ",
            "sheridan ",
            "littleton ",
            "greenwood village ",
            "centennial ",
            "highlands ranch ",
            "arapahoe county ",
            "douglas county ",
            "aurora ",
            "thornton ",
            "northglenn ",
            "commerce city ",
            "brighton ",
            "longmont ",
            "lyons ",
            "berthoud ",
            "loveland ",
            "larimer county ",
            "weld county ",
        )
    ):
        return ""
    if text == text.upper():
        words = []
        for tok in text.split(" "):
            tlow = tok.lower()
            if tlow in _BIKE_ROUTE_ACRONYMS:
                words.append(_BIKE_ROUTE_ACRONYMS[tlow])
            elif "-" in tok:
                words.append("-".join(_BIKE_ROUTE_ACRONYMS.get(p.lower(), p.capitalize()) for p in tok.split("-")))
            else:
                words.append(tok.capitalize())
        return " ".join(words)
    return text


_BIKE_LABEL_ABBREVS = {
    "pkwy": "parkway",
    "pkway": "parkway",
    "av": "avenue",
    "ave": "avenue",
    "rd": "road",
    "st": "street",
    "blvd": "boulevard",
    "dr": "drive",
    "ln": "lane",
    "hwy": "highway",
    "os": "open space",
}

_BIKE_LABEL_GENERIC_CORE = {
    "trail", "trails", "path", "paths", "bikeway", "bike", "greenway",
    "multi", "use", "regional", "network", "link", "links", "loop",
    "road", "avenue", "parkway", "street", "boulevard", "drive", "lane",
    "north", "south", "east", "west", "n", "s", "e", "w", "the",
    "access", "connector", "connection", "spur", "park", "open", "space",
    "farm", "shore", "tributary", "canyon", "county", "city", "side", "main",
}

_BIKE_LABEL_TRAIL_HINT_RE = re.compile(
    r"\b(trail|trails|path|paths|bikeway|greenway|way|loop|walk|corridor)\b",
    re.IGNORECASE,
)


def _bike_label_clean_tokens(text):
    norm = re.sub(r"['’]s\b|['’]", "", str(text or "").lower())
    norm = re.sub(r"longmont[\s-]+to[\s-]+boulder", "lobo", norm)
    norm = re.sub(r"[^a-z0-9\s]", " ", norm)
    out = []
    for tok in norm.split():
        expanded = _BIKE_LABEL_ABBREVS.get(tok, tok)
        out.extend(expanded.split())
    return out


def _bike_label_acronym(text):
    toks = [
        t for t in _bike_label_clean_tokens(text)
        if t not in {"the", "of", "and", "multi", "use", "path", "trail"}
    ]
    return "".join(t[0] for t in toks if t)


def _merge_bike_route_labels(primary_label, secondary_label, max_len=48):
    """Combine a primary and secondary trail name when they represent distinct names for the same path."""
    p = _format_bike_route_label(primary_label)
    s = _format_bike_route_label(secondary_label)
    if not p:
        return s
    if not s:
        return p
    if not _BIKE_LABEL_TRAIL_HINT_RE.search(s):
        return p
    if re.search(r"\b(os|open space|park)\s+path\b", s, re.IGNORECASE):
        return p

    pf = match_featured_bike_route(p)
    sf = match_featured_bike_route(s)
    if pf and sf and pf["slug"] == sf["slug"]:
        return p

    ct1 = [t for t in _bike_label_clean_tokens(p) if t not in _BIKE_LABEL_GENERIC_CORE]
    ct2 = [t for t in _bike_label_clean_tokens(s) if t not in _BIKE_LABEL_GENERIC_CORE]
    if not ct2:
        return p
    j1, j2 = "".join(ct1), "".join(ct2)
    if not j2 or j1 == j2 or j2 in j1 or j1 in j2:
        return p
    set1, set2 = set(ct1), set(ct2)
    if set1 <= set2 or set2 <= set1:
        return p
    if len(set1 & set2) / max(1, min(len(set1), len(set2))) >= 0.65:
        return p
    if j1 == _bike_label_acronym(s) or j2 == _bike_label_acronym(p):
        return p

    first, second = (s, p) if (sf and not pf) else (p, s)
    combined = f"{first} / {second}"
    if len(combined) > max_len:
        return first
    return combined


_BIKE_ROUTE_FEATURED_EXCLUDED_TOKENS = (
    "network trail",
    "access",
    "spur",
    "connector",
    "connection",
    "park trail",
)


def match_featured_bike_route(name):
    """Match a trail/route name to a curated featured loop or signature regional trail spec."""
    normalized = str(name or "").translate(str.maketrans({
        "\u2018": "'",
        "\u2019": "'",
        "\u02bc": "'",
        "\u2032": "'",
    }))
    low = " ".join(normalized.strip().lower().split())
    if not low or low in _BIKE_ROUTE_GENERIC_LABELS or low.startswith("unnamed "):
        return None
    if any(tok in low for tok in _BIKE_ROUTE_FEATURED_EXCLUDED_TOKENS):
        return None
    for spec in BIKE_ROUTE_FEATURED_SPECS:
        for pattern in spec["patterns"]:
            if pattern in low:
                return spec
    return None

BIKE_ROUTE_FACILITY_CATEGORY = {
    facility_type: category
    for category, metadata in BIKE_ROUTE_DISPLAY_CATEGORIES.items()
    for facility_type in metadata["facility_types"]
}


def bike_route_display_category(facility_type):
    return BIKE_ROUTE_FACILITY_CATEGORY.get(facility_type, "other")


# Road-map-style progressive disclosure hierarchy (1 = Regional Spine -> 5 = Micro Connectors)
BIKE_TIER_MIN_ZOOM = {
    1: 8,   # Regional Spine & Official Loops (US 36, Boulder Creek, Coal Creek, Big Dry Creek, LoBo, B-180/B-360)
    2: 10,  # Major Arterials & High-Usage Corridors (DRCOG Active Corridors, Protected Lanes, >=150 daily bikes)
    3: 12,  # Secondary Network (Named Paved Paths, Sidepaths, On-Street Bike Lanes, ATC/active soft or designated)
    4: 13,  # Local & Soft Network (Unnamed local paths, Soft Surface Trails, Designated Bike Routes)
    5: 15,  # Micro-detail (Trail Crosswalk Connectors)
}
BIKE_TIER_HIGH_DAILY_BIKES = 150.0
BIKE_TIER_MODERATE_DAILY_BIKES = 75.0


def _parse_bike_width_ft(raw_value):
    if raw_value in (None, ""):
        return 0.0
    try:
        val = float(raw_value)
        return val if math.isfinite(val) and val > 0.0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _sample_bike_line_points(line):
    """Return 1-3 interior (lon, lat) probe points along a polyline for spatial calibration lookups."""
    n = len(line)
    if n < 2:
        return []
    if n == 2:
        return [
            (
                (float(line[0][0]) + float(line[1][0])) * 0.5,
                (float(line[0][1]) + float(line[1][1])) * 0.5,
            )
        ]
    idxs = sorted({max(1, n // 4), n // 2, min(n - 2, (3 * n) // 4)})
    return [(float(line[i][0]), float(line[i][1])) for i in idxs]


def classify_bike_route_tier(
    category,
    path_subtype="",
    featured_route="",
    label_name="",
    is_atc=False,
    daily_bikes=0.0,
    width_ft=0.0,
    osm_network="",
    is_spur=False,
):
    """Assign a 1-5 road-map-style importance tier for progressive zoom disclosure & styling."""
    if category == "connectors":
        return 5
    if is_spur:
        return 4
    net = str(osm_network or "").strip().lower()
    if featured_route or (net == "rcn" and category == "paths"):
        return 1
    if category == "protected":
        return 2

    bikes = float(daily_bikes or 0.0)
    width = float(width_ft or 0.0)
    has_name = bool(str(label_name or "").strip())

    if category in {"paths", "lanes"} and path_subtype != "soft":
        if (
            is_atc
            or net in {"rcn", "lcn"}
            or bikes >= BIKE_TIER_HIGH_DAILY_BIKES
            or (category == "paths" and path_subtype == "paved" and has_name and width >= 10.0)
        ):
            return 2
        if (
            category == "lanes"
            or path_subtype == "sidepath"
            or has_name
            or width >= 8.0
            or bikes >= BIKE_TIER_MODERATE_DAILY_BIKES
        ):
            return 3
        return 4

    if path_subtype == "soft" or category == "designated":
        if is_atc or net in {"rcn", "lcn"} or bikes >= BIKE_TIER_MODERATE_DAILY_BIKES:
            return 3
        return 4

    return 4


class _OsmBikeRouteSpatialIndex:
    """Grid spatial index over OSM `route=bicycle` (`rcn`/`lcn`) ways from cached OSM JSON files."""

    _NET_RANK = {"lcn": 1, "rcn": 2, "ncn": 3}

    def __init__(self, osm_files, cell_size=0.002):
        self.cell_size = float(cell_size)
        self.segs = []
        self.grid = {}
        self._load(osm_files)

    def _cell(self, lat, lon):
        return (int(math.floor(lat / self.cell_size)), int(math.floor(lon / self.cell_size)))

    def _load(self, osm_files):
        for path in osm_files or ():
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except Exception as exc:
                print(f"Skipping OSM bike relation index for {os.path.basename(path)}: {exc}")
                continue
            nodes = {}
            for el in data.get("elements") or ():
                if el.get("type") == "node" and "lat" in el and "lon" in el:
                    nodes[el["id"]] = (float(el["lat"]), float(el["lon"]))
            for el in data.get("elements") or ():
                if el.get("type") != "way":
                    continue
                tags = el.get("tags") or {}
                net = str(tags.get("bike_route_network") or "").strip().lower()
                if net not in self._NET_RANK:
                    continue
                meta = {
                    "network": net,
                    "name": str(tags.get("bike_route_name") or "").strip(),
                    "rank": self._NET_RANK[net],
                }
                nds = [nodes[nid] for nid in el.get("nodes") or () if nid in nodes]
                for (lat1, lon1), (lat2, lon2) in zip(nds, nds[1:]):
                    idx = len(self.segs)
                    self.segs.append((lat1, lon1, lat2, lon2, meta))
                    c1 = self._cell(min(lat1, lat2), min(lon1, lon2))
                    c2 = self._cell(max(lat1, lat2), max(lon1, lon2))
                    if (c2[0] - c1[0]) > 25 or (c2[1] - c1[1]) > 25:
                        continue
                    for x in range(c1[0], c2[0] + 1):
                        for y in range(c1[1], c2[1] + 1):
                            self.grid.setdefault((x, y), []).append(idx)

    def match(self, lat, lon, max_dist_m=30.0):
        if not self.segs:
            return None
        from calibration_index import _point_to_seg_m

        cx, cy = self._cell(lat, lon)
        best = None
        best_key = (-1, float("inf"))
        seen = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in self.grid.get((cx + dx, cy + dy), ()):
                    if idx in seen:
                        continue
                    seen.add(idx)
                    lat1, lon1, lat2, lon2, meta = self.segs[idx]
                    d = _point_to_seg_m(lat, lon, lat1, lon1, lat2, lon2)
                    if d <= max_dist_m:
                        cand_key = (meta["rank"], -d)
                        if best is None or cand_key > best_key:
                            best_key = cand_key
                            best = meta
        return best


class _OsmNamedPathSpatialIndex:
    """Grid spatial index over named OSM multi-use paths/cycleways with tangent alignment."""

    _ALLOWED_HIGHWAYS = {"path", "cycleway", "footway", "bridleway"}

    def __init__(self, osm_files, cell_size=0.001):
        self.cell_size = float(cell_size)
        self.segs = []
        self.grid = {}
        self._load(osm_files)

    def _cell(self, lat, lon):
        return (int(math.floor(lat / self.cell_size)), int(math.floor(lon / self.cell_size)))

    def _load(self, osm_files):
        for path in osm_files or ():
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except Exception as exc:
                print(f"Skipping OSM named path index for {os.path.basename(path)}: {exc}")
                continue
            nodes = {}
            for el in data.get("elements") or ():
                if el.get("type") == "node" and "lat" in el and "lon" in el:
                    nodes[el["id"]] = (float(el["lat"]), float(el["lon"]))
            for el in data.get("elements") or ():
                if el.get("type") != "way":
                    continue
                tags = el.get("tags") or {}
                hw = str(tags.get("highway") or "").strip().lower()
                if hw not in self._ALLOWED_HIGHWAYS:
                    continue
                if tags.get("footway") in {"crossing", "sidewalk"} or tags.get("crossing"):
                    continue
                label = _format_bike_route_label(tags.get("name"))
                if not label:
                    continue
                nds = [nodes[nid] for nid in el.get("nodes") or () if nid in nodes]
                for (lat1, lon1), (lat2, lon2) in zip(nds, nds[1:]):
                    cos_lat = math.cos(math.radians((lat1 + lat2) * 0.5))
                    dx = (lon2 - lon1) * 111320.0 * cos_lat
                    dy = (lat2 - lat1) * 110540.0
                    dist = math.hypot(dx, dy)
                    if dist < 1e-3:
                        continue
                    tx, ty = dx / dist, dy / dist
                    idx = len(self.segs)
                    self.segs.append((lat1, lon1, lat2, lon2, tx, ty, label))
                    c1 = self._cell(min(lat1, lat2), min(lon1, lon2))
                    c2 = self._cell(max(lat1, lat2), max(lon1, lon2))
                    if (c2[0] - c1[0]) > 25 or (c2[1] - c1[1]) > 25:
                        continue
                    for x in range(c1[0], c2[0] + 1):
                        for y in range(c1[1], c2[1] + 1):
                            self.grid.setdefault((x, y), []).append(idx)

    def match_line(self, coords, max_dist_m=12.0, min_alignment=0.7):
        """Return the dominant parallel OSM path name overlapping `coords` (lon, lat), or ''."""
        if not self.segs or not coords or len(coords) < 2:
            return ""
        from calibration_index import _point_to_seg_m

        n = len(coords)
        step_idxs = sorted({0, n // 4, n // 2, (3 * n) // 4, max(0, n - 2)})
        counts = {}
        for i in step_idxs:
            if i + 1 >= n:
                continue
            lon1, lat1 = float(coords[i][0]), float(coords[i][1])
            lon2, lat2 = float(coords[i + 1][0]), float(coords[i + 1][1])
            mlon, mlat = 0.5 * (lon1 + lon2), 0.5 * (lat1 + lat2)
            cos_lat = math.cos(math.radians(mlat))
            dx = (lon2 - lon1) * 111320.0 * cos_lat
            dy = (lat2 - lat1) * 110540.0
            mag = math.hypot(dx, dy)
            if mag < 1e-3:
                continue
            tx, ty = dx / mag, dy / mag
            cx, cy = self._cell(mlat, mlon)
            seen = set()
            best_lbl = ""
            best_d = float(max_dist_m)
            for dcx in (-1, 0, 1):
                for dcy in (-1, 0, 1):
                    for idx in self.grid.get((cx + dcx, cy + dcy), ()):
                        if idx in seen:
                            continue
                        seen.add(idx)
                        slat1, slon1, slat2, slon2, stx, sty, slbl = self.segs[idx]
                        if abs(tx * stx + ty * sty) < min_alignment:
                            continue
                        d = _point_to_seg_m(mlat, mlon, slat1, slon1, slat2, slon2)
                        if d <= best_d:
                            best_d = d
                            best_lbl = slbl
            if best_lbl:
                counts[best_lbl] = counts.get(best_lbl, 0) + 1
        if not counts:
            return ""
        return max(counts.items(), key=lambda kv: kv[1])[0]


class _OsmForbiddenHighwaySpatialIndex:
    """Grid spatial index over OSM motorways, toll roads, and bicycle=no expressways vs bikeable roads."""

    _FORBIDDEN_HIGHWAYS = {"motorway", "motorway_link"}
    _TRUNK_HIGHWAYS = {"trunk", "trunk_link"}
    _BIKEABLE_ROAD_HIGHWAYS = {
        "trunk",
        "trunk_link",
        "primary",
        "primary_link",
        "secondary",
        "secondary_link",
        "tertiary",
        "tertiary_link",
        "unclassified",
        "residential",
        "living_street",
        "service",
    }

    def __init__(self, osm_files, cell_size=0.002):
        self.cell_size = float(cell_size)
        self.forbidden_segs = []
        self.forbidden_grid = {}
        self.road_segs = []
        self.road_grid = {}
        self._load(osm_files)

    def _cell(self, lat, lon):
        return (int(math.floor(lat / self.cell_size)), int(math.floor(lon / self.cell_size)))

    @staticmethod
    def _pt_to_seg_m(px, py, x1, y1, x2, y2):
        cos_lat = math.cos(math.radians(py))
        mx = 111320.0 * cos_lat
        my = 110540.0
        ax, ay = (x1 - px) * mx, (y1 - py) * my
        bx, by = (x2 - px) * mx, (y2 - py) * my
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 <= 1e-9:
            return math.hypot(ax, ay)
        t = max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
        return math.hypot(ax + t * dx, ay + t * dy)

    def _index_segment(self, segs, grid, x1, y1, x2, y2, tx, ty):
        idx = len(segs)
        segs.append((x1, y1, x2, y2, tx, ty))
        c1 = self._cell(min(y1, y2), min(x1, x2))
        c2 = self._cell(max(y1, y2), max(x1, x2))
        if (c2[0] - c1[0]) > 25 or (c2[1] - c1[1]) > 25:
            return
        for cx in range(c1[0], c2[0] + 1):
            for cy in range(c1[1], c2[1] + 1):
                grid.setdefault((cx, cy), []).append(idx)

    def _load(self, osm_files):
        seen_ways = set()
        for path in osm_files or ():
            if not path or not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except Exception as exc:
                print(f"Skipping OSM forbidden highway index for {os.path.basename(path)}: {exc}")
                continue
            nodes = {}
            for el in data.get("elements") or ():
                if el.get("type") == "node" and "lat" in el and "lon" in el:
                    nodes[el["id"]] = (float(el["lon"]), float(el["lat"]))
            for el in data.get("elements") or ():
                if el.get("type") != "way":
                    continue
                wid = el.get("id")
                if wid is not None:
                    if wid in seen_ways:
                        continue
                    seen_ways.add(wid)
                tags = el.get("tags") or {}
                hw = str(tags.get("highway") or "").strip().lower()
                if not hw:
                    continue
                toll = str(tags.get("toll") or "").strip().lower()
                bike = str(tags.get("bicycle") or "").strip().lower()
                is_forbidden = (
                    hw in self._FORBIDDEN_HIGHWAYS
                    or toll in {"yes", "lane"}
                    or (hw in self._TRUNK_HIGHWAYS and bike == "no")
                )
                is_bikeable_road = (
                    not is_forbidden
                    and hw in self._BIKEABLE_ROAD_HIGHWAYS
                    and bike != "no"
                )
                if not is_forbidden and not is_bikeable_road:
                    continue
                nds = [nodes[nid] for nid in el.get("nodes") or () if nid in nodes]
                if len(nds) < 2:
                    continue
                segs = self.forbidden_segs if is_forbidden else self.road_segs
                grid = self.forbidden_grid if is_forbidden else self.road_grid
                for (x1, y1), (x2, y2) in zip(nds, nds[1:]):
                    cos_lat = math.cos(math.radians((y1 + y2) * 0.5))
                    dx = (x2 - x1) * 111320.0 * cos_lat
                    dy = (y2 - y1) * 110540.0
                    dist = math.hypot(dx, dy)
                    if dist < 1e-3:
                        continue
                    self._index_segment(segs, grid, x1, y1, x2, y2, dx / dist, dy / dist)

    def _min_aligned_dist(self, px, py, tx, ty, segs, grid, max_dist_m, min_alignment):
        if not segs:
            return float("inf")
        cx, cy = self._cell(py, px)
        best_d = float(max_dist_m) + 1.0
        seen = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in grid.get((cx + dx, cy + dy), ()):
                    if idx in seen:
                        continue
                    seen.add(idx)
                    x1, y1, x2, y2, stx, sty = segs[idx]
                    if abs(tx * stx + ty * sty) < min_alignment:
                        continue
                    d = self._pt_to_seg_m(px, py, x1, y1, x2, y2)
                    if d < best_d:
                        best_d = d
        return best_d if best_d <= max_dist_m else float("inf")

    def is_line_on_forbidden_highway(
        self,
        coords,
        forbidden_dist_m=22.0,
        bikeable_road_dist_m=14.0,
        on_road_dist_m=16.0,
        road_margin_m=3.0,
        min_alignment=0.819,
        step_m=25.0,
        min_forbidden_m=20.0,
        min_forbidden_ratio=0.5,
        max_on_road_ratio=0.25,
    ):
        """Return True when an on-street polyline lies on a motorway/toll/no-bike expressway rather than a bikeable road."""
        if not self.forbidden_segs or not coords or len(coords) < 2:
            return False
        total_len = 0.0
        forbidden_len = 0.0
        on_road_len = 0.0
        road_search_m = max(float(forbidden_dist_m), float(on_road_dist_m))
        for a, b in zip(coords, coords[1:]):
            x1, y1 = float(a[0]), float(a[1])
            x2, y2 = float(b[0]), float(b[1])
            cos_lat = math.cos(math.radians((y1 + y2) * 0.5))
            dx = (x2 - x1) * 111320.0 * cos_lat
            dy = (y2 - y1) * 110540.0
            seg_len = math.hypot(dx, dy)
            if seg_len < 1e-3:
                continue
            tx, ty = dx / seg_len, dy / seg_len
            n_steps = max(1, int(math.ceil(seg_len / float(step_m))))
            step_len = seg_len / n_steps
            for k in range(n_steps):
                tm = (k + 0.5) / n_steps
                px = x1 + (x2 - x1) * tm
                py = y1 + (y2 - y1) * tm
                d_forb = self._min_aligned_dist(
                    px, py, tx, ty, self.forbidden_segs, self.forbidden_grid, forbidden_dist_m, min_alignment
                )
                d_road = self._min_aligned_dist(
                    px, py, tx, ty, self.road_segs, self.road_grid, road_search_m, min_alignment
                )
                is_forb = d_forb <= forbidden_dist_m and (
                    d_road > bikeable_road_dist_m or (d_forb + road_margin_m) < d_road
                )
                total_len += step_len
                if is_forb:
                    forbidden_len += step_len
                elif d_road <= on_road_dist_m:
                    on_road_len += step_len
        if total_len <= 0.0 or forbidden_len <= 0.0:
            return False
        on_road_ratio = on_road_len / total_len
        forbidden_ratio = forbidden_len / total_len
        return on_road_ratio < max_on_road_ratio and (
            forbidden_len >= min_forbidden_m or forbidden_ratio >= min_forbidden_ratio
        )


def _bike_polyline_length_m(coords):
    tot = 0.0
    for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
        cos_lat = math.cos(math.radians((float(y1) + float(y2)) * 0.5))
        tot += math.hypot((float(x2) - float(x1)) * 111320.0 * cos_lat, (float(y2) - float(y1)) * 110540.0)
    return tot


def _endpoint_outward_unit_vec(coords, at_start):
    """Return unit vector (dx, dy) in meters pointing outward past a polyline endpoint."""
    if len(coords) < 2:
        return (0.0, 0.0)
    if at_start:
        p_end, p_prev = coords[0], coords[1]
    else:
        p_end, p_prev = coords[-1], coords[-2]
    cos_lat = math.cos(math.radians(float(p_end[1])))
    dx = (float(p_end[0]) - float(p_prev[0])) * 111320.0 * cos_lat
    dy = (float(p_end[1]) - float(p_prev[1])) * 110540.0
    mag = math.hypot(dx, dy)
    if mag <= 1e-6:
        return (0.0, 0.0)
    return (dx / mag, dy / mag)


def _identify_featured_route_spurs(
    items,
    max_spur_m=180.0,
    max_isolated_fragment_m=60.0,
    snap_m=10.0,
    bridge_m=45.0,
):
    """Topologically identify short dead-end access spurs branching off primary featured trails/loops.

    Builds an endpoint-snapped graph per `featured_route` slug, anchors T-junctions where a stub
    meets the interior of another segment, bridges collinear road-crossing gaps (<= bridge_m),
    and iteratively peels short dead-end chains (<= max_spur_m) attached to junctions plus tiny
    isolated fragments (<= max_isolated_fragment_m).
    """
    from collections import defaultdict
    from calibration_index import _point_to_seg_m

    by_slug = defaultdict(list)
    for idx, item in enumerate(items):
        slug = item.get("featured_route") or ""
        if slug and item.get("category") != "featured":
            by_slug[slug].append(idx)

    spur_indices = set()
    for slug, idxs in by_slug.items():
        if len(idxs) < 2:
            continue

        nodes = []

        def get_node(lon, lat):
            cos_lat = math.cos(math.radians(lat))
            kx = 111320.0 * cos_lat
            r2 = snap_m * snap_m
            for nid, (nx, ny) in enumerate(nodes):
                if ((nx - lon) * kx) ** 2 + ((ny - lat) * 110540.0) ** 2 <= r2:
                    return nid
            nid = len(nodes)
            nodes.append((lon, lat))
            return nid

        edges = {}
        adj = defaultdict(set)
        self_loops = []
        for item_idx in idxs:
            coords = items[item_idx]["line"]
            if len(coords) < 2:
                continue
            u = get_node(float(coords[0][0]), float(coords[0][1]))
            v = get_node(float(coords[-1][0]), float(coords[-1][1]))
            length_m = _bike_polyline_length_m(coords)
            if u == v:
                self_loops.append((item_idx, u, length_m))
                continue
            edges[item_idx] = (u, v, length_m)
            adj[u].add(item_idx)
            adj[v].add(item_idx)

        # Prune completely isolated tiny self-loops only (never tiny main-stem bridges on active nodes)
        for item_idx, u, length_m in self_loops:
            if len(adj[u]) == 0 and length_m <= max_isolated_fragment_m:
                spur_indices.add(item_idx)

        # Detect T-junction anchors where a node touches the interior of another same-slug segment
        anchors = set()
        anchor_r = snap_m + 4.0
        for nid, (nx, ny) in enumerate(nodes):
            inc = adj[nid]
            for item_idx in idxs:
                if item_idx in inc:
                    continue
                coords = items[item_idx]["line"]
                xs = [float(p[0]) for p in coords]
                ys = [float(p[1]) for p in coords]
                if (
                    nx < min(xs) - 0.00025
                    or nx > max(xs) + 0.00025
                    or ny < min(ys) - 0.00025
                    or ny > max(ys) + 0.00025
                ):
                    continue
                for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
                    if _point_to_seg_m(ny, nx, float(y1), float(x1), float(y2), float(x2)) <= anchor_r:
                        anchors.add(nid)
                        break
                if nid in anchors:
                    break

        # Bridge collinear road-crossing gaps between opposite degree-1 ends of the same trail
        deg1_nodes = [n for n, es in adj.items() if len(es) == 1 and n not in anchors]
        deg1_dirs = {}
        for n in deg1_nodes:
            eid = next(iter(adj[n]))
            u, v, _ = edges[eid]
            deg1_dirs[n] = _endpoint_outward_unit_vec(items[eid]["line"], at_start=(n == u))

        virtual_id = -1
        bridged = set()
        for i, n1 in enumerate(deg1_nodes):
            if n1 in bridged:
                continue
            x1, y1 = nodes[n1]
            d1x, d1y = deg1_dirs[n1]
            cos_lat = math.cos(math.radians(y1))
            kx = 111320.0 * cos_lat
            best_n2 = None
            best_d = bridge_m
            for n2 in deg1_nodes[i + 1:]:
                if n2 in bridged:
                    continue
                x2, y2 = nodes[n2]
                vx = (x2 - x1) * kx
                vy = (y2 - y1) * 110540.0
                d = math.hypot(vx, vy)
                if d <= 1e-3 or d > best_d:
                    continue
                ux, uy = vx / d, vy / d
                d2x, d2y = deg1_dirs[n2]
                # Require both ends to point roughly toward each other across the crossing
                if (d1x * ux + d1y * uy) >= 0.45 and (d2x * (-ux) + d2y * (-uy)) >= 0.45:
                    best_d = d
                    best_n2 = n2
            if best_n2 is not None:
                edges[virtual_id] = (n1, best_n2, best_d)
                adj[n1].add(virtual_id)
                adj[best_n2].add(virtual_id)
                bridged.add(n1)
                bridged.add(best_n2)
                virtual_id -= 1

        # Iteratively peel short dead-end spur chains back to junctions (deg >= 3 or T-anchor)
        pruned_depth = defaultdict(float)
        changed = True
        while changed:
            changed = False
            leaves = [n for n, es in list(adj.items()) if len(es) == 1 and n not in anchors]
            for leaf in leaves:
                if len(adj[leaf]) != 1 or leaf in anchors:
                    continue
                chain_eids = []
                chain_nodes = [leaf]
                cur = leaf
                prev_eid = None
                total_len = pruned_depth[leaf]
                while True:
                    next_eids = [e for e in adj[cur] if e != prev_eid]
                    if not next_eids:
                        break
                    eid = next_eids[0]
                    u, v, seg_len = edges[eid]
                    nxt = v if u == cur else u
                    chain_eids.append(eid)
                    chain_nodes.append(nxt)
                    total_len += seg_len
                    if total_len > max_spur_m:
                        break
                    if nxt in anchors or len(adj[nxt]) != 2:
                        break
                    prev_eid = eid
                    cur = nxt

                if not chain_eids:
                    continue
                end_node = chain_nodes[-1]
                meets_junction = (end_node in anchors) or (len(adj[end_node]) >= 3)
                is_tiny_island = (not meets_junction) and (total_len <= max_isolated_fragment_m)
                if (meets_junction and total_len <= max_spur_m) or is_tiny_island:
                    for eid in chain_eids:
                        u, v, _ = edges[eid]
                        adj[u].discard(eid)
                        adj[v].discard(eid)
                        if eid >= 0:
                            spur_indices.add(eid)
                    pruned_depth[end_node] = max(pruned_depth[end_node], total_len)
                    changed = True

    return spur_indices


def simplify_bike_route_geometry(geometry):
    """Simplify LineString/MultiLineString geometry for map-layer rendering."""
    if not geometry:
        return geometry

    geom_type = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if geom_type == "LineString" and isinstance(coordinates, list):
        return {**geometry, "coordinates": simplify_bike_route_line(coordinates)}
    if geom_type == "MultiLineString" and isinstance(coordinates, list):
        return {**geometry, "coordinates": [simplify_bike_route_line(line) for line in coordinates]}
    return geometry


def bike_route_geometry_paths(geometry):
    """Return GeoJSON LineString coordinate paths from a LineString/MultiLineString geometry."""
    if not geometry:
        return []

    geom_type = geometry.get("type")
    coordinates = geometry.get("coordinates")
    if geom_type == "LineString" and isinstance(coordinates, list):
        return [coordinates]
    if geom_type == "MultiLineString" and isinstance(coordinates, list):
        return coordinates
    return []


def grouped_bike_route_geojson(features):
    grouped_paths = {category: [] for category in BIKE_ROUTE_DISPLAY_CATEGORIES}
    grouped_facilities = {category: set() for category in BIKE_ROUTE_DISPLAY_CATEGORIES}

    for feature in features:
        properties = feature.get("properties", {})
        facility_type = properties.get("FACILITYTYPE") or "Other"
        category = properties.get("route_category") or bike_route_display_category(facility_type)
        if category not in grouped_paths:
            category = "other"
        paths = bike_route_geometry_paths(feature.get("geometry"))
        valid_paths = [path for path in paths if isinstance(path, list) and len(path) >= 2]
        if not valid_paths:
            continue
        grouped_paths[category].extend(valid_paths)
        grouped_facilities[category].add(facility_type)

    grouped_features = []
    for category, metadata in BIKE_ROUTE_DISPLAY_CATEGORIES.items():
        paths = grouped_paths[category]
        if not paths:
            continue
        configured_facilities = metadata["facility_types"]
        facility_types = [
            facility_type
            for facility_type in configured_facilities
            if facility_type in grouped_facilities[category]
        ]
        facility_types.extend(
            sorted(grouped_facilities[category] - set(configured_facilities))
        )
        grouped_features.append({
            "type": "Feature",
            "properties": {
                "route_category": category,
                "display_name": metadata["display_name"],
                "facility_types": facility_types,
                "FACILITYTYPE": metadata["display_name"],
                "name": metadata["display_name"],
            },
            "geometry": {
                "type": "MultiLineString",
                "coordinates": paths,
            },
        })

    return {
        "type": "FeatureCollection",
        "features": grouped_features,
    }


BIKE_ROUTE_ONSTREET_CATEGORIES = {"lanes", "protected", "designated"}
BIKE_ROUTE_EXCLUDED_CITY_PATH_TYPES = {"Sidewalk", "Pedestrian Path", "Plaza Path"}
BIKE_ROUTE_DEDUPE_PATHS_RADIUS_M = 6.0
BIKE_ROUTE_DEDUPE_REGIONAL_PATHS_RADIUS_M = 6.5
BIKE_ROUTE_DEDUPE_PATHS_MIN_ALIGNMENT = 0.72
BIKE_ROUTE_DEDUPE_ONSTREET_RADIUS_M = 25.0
BIKE_ROUTE_DEDUPE_SIDEWALK_RADIUS_M = 6.0
BIKE_ROUTE_DEDUPE_SAMPLE_STEP_M = 10.0
BIKE_ROUTE_DEDUPE_MIN_SUPPRESS_M = 22.0
BIKE_ROUTE_DEDUPE_MIN_KEEP_M = 15.0
BIKE_ROUTE_MIN_LINE_LENGTH_M = 2.0
BIKE_ROUTE_HAIRPIN_DOT_THRESHOLD = -0.985
BIKE_ROUTE_HAIRPIN_MAX_LEG_M = 75.0
BIKE_ROUTE_HAIRPIN_MAX_LATERAL_OFFSET_M = 2.5


def _normalize_bike_route_line(
    line,
    *,
    min_length_m=BIKE_ROUTE_MIN_LINE_LENGTH_M,
    hairpin_dot_threshold=BIKE_ROUTE_HAIRPIN_DOT_THRESHOLD,
    max_hairpin_leg_m=BIKE_ROUTE_HAIRPIN_MAX_LEG_M,
    max_hairpin_lateral_offset_m=BIKE_ROUTE_HAIRPIN_MAX_LATERAL_OFFSET_M,
):
    """Sanitize a raw GIS polyline before deduplication and tile generalization.

    - Drops consecutive duplicate vertices
    - Unwinds 170°+ folded-back hairpin spike vertices whose shorter leg retraces within
      `max_hairpin_lateral_offset_m` (preserving genuine wider trail switchbacks and anchors)
    - Drops degenerate micro-slivers shorter than `min_length_m`
    """
    if not isinstance(line, list) or len(line) < 2:
        return []

    pts = []
    for raw in line:
        if not isinstance(raw, (list, tuple)) or len(raw) < 2:
            continue
        lon, lat = float(raw[0]), float(raw[1])
        if not (math.isfinite(lon) and math.isfinite(lat)):
            continue
        if pts and abs(lon - pts[-1][0]) < 1e-7 and abs(lat - pts[-1][1]) < 1e-7:
            continue
        pts.append([lon, lat])

    if len(pts) < 2:
        return []

    # Iteratively unwind folded-back hairpin spikes (dot <= -0.985, >= 170°, narrow retracement offset)
    if len(pts) >= 3:
        scale_x = 111320.0 * math.cos(math.radians(pts[0][1]))
        i = 1
        while i < len(pts) - 1:
            ax, ay = pts[i - 1]
            bx, by = pts[i]
            cx, cy = pts[i + 1]
            v1x, v1y = (bx - ax) * scale_x, (by - ay) * 110540.0
            v2x, v2y = (cx - bx) * scale_x, (cy - by) * 110540.0
            l1 = math.hypot(v1x, v1y)
            l2 = math.hypot(v2x, v2y)
            if l1 >= 1.0 and l2 >= 1.0 and min(l1, l2) <= max_hairpin_leg_m:
                dot = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
                if dot <= hairpin_dot_threshold:
                    lateral_offset_m = min(l1, l2) * math.sqrt(max(0.0, 1.0 - dot * dot))
                    if lateral_offset_m <= max_hairpin_lateral_offset_m:
                        pts.pop(i)
                        # Remove consecutive duplicate if A and C coincide
                        if (
                            i < len(pts)
                            and abs(pts[i][0] - pts[i - 1][0]) < 1e-7
                            and abs(pts[i][1] - pts[i - 1][1]) < 1e-7
                        ):
                            pts.pop(i)
                        i = max(1, i - 1)
                        continue
            i += 1

    # Handle pure 3-point exact out-and-back retracement [A, B, A] of any length (e.g. doubled loop edge)
    if len(pts) == 3:
        scale_x = 111320.0 * math.cos(math.radians(pts[0][1]))
        ax, ay = pts[0]
        bx, by = pts[1]
        cx, cy = pts[2]
        v1x, v1y = (bx - ax) * scale_x, (by - ay) * 110540.0
        v2x, v2y = (cx - bx) * scale_x, (cy - by) * 110540.0
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        ac = math.hypot((cx - ax) * scale_x, (cy - ay) * 110540.0)
        if l1 >= 1.0 and l2 >= 1.0 and (v1x * v2x + v1y * v2y) / (l1 * l2) <= -0.995 and ac < 1.5:
            pts = [pts[0], pts[1]]

    if len(pts) < 2:
        return []
    if min_length_m > 0.0 and _bike_polyline_length_m(pts) < min_length_m:
        return []
    return pts


def _canonical_bike_line_key(line):
    """Order-invariant canonical coordinate key (6-decimal precision) for exact duplicate detection."""
    fwd = tuple((round(float(p[0]), 6), round(float(p[1]), 6)) for p in line)
    rev = fwd[::-1]
    return fwd if fwd <= rev else rev


def _deduplicate_exact_bike_route_candidates(candidates):
    """Remove exact duplicate LineStrings, preserving the highest-authority/best-tagged feature."""
    category_rank = {
        "featured": 0,
        "protected": 1,
        "paths": 2,
        "lanes": 3,
        "designated": 4,
        "connectors": 5,
    }
    subtype_rank = {
        "paved": 0,
        "sidepath": 1,
        "soft": 2,
        "": 3,
        "crosswalk": 4,
    }

    def _quality_key(item):
        cat = item.get("category", "")
        onstreet_rank = {"protected": 0, "lanes": 1, "designated": 2}.get(cat, 0)
        return (
            0 if item.get("featured_route") else 1,
            onstreet_rank if cat in BIKE_ROUTE_ONSTREET_CATEGORIES else 0,
            int(item.get("eff_priority", 50)),
            0 if item.get("label_name") else 1,
            category_rank.get(cat, 9),
            subtype_rank.get(item.get("path_subtype", ""), 9),
            str(item.get("source_region", "")),
        )

    best_by_key = {}
    order = []
    for item in candidates:
        line = item.get("line") or []
        if len(line) < 2:
            continue
        is_loop = item.get("source_region") == "official_loop"
        key = (is_loop, _canonical_bike_line_key(line))
        existing = best_by_key.get(key)
        if existing is None:
            best_by_key[key] = item
            order.append(key)
        elif _quality_key(item) < _quality_key(existing):
            best_by_key[key] = item
    return [best_by_key[k] for k in order]


class _NamedTrailSpatialGrid:
    """Spatial index of named/featured trails for enriching unnamed higher-priority city segments."""

    def __init__(self, cell_deg=0.00045):
        self.cell_deg = cell_deg
        self.inv_cell = 1.0 / cell_deg
        self.cells = {}

    def add_line(self, line, label_name, featured_spec, step_m=15.0):
        if not line or len(line) < 2 or (not label_name and not featured_spec):
            return
        cos_lat = math.cos(math.radians(float(line[0][1])))
        scale_x = 111320.0 * cos_lat
        inv_cell = self.inv_cell
        cells = self.cells
        entry = (label_name, featured_spec)
        for a, b in zip(line, line[1:]):
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            dist = math.hypot((bx - ax) * scale_x, (by - ay) * 111320.0)
            steps = max(1, int(math.ceil(dist / step_m)))
            for k in range(steps + 1):
                t = k / steps
                x = ax + (bx - ax) * t
                y = ay + (by - ay) * t
                key = (int(math.floor(x * inv_cell)), int(math.floor(y * inv_cell)))
                bucket = cells.get(key)
                if bucket is None:
                    cells[key] = [(x, y, entry)]
                else:
                    bucket.append((x, y, entry))

    def lookup_line(self, line, radius_m=8.0):
        if not self.cells or not line or len(line) < 2:
            return None, None
        cos_lat = math.cos(math.radians(float(line[0][1])))
        scale_x = 111320.0 * cos_lat
        r_lat = radius_m / 111320.0
        r_lon = radius_m / scale_x if scale_x > 0 else r_lat
        r2 = radius_m * radius_m
        inv_cell = self.inv_cell
        cells = self.cells

        # Probe interior points along the polyline (avoiding endpoints that merely touch a T-junction)
        n = len(line)
        if n == 2:
            sample_pts = [((float(line[0][0]) + float(line[1][0])) * 0.5, (float(line[0][1]) + float(line[1][1])) * 0.5)]
        else:
            sample_indices = sorted({max(1, n // 4), n // 2, min(n - 2, (3 * n) // 4)})
            sample_pts = [(float(line[idx][0]), float(line[idx][1])) for idx in sample_indices]

        featured_hits = {}
        label_hits = {}
        for lon, lat in sample_pts:
            cx0 = int(math.floor((lon - r_lon) * inv_cell))
            cx1 = int(math.floor((lon + r_lon) * inv_cell))
            cy0 = int(math.floor((lat - r_lat) * inv_cell))
            cy1 = int(math.floor((lat + r_lat) * inv_cell))
            pt_feat = None
            pt_feat_d2 = r2 + 1.0
            pt_lbl = None
            pt_lbl_d2 = r2 + 1.0
            for cx in range(cx0, cx1 + 1):
                for cy in range(cy0, cy1 + 1):
                    pts = cells.get((cx, cy))
                    if not pts:
                        continue
                    for px, py, (lbl, feat_spec) in pts:
                        dx = (px - lon) * scale_x
                        dy = (py - lat) * 111320.0
                        d2 = dx * dx + dy * dy
                        if d2 <= r2:
                            if feat_spec is not None and d2 < pt_feat_d2:
                                pt_feat = feat_spec
                                pt_feat_d2 = d2
                            if lbl and d2 < pt_lbl_d2:
                                pt_lbl = lbl
                                pt_lbl_d2 = d2
            if pt_feat is not None:
                slug = pt_feat["slug"]
                cnt, min_d2, spec = featured_hits.get(slug, (0, pt_feat_d2, pt_feat))
                featured_hits[slug] = (cnt + 1, min(min_d2, pt_feat_d2), spec)
            if pt_lbl:
                cnt, min_d2 = label_hits.get(pt_lbl, (0, pt_lbl_d2))
                label_hits[pt_lbl] = (cnt + 1, min(min_d2, pt_lbl_d2))

        min_required = (len(sample_pts) + 1) // 2
        best_featured = None
        if featured_hits:
            best_slug = max(featured_hits.keys(), key=lambda s: (featured_hits[s][0], -featured_hits[s][1]))
            if featured_hits[best_slug][0] >= min_required:
                best_featured = featured_hits[best_slug][2]
        if best_featured is not None:
            return best_featured["label"], best_featured

        best_label = None
        if label_hits:
            best_lbl = max(label_hits.keys(), key=lambda l: (label_hits[l][0], -label_hits[l][1]))
            if label_hits[best_lbl][0] >= min_required:
                best_label = best_lbl
        return best_label, None


class _RustOsmForbiddenAdapter:
    def __init__(self, rust_idx):
        self._idx = rust_idx
        self.forbidden_segs = rust_idx.has_forbidden_segs()

    def is_line_on_forbidden_highway(self, coords, **kwargs):
        return self._idx.is_line_on_forbidden_highway(coords, **kwargs)

    def filter_lines(self, lines):
        return self._idx.filter_forbidden_lines(lines)


class _RustOsmBikeRouteAdapter:
    def __init__(self, rust_idx):
        self._idx = rust_idx
        self.segs = rust_idx.has_bike_routes()

    def match(self, lat, lon, max_dist_m=30.0):
        res = self._idx.match_bike_route(lat, lon, max_dist_m)
        if res is None:
            return None
        net, name, rank = res
        return {"network": net, "name": name, "rank": int(rank)}


class _RustOsmNamedPathAdapter:
    def __init__(self, rust_idx):
        self._idx = rust_idx
        self.segs = rust_idx.has_named_paths()

    def match_line(self, coords, max_dist_m=12.0, min_alignment=0.7):
        raw_name = self._idx.match_named_path(coords, max_dist_m, min_alignment)
        if not raw_name:
            return ""
        return _format_bike_route_label(raw_name)


def _create_osm_display_indices(osm_files):
    """Build all 3 OSM display spatial indices in one Rust pass when available, else Python fallback."""
    if (
        use_rust_routing()
        and _rust_routing is not None
        and hasattr(_rust_routing, "RustOsmDisplayIndex")
    ):
        existing = [p for p in (osm_files or ()) if p and os.path.isfile(p)]
        rust_idx = _rust_routing.RustOsmDisplayIndex.from_files(existing)
        return (
            _RustOsmForbiddenAdapter(rust_idx),
            _RustOsmBikeRouteAdapter(rust_idx),
            _RustOsmNamedPathAdapter(rust_idx),
        )
    return (
        _OsmForbiddenHighwaySpatialIndex(osm_files),
        _OsmBikeRouteSpatialIndex(osm_files),
        _OsmNamedPathSpatialIndex(osm_files),
    )


class _BikeRouteSpatialGrid:
    """Lightweight uniform lat/lon grid with segment projection for priority-aware polyline deduplication."""

    def __init__(self, cell_deg=0.00035):
        self.cell_deg = cell_deg
        self._rust = (
            _rust_routing.RustBikeRouteSpatialGrid(float(cell_deg))
            if (
                use_rust_routing()
                and _rust_routing is not None
                and hasattr(_rust_routing, "RustBikeRouteSpatialGrid")
            )
            else None
        )
        self.inv_cell = 1.0 / cell_deg
        self._cells = {}
        self.max_seg_len_m = 0.0

    @property
    def cells(self):
        if self._rust is not None:
            return not self._rust.is_empty()
        return self._cells

    def add_line(self, line, step_m=15.0):
        if not line or len(line) < 2:
            return
        if self._rust is not None:
            self._rust.add_line(line, float(step_m))
            return
        cos_lat = math.cos(math.radians(float(line[0][1])))
        scale_x = 111320.0 * cos_lat
        inv_cell = self.inv_cell
        cells = self._cells
        for a, b in zip(line, line[1:]):
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            dx_m = (bx - ax) * scale_x
            dy_m = (by - ay) * 111320.0
            dist = math.hypot(dx_m, dy_m)
            if dist <= 1e-6:
                continue
            tx, ty = dx_m / dist, dy_m / dist
            steps = max(1, int(math.ceil(dist / step_m)))
            sub_len = dist / steps
            if sub_len > self.max_seg_len_m:
                self.max_seg_len_m = sub_len
            for k in range(steps):
                t0 = k / steps
                t1 = (k + 1) / steps
                x0 = ax + (bx - ax) * t0
                y0 = ay + (by - ay) * t0
                x1 = ax + (bx - ax) * t1
                y1 = ay + (by - ay) * t1
                mx = 0.5 * (x0 + x1)
                my = 0.5 * (y0 + y1)
                key = (int(math.floor(mx * inv_cell)), int(math.floor(my * inv_cell)))
                entry = (x0, y0, tx, ty, sub_len)
                bucket = cells.get(key)
                if bucket is None:
                    cells[key] = [entry]
                else:
                    bucket.append(entry)

    def has_point_within(
        self,
        lon,
        lat,
        radius_m,
        cos_lat,
        tx=None,
        ty=None,
        min_alignment=0.0,
        end_slack_m=None,
    ):
        if self._rust is not None:
            return self._rust.has_point_within(
                float(lon),
                float(lat),
                float(radius_m),
                float(cos_lat),
                float(tx) if tx is not None else None,
                float(ty) if ty is not None else None,
                float(min_alignment),
                float(end_slack_m) if end_slack_m is not None else None,
            )
        if not self._cells:
            return False
        scale_x = 111320.0 * cos_lat
        slack = float(radius_m) if end_slack_m is None else float(end_slack_m)
        search_r = radius_m + 0.5 * max(self.max_seg_len_m, 15.0) + max(slack, 2.0)
        r_lat = search_r / 111320.0
        r_lon = search_r / scale_x if scale_x > 0 else r_lat
        inv_cell = self.inv_cell
        cx0 = int(math.floor((lon - r_lon) * inv_cell))
        cx1 = int(math.floor((lon + r_lon) * inv_cell))
        cy0 = int(math.floor((lat - r_lat) * inv_cell))
        cy1 = int(math.floor((lat + r_lat) * inv_cell))
        check_align = min_alignment > 0.0 and tx is not None and ty is not None
        cells = self._cells
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                segs = cells.get((cx, cy))
                if not segs:
                    continue
                for x0, y0, ptx, pty, seg_len in segs:
                    if check_align and abs(tx * ptx + ty * pty) < min_alignment:
                        continue
                    vx = (lon - x0) * scale_x
                    vy = (lat - y0) * 111320.0
                    perp = abs(vx * (-pty) + vy * ptx)
                    if perp > radius_m:
                        continue
                    along = vx * ptx + vy * pty
                    if -slack <= along <= seg_len + slack:
                        return True
        return False


def _clip_line_against_grid(
    line,
    grid,
    radius_m,
    sample_step_m=BIKE_ROUTE_DEDUPE_SAMPLE_STEP_M,
    min_suppress_m=BIKE_ROUTE_DEDUPE_MIN_SUPPRESS_M,
    min_keep_m=BIKE_ROUTE_DEDUPE_MIN_KEEP_M,
    min_alignment=0.0,
    end_slack_m=2.5,
):
    """Clip portions of `line` covered within `radius_m` by higher-priority `grid`.

    When `min_alignment > 0`, only segments roughly parallel (`|dot(t1, t2)| >= min_alignment`)
    to the higher-priority geometry are treated as duplicates, preserving switchback curves,
    angled approaches, and T-junctions. Tight `end_slack_m` prevents opening gaps across
    jurisdiction seams when a higher-authority trail ends and a lower-authority trail continues.
    """
    if not line or len(line) < 2 or not grid.cells:
        return [line] if line and len(line) >= 2 else []
    rust_grid = getattr(grid, "_rust", None)
    if rust_grid is not None:
        return rust_grid.clip_line(
            line,
            float(radius_m),
            float(sample_step_m),
            float(min_suppress_m),
            float(min_keep_m),
            float(min_alignment),
            float(end_slack_m),
        )

    cos_lat = math.cos(math.radians(float(line[0][1])))
    scale_x = 111320.0 * cos_lat

    sub_pts = [[float(line[0][0]), float(line[0][1])]]
    seg_lens = []
    seg_dirs = []
    for a, b in zip(line, line[1:]):
        ax, ay = float(a[0]), float(a[1])
        bx, by = float(b[0]), float(b[1])
        dx_m = (bx - ax) * scale_x
        dy_m = (by - ay) * 111320.0
        dist = math.hypot(dx_m, dy_m)
        tx, ty = (dx_m / dist, dy_m / dist) if dist > 1e-6 else (0.0, 0.0)
        n = max(1, int(math.ceil(dist / sample_step_m)))
        step_len = dist / n
        for k in range(1, n + 1):
            t = k / n
            sub_pts.append([ax + (bx - ax) * t, ay + (by - ay) * t])
            seg_lens.append(step_len)
            seg_dirs.append((tx, ty))

    covered = [
        grid.has_point_within(
            0.5 * (a[0] + b[0]),
            0.5 * (a[1] + b[1]),
            radius_m,
            cos_lat,
            tx=d[0],
            ty=d[1],
            min_alignment=min_alignment,
            end_slack_m=end_slack_m,
        )
        for a, b, d in zip(sub_pts, sub_pts[1:], seg_dirs)
    ]
    if all(covered):
        return []
    if not any(covered):
        return [line]

    keep = [not c for c in covered]
    idx = 0
    n_seg = len(covered)
    while idx < n_seg:
        if covered[idx]:
            end_idx = idx
            run_len = 0.0
            while end_idx < n_seg and covered[end_idx]:
                run_len += seg_lens[end_idx]
                end_idx += 1
            if run_len < min_suppress_m:
                for k in range(idx, end_idx):
                    keep[k] = True
            idx = end_idx
        else:
            idx += 1

    runs = []
    cur = []
    cur_len = 0.0
    for seg_i, is_kept in enumerate(keep):
        a, b = sub_pts[seg_i], sub_pts[seg_i + 1]
        if is_kept:
            if not cur:
                cur = [a, b]
                cur_len = seg_lens[seg_i]
            else:
                cur.append(b)
                cur_len += seg_lens[seg_i]
        else:
            if cur:
                if cur_len >= min_keep_m:
                    runs.append(cur)
                cur = []
                cur_len = 0.0
    if cur and cur_len >= min_keep_m:
        runs.append(cur)
    return runs


def _harmonize_seam_bridge_subtypes(items, max_bridge_len_m=250.0, snap_m=7.5):
    """Prevent barber-pole style flicker when a short lower-authority regional path segment
    bridges a gap between two higher-authority path segments of the same path_subtype."""
    path_idxs = [i for i, it in enumerate(items) if it.get("category") == "paths" and len(it.get("line") or []) >= 2]
    if len(path_idxs) < 3:
        return items

    inv = 1.0 / 0.00025
    ep_grid = {}
    for idx in path_idxs:
        line = items[idx]["line"]
        for pt in (line[0], line[-1]):
            lon, lat = float(pt[0]), float(pt[1])
            key = (int(math.floor(lon * inv)), int(math.floor(lat * inv)))
            ep_grid.setdefault(key, []).append((lon, lat, idx))

    subtype_to_fac = {
        "sidepath": "Sidepath",
        "paved": "Multi-Use Path",
        "soft": "Soft Surface Trail",
    }

    for idx in path_idxs:
        item = items[idx]
        prio = int(item.get("eff_priority", 50))
        cur_sub = item.get("path_subtype") or ""
        if not cur_sub:
            continue
        is_city_unlabeled_paved = (
            prio <= 10
            and cur_sub == "paved"
            and not str(item.get("label_name") or "").strip()
            and not str(item.get("featured_route") or "").strip()
            and float(item.get("width_ft") or 0.0) <= 0.0
        )
        if prio <= 10 and not is_city_unlabeled_paved:
            continue
        line = item["line"]
        if _bike_polyline_length_m(line) > (200.0 if is_city_unlabeled_paved else max_bridge_len_m):
            continue

        end_subtypes = []
        has_same_subtype_neighbor = False
        for pt in (line[0], line[-1]):
            lon, lat = float(pt[0]), float(pt[1])
            scale_x = 111320.0 * math.cos(math.radians(lat))
            r2 = snap_m * snap_m
            cx, cy = int(math.floor(lon * inv)), int(math.floor(lat * inv))
            best = None
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for px, py, o_idx in ep_grid.get((cx + dx, cy + dy), ()):
                        if o_idx == idx:
                            continue
                        o_item = items[o_idx]
                        o_prio = int(o_item.get("eff_priority", 50))
                        if is_city_unlabeled_paved:
                            if o_prio > prio:
                                continue
                        elif o_prio >= prio:
                            continue
                        d2 = ((px - lon) * scale_x) ** 2 + ((py - lat) * 110540.0) ** 2
                        if d2 <= r2:
                            o_sub = o_item.get("path_subtype") or ""
                            if is_city_unlabeled_paved and o_sub == cur_sub:
                                has_same_subtype_neighbor = True
                            rank = (o_prio, d2)
                            if best is None or rank < best[0]:
                                best = (rank, o_sub)
            end_subtypes.append(best[1] if best is not None else None)

        if is_city_unlabeled_paved:
            if not has_same_subtype_neighbor and end_subtypes[0] == "sidepath" and end_subtypes[1] == "sidepath":
                item["path_subtype"] = "sidepath"
                item["facility_type"] = subtype_to_fac["sidepath"]
        elif end_subtypes[0] and end_subtypes[0] == end_subtypes[1] and end_subtypes[0] != cur_sub:
            target_sub = end_subtypes[0]
            item["path_subtype"] = target_sub
            if target_sub in subtype_to_fac:
                item["facility_type"] = subtype_to_fac[target_sub]
    return items


def _deduplicate_bike_route_candidates(
    candidates,
    city_sidewalk_grid,
    city_onstreet_connector_grid=None,
):
    """Suppress lower-priority overlapping GIS segments while preserving unique coverage and curves."""
    candidates = _deduplicate_exact_bike_route_candidates(candidates)
    onstreet_grid = _BikeRouteSpatialGrid()
    paths_grid = _BikeRouteSpatialGrid()
    kept = []

    path_candidates = []
    onstreet_candidates = []
    other_candidates = []
    for item in candidates:
        category = item["category"]
        if category == "paths":
            path_candidates.append(item)
        elif category in BIKE_ROUTE_ONSTREET_CATEGORIES:
            onstreet_candidates.append(item)
        else:
            other_candidates.append(item)

    # 1. Deduplicate off-street paths by agency priority tiers
    path_tiers = sorted({item["eff_priority"] for item in path_candidates})
    for tier in path_tiers:
        tier_items = [item for item in path_candidates if item["eff_priority"] == tier]
        tier_kept_paths = []
        for item in tier_items:
            line = item["line"]
            eff_priority = item["eff_priority"]
            path_dedupe_radius = (
                BIKE_ROUTE_DEDUPE_REGIONAL_PATHS_RADIUS_M
                if eff_priority >= 30
                else BIKE_ROUTE_DEDUPE_PATHS_RADIUS_M
            )
            surviving = (
                _clip_line_against_grid(
                    line,
                    paths_grid,
                    path_dedupe_radius,
                    min_alignment=BIKE_ROUTE_DEDUPE_PATHS_MIN_ALIGNMENT,
                )
                if paths_grid.cells
                else [line]
            )
            if eff_priority > 10 and surviving and city_sidewalk_grid.cells:
                filtered = []
                for seg in surviving:
                    filtered.extend(
                        _clip_line_against_grid(
                            seg,
                            city_sidewalk_grid,
                            BIKE_ROUTE_DEDUPE_SIDEWALK_RADIUS_M,
                            min_alignment=BIKE_ROUTE_DEDUPE_PATHS_MIN_ALIGNMENT,
                        )
                    )
                surviving = filtered
            for seg in surviving:
                norm_seg = _normalize_bike_route_line(seg)
                if not norm_seg:
                    continue
                kept.append({**item, "line": norm_seg})
                tier_kept_paths.append(norm_seg)
        for seg in tier_kept_paths:
            paths_grid.add_line(seg)

    # 2. Deduplicate on-street routes respecting facility hierarchy (protected > lanes > designated)
    #    before agency priority so a city Low_Stress_Network 'designated' route never erases
    #    dedicated 'protected' or 'lanes' infrastructure (e.g. DRCOG/city bike lanes).
    #    Within the same city inventory (eff_priority <= 10), use a tight 4.5 m radius between
    #    distinct on-street tiers so a curb/median-separated contraflow or one-sided bike lane
    #    on one side of a street (e.g. 13th St in Boulder) does not erase the opposing-side
    #    Designated Bike Route across the median.
    onstreet_cat_rank = {
        "protected": 0,
        "lanes": 1,
        "designated": 2,
    }
    onstreet_tiers = sorted({
        (onstreet_cat_rank.get(item["category"], 2), item["eff_priority"])
        for item in onstreet_candidates
    })
    onstreet_grid_by_source = {}
    for cat_rank, tier in onstreet_tiers:
        tier_items = [
            item
            for item in onstreet_candidates
            if onstreet_cat_rank.get(item["category"], 2) == cat_rank and item["eff_priority"] == tier
        ]
        tier_kept_onstreet = []
        for item in tier_items:
            line = item["line"]
            src = item.get("source_region", "")
            if cat_rank == 2 and tier <= 10 and src:
                # Clip against OTHER agencies at full 25 m radius, and against SAME city at tight 4.5 m radius
                surviving = [line]
                for other_src, other_grid in onstreet_grid_by_source.items():
                    if not other_grid.cells or not surviving:
                        continue
                    rad = 4.5 if other_src == src else BIKE_ROUTE_DEDUPE_ONSTREET_RADIUS_M
                    next_surv = []
                    for seg in surviving:
                        next_surv.extend(
                            _clip_line_against_grid(
                                seg,
                                other_grid,
                                rad,
                                min_alignment=BIKE_ROUTE_DEDUPE_PATHS_MIN_ALIGNMENT,
                            )
                        )
                    surviving = next_surv
            else:
                surviving = (
                    _clip_line_against_grid(
                        line,
                        onstreet_grid,
                        BIKE_ROUTE_DEDUPE_ONSTREET_RADIUS_M,
                        min_alignment=BIKE_ROUTE_DEDUPE_PATHS_MIN_ALIGNMENT,
                    )
                    if onstreet_grid.cells
                    else [line]
                )
            # Suppress lower-priority county/regional on-street lanes where City GIS explicitly
            # marks the intersection approach as a Connector (e.g. University Ave approaching 6th St).
            if (
                cat_rank == 1
                and tier > 10
                and surviving
                and city_onstreet_connector_grid is not None
                and city_onstreet_connector_grid.cells
            ):
                filtered = []
                for seg in surviving:
                    filtered.extend(
                        _clip_line_against_grid(
                            seg,
                            city_onstreet_connector_grid,
                            BIKE_ROUTE_DEDUPE_ONSTREET_RADIUS_M,
                            min_alignment=BIKE_ROUTE_DEDUPE_PATHS_MIN_ALIGNMENT,
                        )
                    )
                surviving = filtered
            for seg in surviving:
                norm_seg = _normalize_bike_route_line(seg)
                if not norm_seg:
                    continue
                kept.append({**item, "line": norm_seg})
                tier_kept_onstreet.append((src, norm_seg))
        for src, seg in tier_kept_onstreet:
            onstreet_grid.add_line(seg)
            src_grid = onstreet_grid_by_source.setdefault(src, _BikeRouteSpatialGrid())
            src_grid.add_line(seg)

    # 3. Preserve non-deduped categories (connectors, featured loops)
    for item in other_candidates:
        norm_seg = _normalize_bike_route_line(item["line"])
        if norm_seg:
            kept.append({**item, "line": norm_seg})

    return _harmonize_seam_bridge_subtypes(_deduplicate_exact_bike_route_candidates(kept))


def _clean_bike_route_name(*candidates, fallback="Unnamed Route"):
    for raw in candidates:
        if raw is None:
            continue
        text = " ".join(str(raw).strip().split())
        if not _is_junk_bike_route_name(text):
            return text
    return fallback


def _load_official_loop_candidates(config):
    """Load curated official municipal loop GeoJSON overlays (e.g. Boulder B-180 & B-360)."""
    bbox = config.get("bbox")
    loop_candidates = []
    backend_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(backend_dir)
    for slug, backend_rel, frontend_rel in OFFICIAL_LOOP_GEOJSON_SPECS:
        spec = BIKE_ROUTE_FEATURED_BY_SLUG.get(slug)
        if not spec:
            continue
        path = None
        for candidate_path in (
            os.path.join(backend_dir, backend_rel),
            os.path.join(repo_root, "frontend", frontend_rel),
        ):
            if os.path.exists(candidate_path):
                path = candidate_path
                break
        if not path:
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            for feat in data.get("features", []):
                geom = feat.get("geometry")
                for line in bike_route_geometry_paths(geom):
                    if not isinstance(line, list) or len(line) < 2:
                        continue
                    if bbox and len(bbox) == 4:
                        south, west, north, east = bbox
                        if not any(
                            len(pt) >= 2 and west <= float(pt[0]) <= east and south <= float(pt[1]) <= north
                            for pt in line
                        ):
                            continue
                    norm_loop_line = _normalize_bike_route_line(
                        [[float(pt[0]), float(pt[1])] for pt in line if len(pt) >= 2]
                    )
                    if not norm_loop_line:
                        continue
                    loop_candidates.append({
                        "eff_priority": 5,
                        "category": "featured",
                        "facility_type": "Official Loop",
                        "path_subtype": "",
                        "name": spec["label"],
                        "label_name": spec["label"],
                        "featured_route": spec["slug"],
                        "featured_tier": spec["tier"],
                        "featured_color": spec["color"],
                        "source_region": "official_loop",
                        "line": norm_loop_line,
                    })
        except Exception as exc:
            print(f"Error loading official loop {slug} ({os.path.basename(path)}): {exc}")
    return loop_candidates


def build_bike_routes_geojson(
    region_id=UNIFIED_GRAPH_ID,
    simplify=True,
    store=True,
    include_official_loops=True,
):
    """Load, priority-deduplicate, and enrich official bike routes data into a display FeatureCollection."""
    layer_type = "grouped display" if simplify else "full-detail"
    print(f"Compiling {layer_type} official bike routes GeoJSON for {region_id}...")

    config = get_region_config(region_id)
    candidates = []
    city_sidewalk_grid = _BikeRouteSpatialGrid()
    city_onstreet_connector_grid = _BikeRouteSpatialGrid()
    named_trail_grid = _NamedTrailSpatialGrid()

    # 1. Process bike stress data (on-street network + official enhanced crossings & connectors)
    allowed_stress_types = {
        "Designated Bike Route",
        "On-Street Bike Lane",
        "Protected Bike Lane",
        "Separated Bike Lane",
        "Contra Flow Bike Lane",
        "Bikeable Shoulder"
    }
    enhanced_crossing_stress_types = {
        "Crossing Enhanced - Type A",
        "Crossing Enhanced - Type B",
        "Crossing Enhanced - Type C",
        "Crossing Enhanced - Type D",
        "Crossing Enhanced - Type E",
    }
    connector_stress_types = {
        "Connector",
        "Connector - On Street",
    }
    for stress_file in iter_configured_source_files(config, "stress_cache_file", "stress_cache_files"):
        if not os.path.exists(stress_file):
            continue
        try:
            with open(stress_file, "r") as f:
                stress_data = json.load(f)
            for feat in stress_data.get("features", []):
                props = feat.get("properties") or {}
                fac_type = props.get("FACILITYTYPE")
                is_enhanced_crossing = fac_type in enhanced_crossing_stress_types
                is_connector_stress = fac_type in connector_stress_types
                if not is_enhanced_crossing and not is_connector_stress and fac_type not in allowed_stress_types:
                    continue
                geom = feat.get("geometry")
                if not geom or geom.get("type") not in ["LineString", "MultiLineString"]:
                    continue
                priority = int(props.get("SOURCE_PRIORITY") or 20)
                source_region = str(props.get("SOURCE_REGION") or "").strip().lower()
                if is_enhanced_crossing:
                    category = "connectors"
                    path_subtype = "enhanced_crossing"
                elif is_connector_stress:
                    category = "connectors"
                    path_subtype = "connector"
                else:
                    category = bike_route_display_category(fac_type)
                    path_subtype = ""

                # Prefer clean single road-centerline bike lanes (Boulder city GIS = 10, DRCOG BFI = 12)
                # over Broomfield's incomplete curb-edge Bike_Lanes (20), while letting Broomfield fill
                # any roads DRCOG doesn't cover.
                if category == "lanes":
                    if source_region == "drcog":
                        eff_priority = 12
                    elif source_region == "broomfield":
                        eff_priority = 20
                    elif source_region == "boulder_county":
                        eff_priority = 25
                    else:
                        eff_priority = priority
                else:
                    eff_priority = priority

                name = _clean_bike_route_name(
                    props.get("STREETNAME"),
                    props.get("NAME"),
                    fallback=fac_type if (is_enhanced_crossing or is_connector_stress) else "Unnamed Street",
                )
                label_name = "" if (is_enhanced_crossing or is_connector_stress) else _format_bike_route_label(name)
                width_ft = _parse_bike_width_ft(props.get("WIDTH_FT"))
                for line in bike_route_geometry_paths(geom):
                    norm_line = _normalize_bike_route_line(line)
                    if norm_line:
                        if priority <= 10 and is_connector_stress:
                            city_onstreet_connector_grid.add_line(norm_line)
                        candidates.append({
                            "eff_priority": eff_priority,
                            "category": category,
                            "facility_type": fac_type,
                            "path_subtype": path_subtype,
                            "name": name,
                            "label_name": label_name,
                            "featured_route": "",
                            "featured_tier": "",
                            "featured_color": "",
                            "width_ft": width_ft,
                            "source_region": source_region,
                            "line": norm_line,
                        })
        except Exception as e:
            print(f"Error compiling stress routes for {region_id} ({os.path.basename(stress_file)}): {e}")

    # 2. Process off-street data (plus true pedestrian sidewalk mask and high-zoom crosswalk connectors)
    allowed_offstreet_types = {
        "Multi-Use Path",
        "Bike Park Path",
        "Soft Surface Trail",
        "On-Street Bike Lane",
    }
    for offstreet_file in iter_configured_source_files(config, "offstreet_cache_file", "offstreet_cache_files"):
        if not os.path.exists(offstreet_file):
            continue
        try:
            with open(offstreet_file, "r") as f:
                offstreet_data = json.load(f)
            for feat in offstreet_data.get("features", []):
                props = feat.get("properties") or {}
                fac_type = props.get("FACILITYTYPE")
                geom = feat.get("geometry")
                if not geom or geom.get("type") not in ["LineString", "MultiLineString"]:
                    continue
                priority = int(props.get("SOURCE_PRIORITY") or 20)
                source_region = str(props.get("SOURCE_REGION") or "").strip().lower()
                source_trail_type = str(props.get("SOURCE_TRAIL_TYPE") or "").strip().lower()
                source_bat_type = str(props.get("SOURCE_BAT_TRAILTYPE") or "").strip().lower()
                source_class = str(props.get("SOURCE_CLASS") or "").strip().lower()

                # Broomfield's Detached Sidewalk features have BAT_TRAILTYPE="Trail" & BAT_BIKE="Yes"
                # (including Broomfield Trail, Lake Link Trail, North Community Trail, etc.), and a few
                # official 8-ft featured-route links are tagged Attached Sidewalk.
                # Keep them as Sidepath routes instead of masking them out as pedestrian sidewalks.
                raw_sidewalk_name = (
                    _clean_bike_route_name(props.get("NAME"), props.get("STREETNAME"), fallback="")
                    if fac_type == "Sidewalk"
                    else ""
                )
                is_city_sidepath = (
                    fac_type == "Sidewalk"
                    and (
                        source_trail_type == "detached sidewalk"
                        or source_bat_type == "trail"
                        or bool(match_featured_bike_route(raw_sidewalk_name))
                    )
                )
                is_crosswalk_connector = (
                    fac_type == "Pedestrian Path"
                    and source_trail_type == "cross-walk"
                )

                if priority <= 10 and fac_type in BIKE_ROUTE_EXCLUDED_CITY_PATH_TYPES and not is_city_sidepath and not is_crosswalk_connector:
                    for line in bike_route_geometry_paths(geom):
                        if isinstance(line, list) and len(line) >= 2:
                            city_sidewalk_grid.add_line(line)
                    continue

                if not is_city_sidepath and not is_crosswalk_connector and fac_type not in allowed_offstreet_types:
                    continue

                if is_crosswalk_connector:
                    category = "connectors"
                    eff_fac_type = "Trail Crosswalk"
                    path_subtype = "crosswalk"
                    eff_priority = priority
                elif is_city_sidepath:
                    category = "paths"
                    eff_fac_type = "Sidepath"
                    path_subtype = "sidepath"
                    eff_priority = priority
                else:
                    source_layer = str(props.get("SOURCE_LAYER") or "").strip()
                    source_surface = str(props.get("SOURCE_SURFACE_TYPE") or "").strip().lower()
                    soft_surface_tokens = (
                        "crusher",
                        "natural",
                        "dirt",
                        "gravel",
                        "road base",
                        "aggregate",
                        "wood",
                        "unpaved",
                        "soil",
                        "native",
                    )
                    if (
                        fac_type == "Multi-Use Path"
                        and source_surface
                        and any(tok in source_surface for tok in soft_surface_tokens)
                    ):
                        eff_fac_type = "Soft Surface Trail"
                    else:
                        eff_fac_type = fac_type
                    category = bike_route_display_category(eff_fac_type)
                    if category == "paths":
                        if eff_fac_type == "Soft Surface Trail":
                            path_subtype = "soft"
                        elif source_class == "sidepath":
                            path_subtype = "sidepath"
                        else:
                            path_subtype = "paved"
                    else:
                        path_subtype = ""

                    if category != "paths":
                        if source_region == "broomfield":
                            eff_priority = 22
                        elif priority <= 10:
                            # Dedicated city Bike_Lanes (10) take precedence over duplicated
                            # bike lanes inside city Trails layers (15).
                            eff_priority = 15
                        else:
                            eff_priority = priority
                    else:
                        # Clear agency authority hierarchy: local city (10) > county surveyed trails (18)
                        # > county BikeLinksWeb (22) > DRCOG (30) > COTREX (40)
                        if source_region == "cotrex":
                            eff_priority = max(priority, 40)
                        elif source_region == "boulder_county" and source_layer in (
                            "PW_Multimodal_Trails",
                            "POS_RegionalTrails",
                            "POS_Trails",
                        ):
                            eff_priority = 18
                        elif source_region == "boulder_county" and source_layer == "BikeLinksWeb":
                            eff_priority = 22
                        else:
                            eff_priority = priority

                name = _clean_bike_route_name(props.get("NAME"), props.get("STREETNAME"), fallback="Unnamed Path")
                label_name = _format_bike_route_label(name)
                if category == "paths" and path_subtype == "paved" and "sidewalk" in name.lower():
                    # City GIS occasionally classifies wide park/corridor sidewalks as Multi-Use Path
                    # (e.g. "Central Park 13th St Sidewalk"). Render them as sidepaths so street-level
                    # cycleways remain visually primary.
                    path_subtype = "sidepath"
                featured = match_featured_bike_route(name) if category == "paths" else None
                width_ft = _parse_bike_width_ft(props.get("WIDTH_FT"))

                for line in bike_route_geometry_paths(geom):
                    norm_line = _normalize_bike_route_line(line)
                    if norm_line:
                        if category == "paths" and (label_name or featured):
                            named_trail_grid.add_line(norm_line, label_name, featured)
                        candidates.append({
                            "eff_priority": eff_priority,
                            "category": category,
                            "facility_type": eff_fac_type,
                            "path_subtype": path_subtype,
                            "name": name,
                            "label_name": featured["label"] if featured else label_name,
                            "featured_route": featured["slug"] if featured else "",
                            "featured_tier": featured["tier"] if featured else "",
                            "featured_color": featured["color"] if featured else "",
                            "width_ft": width_ft,
                            "source_region": source_region,
                            "line": norm_line,
                        })
        except Exception as e:
            print(f"Error compiling off-street routes for {region_id} ({os.path.basename(offstreet_file)}): {e}")

    osm_route_files = list(iter_configured_source_files(config, "osm_cache_file", "osm_cache_files"))
    osm_forbidden_highway_index, osm_route_index, osm_named_path_index = _create_osm_display_indices(osm_route_files)
    if osm_forbidden_highway_index.forbidden_segs:
        filtered_candidates = []
        suppressed_highway_count = 0
        if hasattr(osm_forbidden_highway_index, "filter_lines"):
            onstreet_idxs = [
                i for i, item in enumerate(candidates)
                if item["category"] in BIKE_ROUTE_ONSTREET_CATEGORIES
            ]
            flags = osm_forbidden_highway_index.filter_lines(
                [candidates[i]["line"] for i in onstreet_idxs]
            )
            suppressed_set = {idx for idx, is_forb in zip(onstreet_idxs, flags) if is_forb}
            suppressed_highway_count = len(suppressed_set)
            filtered_candidates = [
                item for i, item in enumerate(candidates) if i not in suppressed_set
            ]
        else:
            for item in candidates:
                if (
                    item["category"] in BIKE_ROUTE_ONSTREET_CATEGORIES
                    and osm_forbidden_highway_index.is_line_on_forbidden_highway(item["line"])
                ):
                    suppressed_highway_count += 1
                    continue
                filtered_candidates.append(item)
        if suppressed_highway_count:
            print(
                f"Filtered {suppressed_highway_count} on-street GIS bike segments overlapping "
                f"motorways, toll roads, or bicycle=no expressways for {region_id}."
            )
        candidates = filtered_candidates

    deduped = _deduplicate_bike_route_candidates(
        candidates,
        city_sidewalk_grid,
        city_onstreet_connector_grid=city_onstreet_connector_grid,
    )

    # Enrich unnamed/generic surviving paths with overlapping DRCOG/County trail names & featured status,
    # and also promote locally-aliased segments (e.g. POS_Trails "Boulder Canyon") that co-run with
    # a featured signature corridor (e.g. DRCOG "BOULDER CREEK PATH").
    if named_trail_grid.cells:
        for item in deduped:
            if item["category"] != "paths":
                continue
            has_label = bool(item["label_name"])
            has_featured = bool(item["featured_route"])
            if has_label and has_featured:
                continue
            enriched_label, enriched_featured = named_trail_grid.lookup_line(item["line"])
            if enriched_featured and not has_featured:
                item["featured_route"] = enriched_featured["slug"]
                item["featured_tier"] = enriched_featured["tier"]
                item["featured_color"] = enriched_featured["color"]
                item["label_name"] = enriched_featured["label"]
                item["name"] = enriched_featured["label"]
            elif enriched_label and not has_label:
                item["label_name"] = enriched_label
                item["name"] = enriched_label

    if include_official_loops:
        deduped.extend(_load_official_loop_candidates(config))

    cal_index = None
    try:
        from calibration_index import get_calibration_index
        cal_index = get_calibration_index()
        cal_index.ensure_loaded()
    except Exception as exc:
        print(f"Skipping calibration tier enrichment for {region_id}: {exc}")

    verify_signature_spines = bool(osm_route_index.segs) and (
        cal_index is not None and bool(getattr(cal_index, "_corridor_segs", None))
    )

    enriched_items = []
    for item in deduped:
        coords = simplify_bike_route_line(item["line"]) if simplify else item["line"]
        if len(coords) < 2:
            continue

        is_atc = False
        daily_bikes = 0.0
        osm_network = ""
        osm_route_name = ""
        if item["category"] != "connectors":
            probe_pts = _sample_bike_line_points(item["line"])
            atc_name_candidate = ""
            best_osm_rank = -1
            for lon, lat in probe_pts:
                if cal_index is not None:
                    atc_match = cal_index.match_active_corridor(lat, lon, max_dist_m=28.0)
                    if atc_match and str(atc_match.get("status") or "").strip().upper() != "PROPOSED":
                        is_atc = True
                        if not atc_name_candidate:
                            atc_name_candidate = _format_bike_route_label(atc_match.get("name"))
                    station = cal_index.nearest_bike_count(lat, lon, max_dist_m=120.0)
                    if station:
                        bikes_val = float(
                            station.get("median_daily_bikes")
                            or station.get("mean_daily_bikes")
                            or 0.0
                        )
                        if bikes_val > daily_bikes:
                            daily_bikes = bikes_val
                if osm_route_index.segs:
                    osm_match = osm_route_index.match(lat, lon, max_dist_m=30.0)
                    if osm_match and osm_match["rank"] > best_osm_rank:
                        best_osm_rank = osm_match["rank"]
                        osm_network = osm_match["network"]
                        osm_route_name = _format_bike_route_label(osm_match.get("name"))
            if not item.get("label_name"):
                fallback_lbl = osm_route_name or atc_name_candidate
                if fallback_lbl:
                    item["label_name"] = fallback_lbl
                    if str(item.get("name") or "").lower().startswith("unnamed"):
                        item["name"] = fallback_lbl
            if item["category"] == "paths" and osm_named_path_index.segs:
                osm_path_name = osm_named_path_index.match_line(item["line"])
                if osm_path_name:
                    merged_lbl = _merge_bike_route_labels(item.get("label_name", ""), osm_path_name)
                    if merged_lbl:
                        item["label_name"] = merged_lbl
                        if str(item.get("name") or "").lower().startswith("unnamed"):
                            item["name"] = merged_lbl

        # Demote unverified neighborhood spurs/park branches that merely share a signature trail's
        # creek/subdivision name (e.g. Superior HOA paths) when real ATC + OSM relation indices exist.
        if (
            verify_signature_spines
            and item.get("featured_route")
            and item.get("featured_tier") == "signature"
            and item["category"] != "featured"
            and not is_atc
            and not osm_network
        ):
            item["featured_route"] = ""
            item["featured_tier"] = ""
            item["featured_color"] = ""

        enriched_items.append({
            **item,
            "_coords": coords,
            "_is_atc": is_atc,
            "_daily_bikes": daily_bikes,
            "_osm_network": osm_network,
        })

    # Topologically identify short dead-end access spurs branching off primary featured trails/loops
    # and demote them from Tier 1 primary routes to quiet Tier 4 "Trail Access Spur" local paths.
    spur_indices = _identify_featured_route_spurs(enriched_items)

    features = []
    for idx, item in enumerate(enriched_items):
        is_spur = idx in spur_indices
        if is_spur:
            item["featured_route"] = ""
            item["featured_tier"] = ""
            item["featured_color"] = ""
            item["label_name"] = ""
            item["facility_type"] = "Trail Access Spur"
            item["name"] = "Trail Access Spur"

        width_ft = float(item.get("width_ft") or 0.0)
        bike_tier = classify_bike_route_tier(
            category=item["category"],
            path_subtype=item.get("path_subtype", ""),
            featured_route=item.get("featured_route", ""),
            label_name=item.get("label_name", ""),
            is_atc=item["_is_atc"],
            daily_bikes=item["_daily_bikes"],
            width_ft=width_ft,
            osm_network=item["_osm_network"],
            is_spur=is_spur,
        )

        props_out = {
            "route_category": item["category"],
            "FACILITYTYPE": item["facility_type"],
            "name": item["name"],
            "path_subtype": item.get("path_subtype", ""),
            "label_name": item.get("label_name", ""),
            "featured_route": item.get("featured_route", ""),
            "featured_tier": item.get("featured_tier", ""),
            "featured_color": item.get("featured_color", ""),
            "bike_tier": bike_tier,
            "is_atc": item["_is_atc"],
            "is_spur": is_spur,
            "osm_network": item["_osm_network"],
            "daily_bikes": int(round(item["_daily_bikes"])),
            "width_ft": round(width_ft, 1),
            "source_region": item.get("source_region", ""),
        }
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": item["_coords"],
            },
            "properties": props_out,
        })

    if simplify:
        geojson = grouped_bike_route_geojson(features)
    else:
        geojson = {
            "type": "FeatureCollection",
            "features": features
        }
    if store:
        for target in _status_targets(region_id):
            bike_routes_geojson_by_region[target] = geojson
    print(f"Successfully compiled {len(geojson['features'])} {layer_type} official bike route features for {region_id} ({len(candidates)} -> {len(deduped)} lines).")
    return geojson

def find_nearest_node(graph, target_coord):
    """Find the nearest node in the connected graph to the target coordinate."""
    if _is_rust_graph(graph):
        res = graph.find_nearest_node(float(target_coord[0]), float(target_coord[1]))
        if res is None:
            return None, float("inf")
        return res

    node_index = region_graphs.node_index_for(graph)
    if node_index is not None:
        nearest_node, min_dist = node_index.find_nearest(target_coord[0], target_coord[1])
        if nearest_node is not None:
            return nearest_node, min_dist

    min_dist = float("inf")
    nearest_node = None
    for node, data in graph.nodes(data=True):
        dist = haversine_distance(target_coord, (data["lat"], data["lon"]))
        if dist < min_dist:
            min_dist = dist
            nearest_node = node
    return nearest_node, min_dist

def is_within_unified_service_bbox(lat, lon):
    s, w, n, e = UNIFIED_SERVICE_BBOX
    return s <= lat <= n and w <= lon <= e

def find_region_for_coordinate(lat, lon):
    """Return the most-specific named area or unified corridor containing a coordinate, or None if unsupported."""
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return None

    if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return None

    matches = []
    for r_id, config in REGIONS.items():
        s, w, n, e = config["bbox"]
        if s <= lat <= n and w <= lon <= e:
            area = abs(n - s) * abs(e - w)
            display_order = config.get("display_order", 999)
            matches.append((area, display_order, r_id))
    if matches:
        matches.sort()
        return matches[0][2]
    if is_within_unified_service_bbox(lat, lon):
        return UNIFIED_GRAPH_ID
    return None


def get_region_for_coordinate(lat, lon):
    """Backward-compatible strict alias. UI fallback belongs in clients, not routing."""
    return find_region_for_coordinate(lat, lon)


def region_error(code, message, **details):
    payload = {"error": {"code": code, "message": message}}
    if details:
        payload["error"]["details"] = details
    return jsonify(payload), 400


MAX_ROUTE_WAYPOINTS = 25
VALID_WAYPOINT_KINDS = {"stop", "via"}


def parse_canonical_waypoint(raw, index=None):
    """Parse and validate a single canonical waypoint object: {lat, lon, name?, kind?}."""
    label = f"waypoint[{index}]" if index is not None else "waypoint"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object with numeric lat and lon")
    lat = _parse_finite_coordinate(raw.get("lat"), -90.0, 90.0)
    lon = _parse_finite_coordinate(raw.get("lon"), -180.0, 180.0)
    if lat is None or lon is None:
        raise ValueError(f"{label} must contain valid finite lat and lon coordinates")
    raw_kind = raw.get("kind")
    if raw_kind is None or raw_kind == "":
        kind = "stop"
    elif isinstance(raw_kind, str) and raw_kind.strip().lower() in VALID_WAYPOINT_KINDS:
        kind = raw_kind.strip().lower()
    else:
        raise ValueError(f"{label} kind must be 'stop' or 'via'")
    raw_name = raw.get("name")
    name = str(raw_name).strip()[:200] if raw_name is not None else ""
    return {
        "lat": lat,
        "lon": lon,
        "name": name,
        "kind": kind,
    }


def sanitize_waypoints_list(raw_waypoints, *, max_waypoints=MAX_ROUTE_WAYPOINTS):
    """Validate and normalize a list of canonical waypoint objects."""
    if raw_waypoints is None:
        return [], None
    if not isinstance(raw_waypoints, list):
        return None, "waypoints must be a list"
    if len(raw_waypoints) > max_waypoints:
        return None, f"At most {max_waypoints} waypoints are allowed"
    normalized = []
    for index, wp in enumerate(raw_waypoints):
        try:
            normalized.append(parse_canonical_waypoint(wp, index=index))
        except ValueError as exc:
            return None, str(exc)
    return normalized, None


def normalize_stored_waypoints(raw_waypoints):
    """Normalize persisted PocketBase waypoint arrays into canonical waypoint objects."""
    if not isinstance(raw_waypoints, list):
        return []
    out = []
    for wp in raw_waypoints:
        if not isinstance(wp, dict):
            continue
        lat = _parse_finite_coordinate(wp.get("lat"), -90.0, 90.0)
        lon = _parse_finite_coordinate(wp.get("lon"), -180.0, 180.0)
        if lat is None or lon is None:
            continue
        raw_kind = str(wp.get("kind") or "stop").strip().lower()
        kind = raw_kind if raw_kind in VALID_WAYPOINT_KINDS else "stop"
        name = str(wp.get("name") or "").strip()[:200]
        out.append({"lat": lat, "lon": lon, "name": name, "kind": kind})
    return out


def enrich_route_legs(raw_legs, segments):
    """Attach per-leg elevation summaries to Rust or NetworkX leg metadata."""
    enriched = []
    for leg in raw_legs or []:
        seg_start = int(leg.get("segment_start", 0))
        seg_end = int(leg.get("segment_end", seg_start))
        leg_segments = segments[seg_start:seg_end] if 0 <= seg_start <= seg_end <= len(segments) else []
        elev_summary, _ = build_route_elevation_data(leg_segments)
        entry = {
            "leg_index": int(leg.get("leg_index", len(enriched))),
            "segment_start": seg_start,
            "segment_end": seg_end,
            "distance_meters": float(leg.get("distance_meters", 0.0)),
            "total_weight": float(leg.get("total_weight", 0.0)),
            "start_snap_dist_meters": float(leg.get("start_snap_dist_meters", 0.0)),
            "end_snap_dist_meters": float(leg.get("end_snap_dist_meters", 0.0)),
        }
        if elev_summary is not None:
            entry["elevation_summary"] = elev_summary
        enriched.append(entry)
    return enriched


def parse_route_point(value, label, index=None):
    if isinstance(value, dict):
        wp = parse_canonical_waypoint(value, index=index)
        return {"label": label, "index": index, "lat": wp["lat"], "lon": wp["lon"]}
    try:
        lat, lon = value
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must contain numeric latitude and longitude")
    if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ValueError(f"{label} contains an invalid coordinate")
    return {"label": label, "index": index, "lat": lat, "lon": lon}


def resolve_route_region(points, requested_region=None):
    if requested_region is not None and not region_graphs.is_valid_region(requested_region):
        return None, ("invalid_region", f"Unknown routing region: {requested_region}", {"requested_region": requested_region})

    resolved = []
    for point in points:
        point_region = find_region_for_coordinate(point["lat"], point["lon"])
        if point_region is None:
            details = {"point": point["label"], "lat": point["lat"], "lon": point["lon"]}
            if point["index"] is not None:
                details["index"] = point["index"]
            return None, ("unsupported_coordinate", f"{point['label']} is outside every supported routing region", details)
        resolved.append(point_region)

    unique_regions = sorted(set(resolved))
    if len(unique_regions) == 1:
        return unique_regions[0], None
    return UNIFIED_GRAPH_ID, None


BASE_WEIGHT_KEYS = (
    "separated_path",
    "sharrow_minor",
    "sidewalk",
    "residential",
    "busy_with_lane",
    "busy_with_sharrow",
    "busy_undesignated",
    "sidewalk_forced",
    "crossing_safe",
    "crossing_unsafe",
)
FACILITY_WEIGHT_KEYS = (
    "facility_designated_route",
    "facility_protected_lane",
    "facility_onstreet_lane",
    "facility_bikeable_shoulder",
    "facility_contraflow",
)


def compute_min_edge_multiplier(weights):
    """Strict lower bound on edge_cost_components multiplier for admissible A* routing."""
    weights = weights or DEFAULT_WEIGHTS
    min_base = min(
        [1.0] + [float(weights.get(k, DEFAULT_WEIGHTS[k])) for k in BASE_WEIGHT_KEYS]
    )
    min_facility = min(
        [1.0] + [float(weights.get(k, DEFAULT_WEIGHTS[k])) for k in FACILITY_WEIGHT_KEYS]
    )
    min_stress = min(
        1.0,
        float(weights.get("stress_low", DEFAULT_WEIGHTS["stress_low"])),
        float(weights.get("stress_high", DEFAULT_WEIGHTS["stress_high"])),
    )
    min_offstreet = min(
        1.0,
        float(weights.get("offstreet_multiuse", DEFAULT_WEIGHTS["offstreet_multiuse"])),
        float(weights.get("offstreet_soft_surface", DEFAULT_WEIGHTS["offstreet_soft_surface"])),
    )
    min_ebike = min(
        1.0,
        float(weights.get("ebike_restricted", DEFAULT_WEIGHTS["ebike_restricted"])),
    )
    min_signed = min(
        1.0,
        float(weights.get("signed_bike_route", DEFAULT_WEIGHTS["signed_bike_route"])),
    )
    min_speed = 0.45
    return max(
        MIN_EFFECTIVE_EDGE_MULTIPLIER,
        min_base * min_facility * min_stress * min_offstreet * min_ebike * min_signed * min_speed,
    )


def make_astar_heuristic(graph, target_node, min_multiplier):
    """Create an admissible haversine-based A* heuristic for the target graph node."""
    if min_multiplier <= 0.0:
        return lambda _u, _v: 0.0
    nodes_view = graph.nodes
    target_data = nodes_view[target_node]
    t_lat = target_data["lat"]
    t_lon = target_data["lon"]
    t_phi = math.radians(t_lat)
    cos_t_phi = math.cos(t_phi)
    scale = 6371000.0 * min_multiplier

    def heuristic(u, _target):
        u_data = nodes_view[u]
        d_phi = math.radians(u_data["lat"] - t_lat)
        d_lam = math.radians(u_data["lon"] - t_lon)
        sin_dp = math.sin(d_phi * 0.5)
        sin_dl = math.sin(d_lam * 0.5)
        a = sin_dp * sin_dp + cos_t_phi * math.cos(math.radians(u_data["lat"])) * sin_dl * sin_dl
        if a >= 1.0:
            return scale * math.pi
        return scale * 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))

    return heuristic


def edge_cost_components(edge_data, weights):
    """Calculate request-local multiplier and cost without mutating the shared graph."""
    weights = weights or DEFAULT_WEIGHTS
    facility_bonus = {
        "Designated Bike Route": weights.get("facility_designated_route", DEFAULT_WEIGHTS["facility_designated_route"]),
        "Protected Bike Lane": weights.get("facility_protected_lane", DEFAULT_WEIGHTS["facility_protected_lane"]),
        "Separated Bike Lane": weights.get("facility_protected_lane", DEFAULT_WEIGHTS["facility_protected_lane"]),
        "On-Street Bike Lane": weights.get("facility_onstreet_lane", DEFAULT_WEIGHTS["facility_onstreet_lane"]),
        "Bikeable Shoulder": weights.get("facility_bikeable_shoulder", DEFAULT_WEIGHTS["facility_bikeable_shoulder"]),
        "Contra Flow Bike Lane": weights.get("facility_contraflow", DEFAULT_WEIGHTS["facility_contraflow"]),
    }
    infra_type = edge_data.get("type", "residential")
    base_multiplier = weights.get(infra_type, DEFAULT_WEIGHTS.get(infra_type, 1.0))
    is_crossing = infra_type in {"crossing_safe", "crossing_unsafe"}
    crossing_major_roads = int(edge_data.get("crossing_major_roads") or 0)
    is_major_intersection = crossing_major_roads >= 2
    is_major_crossing = crossing_major_roads >= 1
    speed_mph = int(edge_data.get("speed_mph") or 0)
    is_four_lane = bool(edge_data.get("four_lane"))
    arterial_adjacent = bool(edge_data.get("arterial_adjacent"))

    if edge_data.get("bicycles_allowed", "Yes") == "No":
        multiplier = 999999.0
    elif is_crossing:
        # Crossings must not inherit off-street trail or low-stress street discounts,
        # and major / 2x-major intersections incur higher stress multipliers even when signalized.
        if infra_type == "crossing_safe":
            if is_major_intersection:
                crossing_factor = 2.2
            elif is_major_crossing:
                crossing_factor = 1.75 if speed_mph >= 45 else 1.5
            else:
                crossing_factor = 1.0
        else:
            if is_major_intersection:
                crossing_factor = 1.6
            elif is_major_crossing:
                crossing_factor = 1.25
            else:
                crossing_factor = 1.0
        multiplier = max(MIN_EFFECTIVE_EDGE_MULTIPLIER, base_multiplier * crossing_factor)
    else:
        facility_type = edge_data.get("facility_type", "None")
        facility_modifier = facility_bonus.get(facility_type, 1.0)
        is_major = edge_data.get("is_major")
        if is_major is None:
            is_major = compute_is_major_from_tags(edge_data.get("tags", {}))
        if is_major:
            facility_caps = {
                "Protected Bike Lane": weights.get("separated_path", DEFAULT_WEIGHTS["separated_path"]),
                "Separated Bike Lane": weights.get("separated_path", DEFAULT_WEIGHTS["separated_path"]),
                "On-Street Bike Lane": weights.get("busy_with_lane", DEFAULT_WEIGHTS["busy_with_lane"]),
                "Designated Bike Route": weights.get("busy_with_sharrow", DEFAULT_WEIGHTS["busy_with_sharrow"]),
                "Bikeable Shoulder": weights.get("busy_undesignated", DEFAULT_WEIGHTS["busy_undesignated"]),
                "Contra Flow Bike Lane": weights.get("busy_with_lane", DEFAULT_WEIGHTS["busy_with_lane"]),
            }
        else:
            facility_caps = {
                "Protected Bike Lane": weights.get("separated_path", DEFAULT_WEIGHTS["separated_path"]),
                "Separated Bike Lane": weights.get("separated_path", DEFAULT_WEIGHTS["separated_path"]),
                "On-Street Bike Lane": weights.get("sharrow_minor", DEFAULT_WEIGHTS["sharrow_minor"]),
                "Designated Bike Route": weights.get("residential", DEFAULT_WEIGHTS["residential"]),
                "Bikeable Shoulder": weights.get("busy_with_lane", DEFAULT_WEIGHTS["busy_with_lane"]),
                "Contra Flow Bike Lane": weights.get("sharrow_minor", DEFAULT_WEIGHTS["sharrow_minor"]),
            }
        if facility_type in facility_caps:
            base_multiplier = min(base_multiplier, facility_caps[facility_type])

        stress = edge_data.get("bikestress", "None")
        if stress == "None" and (
            infra_type == "separated_path"
            or edge_data.get("offstreet_type") in OFFSTREET_MULTIUSE_TYPES
        ):
            stress = "Low"
        calm_bike_lane = (
            infra_type == "busy_with_lane"
            and not is_four_lane
            and 0 < speed_mph <= 35
        )
        stress_modifier = 1.0
        if stress == "Low":
            stress_modifier = weights.get("stress_low", DEFAULT_WEIGHTS["stress_low"])
        elif stress == "High":
            stress_modifier = 1.0 if calm_bike_lane else weights.get("stress_high", DEFAULT_WEIGHTS["stress_high"])

        offstreet_type = edge_data.get("offstreet_type")
        if offstreet_type in OFFSTREET_MULTIUSE_TYPES:
            # Cap the base multiplier at the separated_path level since GIS confirms it's a dedicated off-street path
            base_multiplier = min(base_multiplier, weights.get("separated_path", DEFAULT_WEIGHTS["separated_path"]))
            offstreet_modifier = weights.get("offstreet_multiuse", DEFAULT_WEIGHTS["offstreet_multiuse"])
        elif offstreet_type == "Soft Surface Trail":
            base_multiplier = min(base_multiplier, weights.get("separated_path", DEFAULT_WEIGHTS["separated_path"]))
            offstreet_modifier = weights.get("offstreet_soft_surface", DEFAULT_WEIGHTS["offstreet_soft_surface"])
        else:
            offstreet_modifier = 1.0
        ebike_modifier = weights.get("ebike_restricted", DEFAULT_WEIGHTS["ebike_restricted"]) if edge_data.get("ebike_allowed") == "No" else 1.0
        signed_network = edge_data.get("bike_route_network") or ""
        signed_modifier = weights.get("signed_bike_route", DEFAULT_WEIGHTS["signed_bike_route"]) if signed_network else 1.0
        speed_modifier = compute_speed_modifier(
            infra_type, facility_type, is_four_lane, arterial_adjacent, speed_mph
        )
        multiplier = (
            base_multiplier
            * facility_modifier
            * stress_modifier
            * offstreet_modifier
            * ebike_modifier
            * signed_modifier
            * speed_modifier
        )
        # Floor effective multiplier so stacked trail/stress bonuses cannot collapse
        # distance costs and trigger multi-mile boomerang detours around quiet streets.
        multiplier = max(MIN_EFFECTIVE_EDGE_MULTIPLIER, multiplier)
        grade_pct = float(edge_data.get("grade_pct") or 0.0)
        hill_penalty = float(weights.get("hill_penalty", DEFAULT_WEIGHTS["hill_penalty"]))
        multiplier *= compute_grade_modifier(grade_pct, hill_penalty)

    length = edge_data.get("length", 0.0)
    has_explicit_way = edge_data.get("way_id") is not None
    if infra_type == "crossing_unsafe":
        extra = 250.0 if is_major_intersection else (150.0 if is_major_crossing else 100.0)
        scaled_extra = extra * max(0.15, min(1.0, length / 15.0)) if has_explicit_way else extra
        cost = (length + scaled_extra) * multiplier
    elif infra_type == "crossing_safe":
        if is_major_intersection:
            base_wait = MAJOR_INTERSECTION_WAIT_METERS
        elif is_major_crossing:
            base_wait = MAJOR_CROSSING_WAIT_METERS
        elif not has_explicit_way:
            base_wait = ARTERIAL_SIGNAL_WAIT_METERS
        else:
            base_wait = 0.0
        scaled_wait = base_wait * max(0.15, min(1.0, length / 15.0)) if has_explicit_way else base_wait
        signal_wait = scaled_wait * 0.5 if edge_data.get("divided_arterial_crossing") else scaled_wait
        cost = (length + signal_wait) * multiplier
    else:
        cost = length * multiplier
    return multiplier, cost


def make_edge_weight(weights):
    return lambda _u, _v, edge_data: edge_cost_components(edge_data, weights)[1]

MAX_ROUTE_SNAP_DISTANCE_METERS = 1500.0


def validate_route_weights(raw_weights):
    """Validate optional client weights dict as finite, non-negative numbers merged onto defaults."""
    if raw_weights is None:
        return dict(DEFAULT_WEIGHTS), None
    if not isinstance(raw_weights, dict):
        return None, "weights must be a JSON object"
    validated = dict(DEFAULT_WEIGHTS)
    for key, value in raw_weights.items():
        if isinstance(value, bool):
            return None, f"Invalid weight for '{key}': expected a non-negative number"
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None, f"Invalid weight for '{key}': expected a non-negative number"
        if not math.isfinite(numeric) or numeric < 0.0:
            return None, f"Invalid weight for '{key}': must be a finite non-negative number"
        validated[key] = numeric
    return validated, None


def update_graph_weights(G, weights):
    """Update all edge multipliers and weights in the graph G using canonical edge_cost_components."""
    for u, v, d in G.edges(data=True):
        final_multiplier, edge_cost = edge_cost_components(d, weights)
        G[u][v]["multiplier"] = final_multiplier
        G[u][v]["weight"] = edge_cost

@app.route("/api/route", methods=["POST", "OPTIONS"])
def get_route():
    """API endpoint to request a route between two points with custom weights."""
    if request.method == "OPTIONS":
        return "", 200

    data = request.json or {}

    start_lat = data.get("start_lat")
    start_lon = data.get("start_lon")
    end_lat = data.get("end_lat")
    end_lon = data.get("end_lon")
    custom_weights, weights_error = validate_route_weights(data.get("weights"))
    if weights_error:
        return region_error("invalid_weights", weights_error)
    region_id = data.get("region")

    if any(value is None for value in [start_lat, start_lon, end_lat, end_lon]):
        return region_error("unsupported_coordinate", "Start and destination coordinates are required")

    waypoints, wp_error = sanitize_waypoints_list(data.get("waypoints"))
    if wp_error:
        return region_error("invalid_waypoints", wp_error)
    try:
        route_point_details = [
            parse_route_point((start_lat, start_lon), "start"),
            *[parse_route_point(wp, "waypoint", index) for index, wp in enumerate(waypoints)],
            parse_route_point((end_lat, end_lon), "destination"),
        ]
    except ValueError as error:
        return region_error("unsupported_coordinate", str(error))

    region_id, resolution_error = resolve_route_region(route_point_details, region_id)
    if resolution_error:
        code, message, details = resolution_error
        return region_error(code, message, **details)

    graph = region_graphs.graph_for(region_id)
    if graph is None:
        build_status = get_graph_build_status(region_id)
        return jsonify({"error": {"code": "region_unavailable", "message": f"Routing graph is not ready for {region_id}", "details": {"region": region_id, "build": build_status}}}), 503
    
    # Compile a sequence of coordinates to route between
    route_points = [(point["lat"], point["lon"]) for point in route_point_details]

    if _is_rust_graph(graph):
        try:
            rust_res = graph.route(
                route_points,
                {k: float(v) for k, v in custom_weights.items()},
                MAX_ROUTE_SNAP_DISTANCE_METERS,
            )
            if not rust_res.get("ok"):
                err_kind = rust_res.get("error_kind")
                if err_kind == "no_node":
                    return jsonify({"error": f"Could not locate routing node for point {rust_res.get('point_index')}."}), 404
                if err_kind == "snap_too_far":
                    snap_dist = float(rust_res.get("snap_distance_meters", 0.0))
                    pt_idx = rust_res.get("point_index")
                    return region_error(
                        "unsupported_coordinate",
                        f"Route point {pt_idx} is outside the loaded cycling network coverage ({int(snap_dist)}m from nearest road/path)",
                        snap_distance_meters=round(snap_dist, 1),
                        max_snap_distance_meters=MAX_ROUTE_SNAP_DISTANCE_METERS,
                    )
                return jsonify({"error": "No route exists between the selected points."}), 404

            segments = rust_res["segments"]
            legs = enrich_route_legs(rust_res.get("legs") or [], segments)
            total_length = rust_res["total_length_meters"]
            total_weight = rust_res["total_weight"]
            elevation_summary, elevation_profile = build_route_elevation_data(segments)
            response_payload = {
                "region": region_id,
                "segments": segments,
                "legs": legs,
                "total_length_meters": total_length,
                "total_weight": total_weight,
                "start_node_dist_meters": rust_res["start_node_dist_meters"],
                "end_node_dist_meters": rust_res["end_node_dist_meters"],
            }
            if elevation_summary is not None:
                response_payload["elevation_summary"] = elevation_summary
                response_payload["elevation_profile"] = elevation_profile
            record_route_analytics_event("route_created", {
                "route_type": data.get("route_type") or "dynamic",
                "start_lat": start_lat,
                "start_lon": start_lon,
                "end_lat": end_lat,
                "end_lon": end_lon,
                "start_point_name": data.get("start_point_name"),
                "end_point_name": data.get("end_point_name"),
                "waypoint_count": len(waypoints),
                "total_length_meters": total_length,
                "total_weight": total_weight,
                "segment_count": len(segments),
                "weights": custom_weights,
                "offsets": clean_optional_json(data.get("offsets")),
                "metadata": compact_route_metadata(segments),
                "region": region_id,
                "client_session_id": data.get("client_session_id"),
                "client_event_id": data.get("client_event_id"),
            }, source=get_request_source("backend"))
            return jsonify(response_payload)
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    edge_weight = make_edge_weight(custom_weights)
    min_edge_multiplier = compute_min_edge_multiplier(custom_weights)

    try:
        segments = []
        raw_legs = []
        total_length = 0
        total_weight = 0
        
        start_node_dist = None
        end_node_dist = None
        
        # Iterate over consecutive pairs of points
        for p in range(len(route_points) - 1):
            sub_start_lat, sub_start_lon = route_points[p]
            sub_end_lat, sub_end_lon = route_points[p+1]
            
            sub_start_node, sub_start_dist = find_nearest_node(graph, (sub_start_lat, sub_start_lon))
            sub_end_node, sub_end_dist = find_nearest_node(graph, (sub_end_lat, sub_end_lon))
            
            if sub_start_node is None or sub_end_node is None:
                return jsonify({"error": f"Could not locate routing node for point {p+1}."}), 404
            if sub_start_dist > MAX_ROUTE_SNAP_DISTANCE_METERS:
                return region_error(
                    "unsupported_coordinate",
                    f"Route point {p+1} is outside the loaded cycling network coverage ({int(sub_start_dist)}m from nearest road/path)",
                    snap_distance_meters=round(sub_start_dist, 1),
                    max_snap_distance_meters=MAX_ROUTE_SNAP_DISTANCE_METERS,
                )
            if sub_end_dist > MAX_ROUTE_SNAP_DISTANCE_METERS:
                return region_error(
                    "unsupported_coordinate",
                    f"Route point {p+2} is outside the loaded cycling network coverage ({int(sub_end_dist)}m from nearest road/path)",
                    snap_distance_meters=round(sub_end_dist, 1),
                    max_snap_distance_meters=MAX_ROUTE_SNAP_DISTANCE_METERS,
                )
                
            if p == 0:
                start_node_dist = sub_start_dist
            if p == len(route_points) - 2:
                end_node_dist = sub_end_dist
                
            heuristic = make_astar_heuristic(graph, sub_end_node, min_edge_multiplier)
            path_nodes = nx.astar_path(
                graph,
                source=sub_start_node,
                target=sub_end_node,
                heuristic=heuristic,
                weight=edge_weight,
            )
            
            seg_start = len(segments)
            leg_length = 0.0
            leg_weight = 0.0
            for i in range(len(path_nodes) - 1):
                u = path_nodes[i]
                v = path_nodes[i+1]
                edge_data = graph.get_edge_data(u, v)
                length = edge_data.get("length", 0)
                infra_type = edge_data.get("type", "residential")
                name = edge_data.get("name", "Unnamed Path")
                multiplier, calculated_edge_weight = edge_cost_components(edge_data, custom_weights)
                leg_length += length
                leg_weight += calculated_edge_weight
                total_length += length
                total_weight += calculated_edge_weight
                
                node_u_data = graph.nodes[u]
                node_v_data = graph.nodes[v]
                
                quality_tier, quality_color = compute_edge_quality(edge_data)
                seg_dict = {
                    "leg_index": p,
                    "coords": [
                        [node_u_data["lat"], node_u_data["lon"]],
                        [node_v_data["lat"], node_v_data["lon"]]
                    ],
                    "type": infra_type,
                    "name": name,
                    "length": length,
                    "multiplier": multiplier,
                    "bikestress": edge_data.get("bikestress", "None"),
                    "offstreet_type": edge_data.get("offstreet_type", "None"),
                    "bicycles_allowed": edge_data.get("bicycles_allowed", "Yes"),
                    "ebike_allowed": edge_data.get("ebike_allowed", "Yes"),
                    "grade_pct": round(float(edge_data.get("grade_pct") or 0.0), 1),
                    "elevation_gain_m": round(float(edge_data.get("elevation_gain_m") or 0.0), 1),
                    "quality": quality_tier,
                    "quality_color": quality_color,
                }
                if edge_data.get("speed_mph"):
                    seg_dict["speed_mph"] = int(edge_data["speed_mph"])
                if edge_data.get("arterial_adjacent"):
                    seg_dict["arterial_adjacent"] = True
                if edge_data.get("crossing_major_roads"):
                    seg_dict["crossing_major_roads"] = int(edge_data["crossing_major_roads"])
                if node_u_data.get("elevation_m") is not None:
                    seg_dict["start_elevation_m"] = round(float(node_u_data["elevation_m"]), 1)
                if node_v_data.get("elevation_m") is not None:
                    seg_dict["end_elevation_m"] = round(float(node_v_data["elevation_m"]), 1)
                if edge_data.get("bike_route_network"):
                    seg_dict["bike_route_network"] = edge_data["bike_route_network"]
                if edge_data.get("bike_route_name"):
                    seg_dict["bike_route_name"] = edge_data["bike_route_name"]
                segments.append(seg_dict)
            raw_legs.append({
                "leg_index": p,
                "segment_start": seg_start,
                "segment_end": len(segments),
                "distance_meters": leg_length,
                "total_weight": leg_weight,
                "start_snap_dist_meters": sub_start_dist,
                "end_snap_dist_meters": sub_end_dist,
            })
                
        legs = enrich_route_legs(raw_legs, segments)
        elevation_summary, elevation_profile = build_route_elevation_data(segments)
        response_payload = {
            "region": region_id,
            "segments": segments,
            "legs": legs,
            "total_length_meters": total_length,
            "total_weight": total_weight,
            "start_node_dist_meters": start_node_dist,
            "end_node_dist_meters": end_node_dist
        }
        if elevation_summary is not None:
            response_payload["elevation_summary"] = elevation_summary
            response_payload["elevation_profile"] = elevation_profile
        record_route_analytics_event("route_created", {
            "route_type": data.get("route_type") or "dynamic",
            "start_lat": start_lat,
            "start_lon": start_lon,
            "end_lat": end_lat,
            "end_lon": end_lon,
            "start_point_name": data.get("start_point_name"),
            "end_point_name": data.get("end_point_name"),
            "waypoint_count": len(waypoints),
            "total_length_meters": total_length,
            "total_weight": total_weight,
            "segment_count": len(segments),
            "weights": custom_weights,
            "offsets": clean_optional_json(data.get("offsets")),
            "metadata": compact_route_metadata(segments),
            "region": region_id,
            "client_session_id": data.get("client_session_id"),
            "client_event_id": data.get("client_event_id"),
        }, source=get_request_source("backend"))
        return jsonify(response_payload)
        
    except nx.NetworkXNoPath:
        return jsonify({"error": "No route exists between the selected points."}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _compute_route_for_graph(graph, route_points, custom_weights, region_id):
    """Compute a route payload directly on a loaded Rust or NetworkX graph without analytics logging."""
    if _is_rust_graph(graph):
        rust_res = graph.route(
            route_points,
            {k: float(v) for k, v in custom_weights.items()},
            MAX_ROUTE_SNAP_DISTANCE_METERS,
        )
        if not rust_res.get("ok"):
            raise RuntimeError(rust_res.get("error_kind") or "no_path")
        segments = rust_res["segments"]
        legs = enrich_route_legs(rust_res.get("legs") or [], segments)
        elev_summary, elev_profile = build_route_elevation_data(segments)
        out = {
            "region": region_id,
            "segments": segments,
            "legs": legs,
            "total_length_meters": rust_res["total_length_meters"],
            "total_weight": rust_res["total_weight"],
            "start_node_dist_meters": rust_res["start_node_dist_meters"],
            "end_node_dist_meters": rust_res["end_node_dist_meters"],
        }
        if elev_summary is not None:
            out["elevation_summary"] = elev_summary
            out["elevation_profile"] = elev_profile
        return out

    edge_weight = make_edge_weight(custom_weights)
    min_edge_multiplier = compute_min_edge_multiplier(custom_weights)
    segments = []
    raw_legs = []
    total_length = 0.0
    total_weight = 0.0
    start_node_dist = None
    end_node_dist = None
    for p in range(len(route_points) - 1):
        sub_start_node, sub_start_dist = find_nearest_node(graph, route_points[p])
        sub_end_node, sub_end_dist = find_nearest_node(graph, route_points[p + 1])
        if sub_start_node is None or sub_end_node is None:
            raise RuntimeError(f"no_node:{p + 1}")
        if sub_start_dist > MAX_ROUTE_SNAP_DISTANCE_METERS or sub_end_dist > MAX_ROUTE_SNAP_DISTANCE_METERS:
            raise RuntimeError("snap_too_far")
        if p == 0:
            start_node_dist = sub_start_dist
        if p == len(route_points) - 2:
            end_node_dist = sub_end_dist
        heuristic = make_astar_heuristic(graph, sub_end_node, min_edge_multiplier)
        path_nodes = nx.astar_path(
            graph,
            source=sub_start_node,
            target=sub_end_node,
            heuristic=heuristic,
            weight=edge_weight,
        )
        seg_start = len(segments)
        leg_length = 0.0
        leg_weight = 0.0
        for i in range(len(path_nodes) - 1):
            u = path_nodes[i]
            v = path_nodes[i + 1]
            edge_data = graph.get_edge_data(u, v)
            length = edge_data.get("length", 0.0)
            multiplier, calculated_edge_weight = edge_cost_components(edge_data, custom_weights)
            leg_length += length
            leg_weight += calculated_edge_weight
            total_length += length
            total_weight += calculated_edge_weight
            node_u_data = graph.nodes[u]
            node_v_data = graph.nodes[v]
            quality_tier, quality_color = compute_edge_quality(edge_data)
            seg_dict = {
                "leg_index": p,
                "coords": [
                    [node_u_data["lat"], node_u_data["lon"]],
                    [node_v_data["lat"], node_v_data["lon"]],
                ],
                "type": edge_data.get("type", "residential"),
                "name": edge_data.get("name", "Unnamed Path"),
                "length": length,
                "multiplier": multiplier,
                "bikestress": edge_data.get("bikestress", "None"),
                "offstreet_type": edge_data.get("offstreet_type", "None"),
                "bicycles_allowed": edge_data.get("bicycles_allowed", "Yes"),
                "ebike_allowed": edge_data.get("ebike_allowed", "Yes"),
                "grade_pct": round(float(edge_data.get("grade_pct") or 0.0), 1),
                "elevation_gain_m": round(float(edge_data.get("elevation_gain_m") or 0.0), 1),
                "quality": quality_tier,
                "quality_color": quality_color,
            }
            if edge_data.get("speed_mph"):
                seg_dict["speed_mph"] = int(edge_data["speed_mph"])
            if edge_data.get("arterial_adjacent"):
                seg_dict["arterial_adjacent"] = True
            if edge_data.get("crossing_major_roads"):
                seg_dict["crossing_major_roads"] = int(edge_data["crossing_major_roads"])
            if node_u_data.get("elevation_m") is not None:
                seg_dict["start_elevation_m"] = round(float(node_u_data["elevation_m"]), 1)
            if node_v_data.get("elevation_m") is not None:
                seg_dict["end_elevation_m"] = round(float(node_v_data["elevation_m"]), 1)
            if edge_data.get("bike_route_network"):
                seg_dict["bike_route_network"] = edge_data["bike_route_network"]
            if edge_data.get("bike_route_name"):
                seg_dict["bike_route_name"] = edge_data["bike_route_name"]
            segments.append(seg_dict)
        raw_legs.append({
            "leg_index": p,
            "segment_start": seg_start,
            "segment_end": len(segments),
            "distance_meters": leg_length,
            "total_weight": leg_weight,
            "start_snap_dist_meters": sub_start_dist,
            "end_snap_dist_meters": sub_end_dist,
        })
    legs = enrich_route_legs(raw_legs, segments)
    elev_summary, elev_profile = build_route_elevation_data(segments)
    out = {
        "region": region_id,
        "segments": segments,
        "legs": legs,
        "total_length_meters": total_length,
        "total_weight": total_weight,
        "start_node_dist_meters": start_node_dist,
        "end_node_dist_meters": end_node_dist,
    }
    if elev_summary is not None:
        out["elevation_summary"] = elev_summary
        out["elevation_profile"] = elev_profile
    return out


@app.route("/api/golden-routes", methods=["GET", "POST", "OPTIONS"])
def get_golden_routes():
    """Evaluate all golden corridor regression routes live for the unlisted visual review page."""
    if request.method == "OPTIONS":
        return "", 200

    graph = region_graphs.graph_for(UNIFIED_GRAPH_ID)
    if graph is None:
        build_status = get_graph_build_status(UNIFIED_GRAPH_ID)
        return jsonify({
            "error": {
                "code": "region_unavailable",
                "message": "Routing graph is not ready for front_range",
                "details": {"region": UNIFIED_GRAPH_ID, "build": build_status},
            }
        }), 503

    body = request.get_json(silent=True) if request.method == "POST" else None
    raw_override_weights = body.get("weights") if isinstance(body, dict) else None
    override_all = bool(body.get("override_scenario_weights")) if isinstance(body, dict) else False
    if raw_override_weights is not None:
        base_weights, weights_error = validate_route_weights(raw_override_weights)
        if weights_error:
            return region_error("invalid_weights", weights_error)
    else:
        base_weights = dict(DEFAULT_WEIGHTS)

    started = time.monotonic()
    routes_out = []
    passed_count = 0

    for sc in GOLDEN_ROUTE_SCENARIOS:
        scenario_weights = dict(base_weights)
        if sc.get("weights") and not override_all:
            scenario_weights.update(sc["weights"])
        pts = [
            (float(sc["start"][0]), float(sc["start"][1])),
            *[(float(wp["lat"]), float(wp["lon"])) for wp in (sc.get("waypoints") or [])],
            (float(sc["end"][0]), float(sc["end"][1])),
        ]
        try:
            payload = _compute_route_for_graph(graph, pts, scenario_weights, UNIFIED_GRAPH_ID)
            s, errs = evaluate_golden_scenario(sc, payload)
            status = "PASS" if not errs else "FAIL"
            if status == "PASS":
                passed_count += 1
            merged_segs, crossings = compress_segments_for_map(payload.get("segments", []))
            corridor_cov = get_calibration_index().summarize_route_corridor_coverage(payload.get("segments", []))
            routes_out.append({
                "name": sc["name"],
                "group": golden_scenario_group(sc["name"]),
                "status": status,
                "errors": errs,
                "start": list(sc["start"]),
                "end": list(sc["end"]),
                "waypoints": sc.get("waypoints") or [],
                "weights": sc.get("weights"),
                "miles": round(s["miles"], 2),
                "sep_pct": round(s["sep_pct"], 1),
                "quiet_pct": round(s["quiet_pct"], 1),
                "busy_road_m": round(s["busy_road_m"], 1),
                "unsafe_crossings": s["unsafe_crossings"],
                "elevation_summary": payload.get("elevation_summary"),
                "corridor_coverage": corridor_cov,
                "segments": merged_segs,
                "crossings": crossings,
                "region": payload.get("region", UNIFIED_GRAPH_ID),
            })
        except Exception as exc:
            routes_out.append({
                "name": sc["name"],
                "group": golden_scenario_group(sc["name"]),
                "status": "FAIL",
                "errors": [f"routing error: {exc}"],
                "start": list(sc["start"]),
                "end": list(sc["end"]),
                "waypoints": sc.get("waypoints") or [],
                "weights": sc.get("weights"),
                "miles": 0.0,
                "sep_pct": 0.0,
                "quiet_pct": 0.0,
                "busy_road_m": 0.0,
                "unsafe_crossings": 0,
                "segments": [],
                "crossings": [],
                "region": UNIFIED_GRAPH_ID,
            })

    full_geojson = _get_cached_full_bike_routes(UNIFIED_GRAPH_ID)
    layer_inspections_out = [
        evaluate_golden_layer_inspection(spec, full_geojson)
        for spec in GOLDEN_LAYER_INSPECTIONS
    ]
    layer_passed = sum(1 for item in layer_inspections_out if item["status"] == "PASS")

    featured_routes_legend = [
        {
            "slug": spec["slug"],
            "label": spec["label"],
            "tier": spec["tier"],
            "color": spec["color"],
            "daylight_color": spec["daylight_color"],
        }
        for spec in BIKE_ROUTE_FEATURED_SPECS
    ]

    duration_ms = round((time.monotonic() - started) * 1000.0, 1)
    return jsonify({
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "engine": "rust" if _is_rust_graph(graph) else "networkx",
        "duration_ms": duration_ms,
        "summary": {
            "total": len(routes_out),
            "passed": passed_count,
            "failed": len(routes_out) - passed_count,
        },
        "layer_summary": {
            "total": len(layer_inspections_out),
            "passed": layer_passed,
            "failed": len(layer_inspections_out) - layer_passed,
        },
        "infra_colors": GOLDEN_INFRA_COLORS,
        "official_layer_colors": GOLDEN_OFFICIAL_LAYER_COLORS,
        "official_layer_colors_daylight": GOLDEN_OFFICIAL_LAYER_COLORS_DAYLIGHT,
        "featured_routes_legend": featured_routes_legend,
        "weights_defaults": DEFAULT_WEIGHTS,
        "weights_applied": base_weights,
        "weights_metadata": WEIGHTS_METADATA,
        "routes": routes_out,
        "layer_inspections": layer_inspections_out,
    })

@app.route("/api/inspect-edge", methods=["GET"])
def inspect_edge():
    """Inspect the nearest edge in the routing graph and return its full attributes and geometry."""
    lat_val = request.args.get("lat")
    lon_val = request.args.get("lon")
    region_id = request.args.get("region")
    
    if not lat_val or not lon_val:
        return jsonify({"error": "Missing coordinates"}), 400
        
    try:
        click_coord = (float(lat_val), float(lon_val))
    except ValueError:
        return jsonify({"error": "Invalid coordinates"}), 400
        
    coordinate_region = find_region_for_coordinate(*click_coord)
    if coordinate_region is None:
        return region_error("unsupported_coordinate", "The inspection coordinate is outside every supported routing region", lat=click_coord[0], lon=click_coord[1])
    if region_id and not region_graphs.is_valid_region(region_id):
        return region_error("invalid_region", f"Unknown routing region: {region_id}", requested_region=region_id)
    region_id = coordinate_region

    graph = region_graphs.graph_for(region_id)
    if graph is None:
        return jsonify({"error": f"Routing graph not initialized for region: {region_id}"}), 503

    def _enrich_inspected_edge(edge_payload):
        coords = edge_payload.get("coords") or []
        if len(coords) >= 2:
            mid_lat = (float(coords[0][0]) + float(coords[-1][0])) * 0.5
            mid_lon = (float(coords[0][1]) + float(coords[-1][1])) * 0.5
        else:
            mid_lat, mid_lon = click_coord
        cal = get_calibration_index()
        edge_payload["drcog_bike_count"] = cal.nearest_bike_count(mid_lat, mid_lon)
        edge_payload["drcog_active_corridor"] = cal.match_active_corridor(mid_lat, mid_lon)
        edge_payload["cotrex_trail"] = cal.match_cotrex_trail(mid_lat, mid_lon)
        return edge_payload

    if _is_rust_graph(graph):
        edge_info = graph.inspect_edge(
            click_coord[0],
            click_coord[1],
            {k: float(v) for k, v in DEFAULT_WEIGHTS.items()},
        )
        if edge_info is None:
            return jsonify({"error": "No road network found near click."}), 404
        return jsonify(_enrich_inspected_edge(edge_info))

    # Find nearest node
    nearest_node, _ = find_nearest_node(graph, click_coord)
    if nearest_node is None:
        return jsonify({"error": "No road network found near click."}), 404
        
    best_edge = None
    min_dist = float("inf")
    
    # Check incoming and outgoing edges connected to nearest_node to find the closest segment line.
    connected_edges = set(graph.out_edges(nearest_node)) | set(graph.in_edges(nearest_node))
    for u, v in connected_edges:
        node_u_data = graph.nodes[u]
        node_v_data = graph.nodes[v]
        pt_u = (node_u_data["lat"], node_u_data["lon"])
        pt_v = (node_v_data["lat"], node_v_data["lon"])
        
        dist = point_to_segment_distance(click_coord, pt_u, pt_v)
        if dist < min_dist:
            min_dist = dist
            best_edge = (u, v)
            
    if best_edge is None:
        return jsonify({"error": "Could not identify an edge."}), 404
        
    u, v = best_edge
    edge_data = graph.get_edge_data(u, v)
    node_u_data = graph.nodes[u]
    node_v_data = graph.nodes[v]
    start_elev = node_u_data.get("elevation_m")
    end_elev = node_v_data.get("elevation_m")
    if start_elev is not None and end_elev is not None:
        mid_elev = round((float(start_elev) + float(end_elev)) * 0.5, 1)
    elif start_elev is not None:
        mid_elev = round(float(start_elev), 1)
    elif end_elev is not None:
        mid_elev = round(float(end_elev), 1)
    else:
        mid_elev = None
    inspected_multiplier, _ = edge_cost_components(edge_data, DEFAULT_WEIGHTS)
    inspected_quality, inspected_quality_color = compute_edge_quality(edge_data)
    
    response_data = {
        "name": edge_data.get("name", "Unnamed Path"),
        "type": edge_data.get("type", "residential"),
        "multiplier": inspected_multiplier,
        "bikestress": edge_data.get("bikestress", "None"),
        "facility_type": edge_data.get("facility_type", "None"),
        "offstreet_type": edge_data.get("offstreet_type", "None"),
        "bicycles_allowed": edge_data.get("bicycles_allowed", "Yes"),
        "ebike_allowed": edge_data.get("ebike_allowed", "Yes"),
        "length": edge_data.get("length", 0.0),
        "way_id": edge_data.get("way_id"),
        "tags": edge_data.get("tags", {}),
        "coords": [
            [node_u_data["lat"], node_u_data["lon"]],
            [node_v_data["lat"], node_v_data["lon"]]
        ],
        "distance_to_click_meters": min_dist,
        "grade_pct": round(float(edge_data.get("grade_pct") or 0.0), 1),
        "elevation_gain_m": round(float(edge_data.get("elevation_gain_m") or 0.0), 1),
        "elevation_meters": mid_elev,
        "start_elevation_m": round(float(start_elev), 1) if start_elev is not None else None,
        "end_elevation_m": round(float(end_elev), 1) if end_elev is not None else None,
        "bike_route_network": edge_data.get("bike_route_network") or None,
        "bike_route_name": edge_data.get("bike_route_name") or None,
        "quality": inspected_quality,
        "quality_color": inspected_quality_color,
        "speed_mph": int(edge_data.get("speed_mph") or 0),
        "arterial_adjacent": bool(edge_data.get("arterial_adjacent")),
        "crossing_major_roads": int(edge_data.get("crossing_major_roads") or 0),
    }
    
    return jsonify(_enrich_inspected_edge(response_data))

@app.route("/api/weights", methods=["GET"])
def get_current_weights():
    """Get the default and currently configured weighting factors."""
    return jsonify(DEFAULT_WEIGHTS)

# Metadata definitions for sliders and preset routes
WEIGHTS_METADATA = [
    {
        "key": "separated_path",
        "name": "Separated Paths",
        "description": "Multi-use paths, greenways, cycletracks",
        "web_icon": "fa-leaf",
        "ios_icon": "leaf.fill",
        "min": 0.3, "max": 2.0, "step": 0.1,
        "default": 0.5
    },
    {
        "key": "sharrow_minor",
        "name": "Quiet Streets (Sharrows)",
        "description": "Quiet streets with shared lane markings",
        "web_icon": "fa-shield",
        "ios_icon": "shield.fill",
        "min": 0.5, "max": 5.0, "step": 0.1,
        "default": 1.5
    },
    {
        "key": "residential",
        "name": "Residential Streets",
        "description": "Quiet side streets without designations",
        "web_icon": "fa-house",
        "ios_icon": "house.fill",
        "min": 0.5, "max": 5.0, "step": 0.1,
        "default": 0.7
    },
    {
        "key": "sidewalk",
        "name": "Sidewalk Routing",
        "description": "Separate sidewalks, pedestrian ways, slow speed",
        "web_icon": "fa-walking",
        "ios_icon": "figure.walk",
        "min": 1.0, "max": 10.0, "step": 0.5,
        "default": 2.0
    },
    {
        "key": "busy_with_lane",
        "name": "Busy Roads w/ Bike Lane",
        "description": "Secondary/tertiary roads with painted lanes",
        "web_icon": "fa-road",
        "ios_icon": "road.lanes",
        "min": 2.0, "max": 15.0, "step": 0.5,
        "default": 5.0
    },
    {
        "key": "busy_with_sharrow",
        "name": "Busy Roads w/ Sharrows",
        "description": "Busy arterials with sharrows",
        "web_icon": "fa-triangle-exclamation",
        "ios_icon": "exclamationmark.triangle.fill",
        "min": 3.0, "max": 25.0, "step": 1.0,
        "default": 8.0
    },
    {
        "key": "busy_undesignated",
        "name": "Busy Roads (Undesignated)",
        "description": "Arterials without bike infrastructure (feeder-only)",
        "web_icon": "fa-skull-crossbones",
        "ios_icon": "skull",
        "min": 5.0, "max": 50.0, "step": 1.0,
        "default": 15.0
    },
    {
        "key": "sidewalk_forced",
        "name": "Sidewalk on 4+ Lanes",
        "description": "Forced sidewalk walk on 4+ lane roads",
        "web_icon": "fa-ban",
        "ios_icon": "nosign",
        "min": 2.0, "max": 20.0, "step": 1.0,
        "default": 6.0
    },
    {
        "key": "crossing_safe",
        "name": "Safe Crossings",
        "description": "Signalized, beacon-flashing, or bike crossings",
        "web_icon": "fa-traffic-light",
        "ios_icon": "traffic.light.fill",
        "min": 0.5, "max": 3.0, "step": 0.1,
        "default": 1.0
    },
    {
        "key": "crossing_unsafe",
        "name": "Unsignalized Crossings",
        "description": "Unmarked or non-signalized busy street crossings",
        "web_icon": "fa-triangle-exclamation",
        "ios_icon": "exclamationmark.triangle.fill",
        "min": 1.0, "max": 10.0, "step": 0.5,
        "default": 6.0
    },
    {
        "key": "stress_low",
        "name": "Low Stress Modifier",
        "description": "Additional multiplier applied to streets matching Low Traffic Stress overlay",
        "web_icon": "fa-heart-circle-check",
        "ios_icon": "heart.text.square.fill",
        "min": 0.5, "max": 1.5, "step": 0.1,
        "default": 0.7
    },
    {
        "key": "stress_high",
        "name": "High Stress Modifier",
        "description": "Additional penalty applied to streets matching High Traffic Stress overlay",
        "web_icon": "fa-circle-exclamation",
        "ios_icon": "exclamationmark.circle.fill",
        "min": 1.0, "max": 10.0, "step": 0.5,
        "default": 2.0
    },
    {
        "key": "offstreet_multiuse",
        "name": "Multi-Use Path Modifier",
        "description": "Additional multiplier applied to off-street Multi-Use Paths",
        "web_icon": "fa-tree-city",
        "ios_icon": "tree.fill",
        "min": 0.5, "max": 1.5, "step": 0.1,
        "default": 0.8
    },
    {
        "key": "ebike_restricted",
        "name": "E-Bike Prohibited Penalty",
        "description": "Additional penalty applied if e-bikes are prohibited on the path",
        "web_icon": "fa-bolt-lightning",
        "ios_icon": "bolt.fill",
        "min": 1.0, "max": 10.0, "step": 0.5,
        "default": 1.0
    },
    {
        "key": "hill_penalty",
        "name": "Hill Avoidance",
        "description": "Uphill penalty strength for steep grades (>3% and >6%); 0 ignores hills",
        "web_icon": "fa-mountain",
        "ios_icon": "mountain.2.fill",
        "min": 0.0, "max": 3.0, "step": 0.25,
        "default": 1.0
    },
    {
        "key": "signed_bike_route",
        "name": "Signed Bike Routes",
        "description": "Modest preference bonus for OSM signed bicycle routes (LCN / RCN / NCN)",
        "web_icon": "fa-signs-post",
        "ios_icon": "signpost.right.fill",
        "min": 0.7, "max": 1.2, "step": 0.05,
        "default": 0.9
    }
]

ROUTE_PRESETS = [
    {
        "name": "Park Playgrounds",
        "desc": "Choose a playground destination from your current location",
        "start": [],
        "end": [],
        "waypoints": [],
        "route_type": "playgrounds",
        "region": "boulder"
    },
    {
        "name": "Boulder Loops B-180",
        "desc": "12 mi scenic loop (Valmont Park)",
        "start": [40.030, -105.234],
        "end": [40.030, -105.234],
        "waypoints": [
            {"lat": 40.033, "lon": -105.253, "name": "", "kind": "via"},
            {"lat": 40.038, "lon": -105.263, "name": "", "kind": "via"},
            {"lat": 40.028, "lon": -105.281, "name": "", "kind": "via"},
            {"lat": 40.028, "lon": -105.283, "name": "", "kind": "via"},
            {"lat": 40.021, "lon": -105.291, "name": "", "kind": "via"},
            {"lat": 40.015, "lon": -105.292, "name": "", "kind": "via"},
            {"lat": 40.014, "lon": -105.275, "name": "", "kind": "via"},
            {"lat": 40.015, "lon": -105.253, "name": "", "kind": "via"},
        ],
        "route_type": "b180",
        "region": "boulder"
    },
    {
        "name": "Boulder Loops B-360",
        "desc": "24 mi grand loop (Valmont Park)",
        "start": [40.030, -105.234],
        "end": [40.030, -105.234],
        "waypoints": [
            {"lat": 40.034, "lon": -105.225, "name": "", "kind": "via"},
            {"lat": 40.052, "lon": -105.207, "name": "", "kind": "via"},
            {"lat": 40.054, "lon": -105.228, "name": "", "kind": "via"},
            {"lat": 40.040, "lon": -105.249, "name": "", "kind": "via"},
            {"lat": 40.046, "lon": -105.265, "name": "", "kind": "via"},
            {"lat": 40.060, "lon": -105.275, "name": "", "kind": "via"},
            {"lat": 40.039, "lon": -105.289, "name": "", "kind": "via"},
            {"lat": 40.028, "lon": -105.289, "name": "", "kind": "via"},
            {"lat": 40.015, "lon": -105.292, "name": "", "kind": "via"},
            {"lat": 39.998, "lon": -105.283, "name": "", "kind": "via"},
            {"lat": 39.991, "lon": -105.263, "name": "", "kind": "via"},
            {"lat": 39.986, "lon": -105.238, "name": "", "kind": "via"},
            {"lat": 39.981, "lon": -105.233, "name": "", "kind": "via"},
            {"lat": 39.998, "lon": -105.228, "name": "", "kind": "via"},
            {"lat": 40.030, "lon": -105.210, "name": "", "kind": "via"},
        ],
        "route_type": "b360",
        "region": "boulder"
    },
    {
        "name": "Broomfield Commons Tour",
        "desc": "2.8 mi paved trail loop around Broomfield County Commons Park",
        "start": [39.93577, -105.05090],
        "end": [39.93577, -105.05090],
        "waypoints": [
            {"lat": 39.93486, "lon": -105.03598, "name": "", "kind": "via"},
            {"lat": 39.92907, "lon": -105.04047, "name": "", "kind": "via"},
            {"lat": 39.93046, "lon": -105.05112, "name": "", "kind": "via"},
        ],
        "route_type": "broomfield_loop",
        "region": "broomfield"
    },
    {
        "name": "Broomfield Big Dry Creek Greenway",
        "desc": "11.2 mi low-stress trail loop via Interlocken, Commons & Sheridan Underpass",
        "start": [39.927, -105.080],
        "end": [39.927, -105.080],
        "waypoints": [
            {"lat": 39.9255, "lon": -105.0595, "name": "", "kind": "via"},
            {"lat": 39.9145, "lon": -105.0525, "name": "", "kind": "via"},
            {"lat": 39.91025, "lon": -105.08812, "name": "", "kind": "via"},
            {"lat": 39.9300, "lon": -105.1060, "name": "", "kind": "via"},
        ],
        "route_type": "broomfield_loop",
        "region": "broomfield"
    },
    {
        "name": "US-36 Bikeway: Boulder to Broomfield",
        "desc": "13.5 mi paved corridor via Superior & Interlocken",
        "start": [40.0085, -105.2435],
        "end": [39.927, -105.080],
        "waypoints": [],
        "route_type": "us36_corridor",
        "region": UNIFIED_GRAPH_ID
    },
    {
        "name": "Boulder to Louisville & Lafayette",
        "desc": "12 mi scenic corridor via Davidson Mesa & Coal Creek Trail",
        "start": [39.9985, -105.2470],
        "end": [39.9945, -105.0895],
        "waypoints": [
            {"lat": 39.97809, "lon": -105.16642, "name": "Davidson Mesa", "kind": "via"},
            {"lat": 39.9780, "lon": -105.1325, "name": "Coal Creek Trail", "kind": "via"},
        ],
        "route_type": "corridor_loop",
        "region": UNIFIED_GRAPH_ID
    },
    {
        "name": "Lafayette to Erie via Coal Creek",
        "desc": "7 mi paved trail corridor north to Old Town Erie",
        "start": [39.9945, -105.0895],
        "end": [40.0503, -105.0500],
        "waypoints": [],
        "route_type": "corridor_loop",
        "region": UNIFIED_GRAPH_ID
    }
]

@app.route("/api/config", methods=["GET"])
def get_config():
    """Get the full list of dynamic configuration presets, sliders metadata, and supported regions."""
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    config_payload = {
        "weights": WEIGHTS_METADATA,
        "presets": ROUTE_PRESETS,
        "default_region": DEFAULT_REGION_ID,
        "unified_routing": True,
        "graph_id": UNIFIED_GRAPH_ID,
        "service_bbox": list(UNIFIED_SERVICE_BBOX),
        "regions": {
            r_id: {
                "id": r_id,
                "name": config["name"],
                "display_order": config.get("display_order", idx),
                "bbox": config["bbox"],
                "center": config["center"],
                "default_zoom": config["default_zoom"],
                "capabilities": config["capabilities"],
            }
            for idx, (r_id, config) in enumerate(REGIONS.items())
        },
        **get_map_config_metadata(request),
    }
    try:
        resp = requests.get(f"{pb_url}/api/collections/global_configs/records", timeout=2)
        if resp.status_code == 200:
            data = resp.json()
            items = data.get("items", [])
            configs_dict = {item.get("key"): item.get("value") for item in items if "key" in item and "value" in item}
            
            weights = configs_dict.get("weights")
            if isinstance(weights, list) and weights:
                existing_keys = {item.get("key") for item in weights if isinstance(item, dict)}
                merged_weights = list(weights)
                for meta in WEIGHTS_METADATA:
                    if meta["key"] not in existing_keys:
                        merged_weights.append(meta)
                config_payload["weights"] = merged_weights
    except Exception as e:
        print(f"[-] Failed to fetch config from PocketBase: {e}. Falling back to default config.")
        
    return jsonify(config_payload)


@app.route("/api/crossings", methods=["GET"])
def get_crossings():
    """Get all crossing nodes on 4+ lane roads or safe crossings in the network for the specified region."""
    region_id = request.args.get("region", UNIFIED_GRAPH_ID)
    if not region_graphs.is_valid_region(region_id):
        return jsonify({"error": f"Invalid region: {region_id}"}), 400

    graph = region_graphs.graph_for(region_id)
    if _is_rust_graph(graph):
        return jsonify(graph.crossings())

    nodes = nodes_by_region.get(region_id) or nodes_by_region.get(UNIFIED_GRAPH_ID, {})
    four_lane_nodes = four_lane_nodes_by_region.get(region_id) or four_lane_nodes_by_region.get(UNIFIED_GRAPH_ID, set())
    safe_crossing_nodes = safe_crossings_by_region.get(region_id) or safe_crossings_by_region.get(UNIFIED_GRAPH_ID, set())
    kept_osm_ids = None
    if graph is not None:
        kept_osm_ids = set()
        for gn in graph.nodes():
            base = str(gn).split("_", 1)[0]
            try:
                kept_osm_ids.add(int(base))
            except ValueError:
                kept_osm_ids.add(gn)
    
    crossings_list = []
    for nid, ndata in nodes.items():
        if kept_osm_ids is not None and nid not in kept_osm_ids:
            continue
        tags = ndata.get("tags", {})
        highway = tags.get("highway", "")
        if highway == "crossing" or highway == "traffic_signals":
            if nid in four_lane_nodes or nid in safe_crossing_nodes:
                lat = ndata["lat"]
                lon = ndata["lon"]
                
                # Classify type (mirrors Rust builder.rs)
                # Only classify as bike_signal when OSM explicitly tags a bicycle-specific signal
                # OR when a signalized crossing matches an explicitly ground-verified bike signal.
                verified_bike_signal_intersections = (
                    (40.019194, -105.279034, 25.0),  # 13th St & Spruce St (Boulder)
                    (40.016138, -105.277974, 25.0),  # 13th St & Canyon Blvd (Boulder)
                )
                crossing_val = tags.get("crossing", "")
                ts_val = tags.get("traffic_signals", "")
                has_signal = (
                    highway == "traffic_signals"
                    or crossing_val in ["traffic_signals", "toucan", "pelican", "pegasus", "controlled"]
                    or tags.get("crossing:signals") == "yes"
                    or tags.get("crossing:signals:pedestrian") == "yes"
                )
                is_verified_bike_signal = has_signal and any(
                    math.hypot((lon - vlon) * 111320.0 * math.cos(math.radians(vlat)), (lat - vlat) * 110540.0) <= vrad
                    for vlat, vlon, vrad in verified_bike_signal_intersections
                )
                has_explicit_bike_signal = (
                    crossing_val == "toucan"
                    or ts_val in ["cyclist_crossing", "bicycle_crossing"]
                    or tags.get("crossing:signals:bicycle") == "yes"
                    or tags.get("traffic_signals:bicycle") == "yes"
                    or tags.get("bicycle:signal") == "yes"
                    or tags.get("signal:bicycle") == "yes"
                    or is_verified_bike_signal
                )
                has_flash = tags.get("flashing_lights") in ["yes", "button"]
                enhanced = ndata.get("crossing_enhanced_type")

                if nid in safe_crossing_nodes:
                    if has_explicit_bike_signal:
                        crossing_type = "bike_signal"
                        desc = "Dedicated Bike Signal"
                    elif has_signal:
                        crossing_type = "stop_light"
                        desc = "Signalized Crossing (Enhanced Type E)" if enhanced == "E" else "Signalized Crossing (Stop Light)"
                    elif has_flash or enhanced in ["D", "E"]:
                        crossing_type = "flashing_beacon"
                        if enhanced == "E":
                            desc = "Hybrid Beacon Crossing (HAWK · Type E)"
                        elif enhanced == "D":
                            desc = "Flashing Beacon Crossing (RRFB · Type D)"
                        elif enhanced:
                            desc = f"Flashing Beacon Crossing (Enhanced Type {enhanced})"
                        else:
                            desc = "Flashing Beacon Crossing"
                    else:
                        crossing_type = "crosswalk"
                        if enhanced == "B":
                            desc = "Enhanced Crosswalk · Refuge Island (Type B)"
                        elif enhanced:
                            desc = f"Enhanced Marked Crosswalk (Type {enhanced})"
                        else:
                            desc = "Marked Crosswalk"
                else:
                    crossing_type = "crosswalk"
                    desc = f"Enhanced Crosswalk (Type {enhanced})" if enhanced else "Unsignalized Crosswalk"
                    
                major_road_count = int(ndata.get("crossing_major_roads") or (1 if nid in four_lane_nodes else 0))
                max_speed_mph = int(ndata.get("crossing_max_speed_mph") or 0)
                road_names = list(ndata.get("crossing_road_names") or [])
                severity, quality_color = compute_crossing_quality(crossing_type, major_road_count, max_speed_mph)
                crossings_list.append({
                    "id": nid,
                    "lat": lat,
                    "lon": lon,
                    "crossing_type": crossing_type,
                    "description": desc,
                    "severity": severity,
                    "quality_color": quality_color,
                    "major_road_count": major_road_count,
                    "max_speed_mph": max_speed_mph,
                    "road_names": road_names,
                    "tags": tags
                })
                
    return jsonify(crossings_list)

_unified_playgrounds_cache = None
_unified_playgrounds_cache_key = None


def _playgrounds_source_version_key():
    """Return a version tuple reflecting mtime/size of all configured GIS and OSM playground inputs."""
    paths = [
        *iter_configured_source_files(UNIFIED_GRAPH_CONFIG, "playgrounds_cache_file", "playgrounds_cache_files"),
        *(UNIFIED_GRAPH_CONFIG.get("place_cache_files") or []),
    ]
    key = []
    for path in paths:
        if not path:
            continue
        try:
            st = os.stat(path)
            key.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            key.append((path, None, None))
    return tuple(key)


_PLAYGROUND_CITY_TO_REGION = {
    "boulder": "boulder",
    "gunbarrel": "boulder",
    "niwot": "boulder",
    "broomfield": "broomfield",
    "louisville": "louisville_lafayette",
    "lafayette": "louisville_lafayette",
    "superior": "superior",
    "erie": "erie",
    "westminster": "westminster",
    "northglenn": "thornton_northglenn",
    "thornton": "thornton_northglenn",
    "federal heights": "thornton_northglenn",
    "arvada": "arvada",
    "golden": "golden",
    "wheat ridge": "lakewood",
    "lakewood": "lakewood",
    "edgewater": "lakewood",
    "denver": "denver",
    "commerce city": "brighton_commerce_city",
    "brighton": "brighton_commerce_city",
    "henderson": "brighton_commerce_city",
    "aurora": "aurora",
    "englewood": "englewood",
    "sheridan": "englewood",
    "littleton": "littleton",
    "columbine valley": "littleton",
    "bow mar": "littleton",
    "greenwood village": "greenwood_village",
    "cherry hills village": "greenwood_village",
    "centennial": "centennial",
    "highlands ranch": "highlands_ranch",
    "lone tree": "highlands_ranch",
    "longmont": "longmont",
    "lyons": "longmont",
    "niwot": "longmont",
    "hygiene": "longmont",
    "mead": "longmont",
    "firestone": "longmont",
    "frederick": "longmont",
    "dacono": "longmont",
    "berthoud": "loveland_berthoud",
    "loveland": "loveland_berthoud",
    "johnstown": "loveland_berthoud",
    "campion": "loveland_berthoud",
}


def _infer_playground_region(lat, lon, tags=None, source_region=None):
    """Map a playground coordinate/source to its named Front Range region ID."""
    if source_region and source_region in REGIONS:
        bbox = REGIONS[source_region].get("bbox")
        if not bbox or len(bbox) != 4:
            return source_region
        south, west, north, east = bbox
        if south <= lat <= north and west <= lon <= east:
            return source_region

    city = infer_front_range_city(lat, lon, tags=tags)
    if city:
        mapped = _PLAYGROUND_CITY_TO_REGION.get(city.strip().lower())
        if mapped and mapped in REGIONS:
            return mapped

    matches = []
    for rid, rcfg in REGIONS.items():
        bbox = rcfg.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        south, west, north, east = bbox
        if south <= lat <= north and west <= lon <= east:
            area = abs(north - south) * abs(east - west)
            matches.append((area, rid))
    if matches:
        matches.sort()
        return matches[0][1]
    return None


def _extract_osm_playgrounds(place_cache_files, existing_results):
    """Extract named OSM leisure=playground entries and deduplicate near GIS playgrounds.

    Returns (osm_results, had_error).
    """
    osm_results = []
    had_error = False
    seen_coords = [(r["lat"], r["lon"]) for r in existing_results]
    for path in place_cache_files:
        if not path:
            continue
        if not os.path.exists(path):
            had_error = True
            continue
        try:
            with open(path, "r") as f:
                data = json.load(f)
        except Exception as e:
            print(f"Error reading place cache {os.path.basename(path)} for playgrounds: {e}")
            had_error = True
            continue
        for el in data.get("elements", []):
            tags = el.get("tags") or {}
            if tags.get("leisure") != "playground":
                continue
            name = (tags.get("name") or "").strip()
            if not name:
                continue
            lat = el.get("lat") if el.get("lat") is not None else (el.get("center") or {}).get("lat")
            lon = el.get("lon") if el.get("lon") is not None else (el.get("center") or {}).get("lon")
            if lat is None or lon is None:
                continue
            lat, lon = float(lat), float(lon)
            if any(haversine_distance((lat, lon), existing) < 100.0 for existing in seen_coords):
                continue
            seen_coords.append((lat, lon))
            city = infer_front_range_city(lat, lon, tags=tags)
            region = _infer_playground_region(lat, lon, tags=tags)
            entry = {"name": name, "lat": lat, "lon": lon}
            if region:
                entry["region"] = region
            if city:
                entry["city"] = city
            osm_results.append(entry)
    return osm_results, had_error


def get_unified_playgrounds():
    """Return merged GIS + OSM playgrounds across the unified Boulder-Broomfield service area."""
    global _unified_playgrounds_cache, _unified_playgrounds_cache_key
    source_key = _playgrounds_source_version_key()
    if _unified_playgrounds_cache is not None and _unified_playgrounds_cache_key == source_key:
        return _unified_playgrounds_cache

    from collections import Counter
    results = []
    had_error = False
    gis_files = iter_configured_source_files(UNIFIED_GRAPH_CONFIG, "playgrounds_cache_file", "playgrounds_cache_files")
    gis_file_region_counts = Counter(
        os.path.abspath(cfg["playgrounds_cache_file"])
        for cfg in REGIONS.values()
        if cfg.get("playgrounds_cache_file")
    )
    gis_file_to_region = {
        os.path.abspath(cfg["playgrounds_cache_file"]): rid
        for rid, cfg in REGIONS.items()
        if cfg.get("playgrounds_cache_file")
        and gis_file_region_counts[os.path.abspath(cfg["playgrounds_cache_file"])] == 1
    }
    gis_features = []
    for path in gis_files:
        if not os.path.exists(path):
            had_error = True
            continue
        source_region = gis_file_to_region.get(os.path.abspath(path))
        try:
            with open(path, "r") as f:
                for feat in json.load(f).get("features", []):
                    gis_features.append((feat, source_region))
        except Exception as e:
            print(f"Error reading GIS playgrounds cache {os.path.basename(path)}: {e}")
            had_error = True

    try:
        playgrounds = []
        for f, source_region in gis_features:
            prop = f.get("properties", {})
            geom = f.get("geometry", {})
            if prop.get("PLAYTYPE") == "Park Playground" and geom and geom.get("type") in {"Polygon", "Point"}:
                playgrounds.append((f, source_region))

        park_counts = Counter(f["properties"].get("PROPNAME", "") for f, _ in playgrounds)
        for f, source_region in playgrounds:
            prop = f["properties"]
            park_name = prop.get("PROPNAME", "Unnamed Park")
            play_name = prop.get("NAME", "Unnamed Playground")
            geom = f["geometry"]
            if geom.get("type") == "Point":
                lon, lat = geom["coordinates"][:2]
            else:
                coords = geom["coordinates"][0]
                lat, lon = calculate_centroid(coords)

            if park_counts[park_name] == 1:
                display_name = park_name
            else:
                words_to_remove = set(w.lower() for w in park_name.split())
                words_to_remove.update(["playground", "park", "community"])
                play_words = play_name.split()
                unique_words = [w for w in play_words if w.lower() not in words_to_remove]
                suffix = " ".join(unique_words) or "Playground"
                display_name = f"{park_name} ({suffix})"

            region = _infer_playground_region(lat, lon, source_region=source_region)
            city = infer_front_range_city(lat, lon)
            if source_region and region == source_region:
                mapped_city_region = _PLAYGROUND_CITY_TO_REGION.get((city or "").strip().lower())
                if mapped_city_region != source_region:
                    city = REGIONS[source_region]["name"]

            entry = {"name": display_name, "lat": lat, "lon": lon}
            if region:
                entry["region"] = region
            if city:
                entry["city"] = city
            results.append(entry)
    except Exception as e:
        print(f"Error processing GIS playgrounds: {e}")
        had_error = True

    osm_playgrounds, osm_error = _extract_osm_playgrounds(UNIFIED_GRAPH_CONFIG.get("place_cache_files", []), results)
    had_error = had_error or osm_error
    results.extend(osm_playgrounds)
    results.sort(key=lambda x: x["name"])
    if not had_error:
        _unified_playgrounds_cache = results
        _unified_playgrounds_cache_key = source_key
    return results


def get_playgrounds_for_region(region_id=UNIFIED_GRAPH_ID):
    """Return all unified playgrounds, or filter to a single named Front Range region."""
    playgrounds = get_unified_playgrounds()
    if not region_id or region_id == UNIFIED_GRAPH_ID:
        return playgrounds
    return [pg for pg in playgrounds if pg.get("region") == region_id]


@app.route("/api/playgrounds", methods=["GET"])
def get_playgrounds():
    """Get processed playground locations across the unified area (or filtered if requested)."""
    region_id = request.args.get("region", UNIFIED_GRAPH_ID)
    if not region_graphs.is_valid_region(region_id):
        return jsonify({"error": f"Invalid region: {region_id}"}), 400
    try:
        return jsonify(get_playgrounds_for_region(region_id))
    except Exception:
        return jsonify([]), 200

_bike_routes_json_cache = {}
BIKE_ROUTES_CACHE_CONTROL = "public, max-age=3600, stale-while-revalidate=86400"
BIKE_ROUTES_FULL_CACHE_CONTROL = "public, max-age=300"


def _compute_payload_etag(payload_str):
    digest = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()[:24]
    return f'"{digest}"'


def _normalize_etag_token(token):
    cleaned = (token or "").strip()
    if cleaned.startswith("W/") or cleaned.startswith("w/"):
        cleaned = cleaned[2:].strip()
    return cleaned


def _etag_matches_if_none_match(header_value, etag):
    if not header_value or not etag:
        return False
    target = _normalize_etag_token(etag)
    for part in header_value.split(","):
        candidate = part.strip()
        if candidate == "*":
            return True
        if _normalize_etag_token(candidate) == target:
            return True
    return False


def _build_cached_json_response(payload_str, etag, cache_control):
    headers = {
        "ETag": etag,
        "Cache-Control": cache_control,
        "Vary": "Accept-Encoding",
    }
    if _etag_matches_if_none_match(request.headers.get("If-None-Match"), etag):
        return Response(status=304, headers=headers)
    return Response(payload_str, mimetype="application/json", headers=headers)


_bike_routes_full_cache = {}
_bike_routes_full_cache_lock = threading.Lock()


def _get_cached_full_bike_routes(region_id):
    with _bike_routes_full_cache_lock:
        cached = _bike_routes_full_cache.get(region_id)
    if cached is not None:
        return cached
    built = build_bike_routes_geojson(region_id, simplify=False, store=False)
    with _bike_routes_full_cache_lock:
        _bike_routes_full_cache[region_id] = built
    return built


@app.route("/api/bike-routes", methods=["GET"])
def get_bike_routes():
    """API endpoint to get the compiled, lightweight official bike routes GeoJSON for the unified network."""
    region_id = request.args.get("region", UNIFIED_GRAPH_ID)
    detail = request.args.get("detail", "simplified")
    if not region_graphs.is_valid_region(region_id):
        return jsonify({"error": f"Invalid region: {region_id}"}), 400

    if detail == "full":
        target = UNIFIED_GRAPH_ID if UNIFIED_GRAPH_ID in bike_routes_geojson_by_region else region_id
        full_geojson = _get_cached_full_bike_routes(target)
        payload = json.dumps(full_geojson, separators=(",", ":"))
        return _build_cached_json_response(payload, _compute_payload_etag(payload), BIKE_ROUTES_FULL_CACHE_CONTROL)

    geojson = bike_routes_geojson_by_region.get(region_id) or bike_routes_geojson_by_region.get(UNIFIED_GRAPH_ID)
    if geojson is None:
        return Response(
            '{"type":"FeatureCollection","features":[]}',
            mimetype="application/json",
            headers={"Cache-Control": "no-cache", "Vary": "Accept-Encoding"},
        )

    cache_key = id(geojson)
    cached_entry = _bike_routes_json_cache.get(cache_key)
    if cached_entry is None:
        payload_str = geojson if isinstance(geojson, str) else json.dumps(geojson, separators=(",", ":"))
        cached_entry = (payload_str, _compute_payload_etag(payload_str))
        _bike_routes_json_cache.clear()
        _bike_routes_json_cache[cache_key] = cached_entry

    cached_payload, etag = cached_entry
    return _build_cached_json_response(cached_payload, etag, BIKE_ROUTES_CACHE_CONTROL)

# Simple CORS support for development
@app.after_request
def add_cors_headers(response):
    if request.path.startswith("/internal/"):
        return response
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, If-None-Match, X-Client-Source, X-Client-Session-Id, X-Client-Event-Id, X-Guest-Id, X-Guest-Token"
    response.headers["Access-Control-Expose-Headers"] = "ETag, X-Total-Count, X-Page, X-Per-Page, X-Total-Pages"
    response.headers["Access-Control-Allow-Methods"] = "POST, GET, PATCH, PUT, DELETE, OPTIONS"
    return response

@app.route("/api/pocketbase-status", methods=["GET"])
def pocketbase_status():
    """Check status of PocketBase connection."""
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    try:
        resp = requests.get(f"{pb_url}/api/health", timeout=2)
        if resp.status_code == 200:
            return jsonify({
                "status": "connected",
                "url": pb_url,
                "health": resp.json()
            })
        else:
            return jsonify({
                "status": "error",
                "url": pb_url,
                "code": resp.status_code,
                "message": "PocketBase did not return 200 OK"
            }), 500
    except Exception as e:
        return jsonify({
            "status": "disconnected",
            "url": pb_url,
            "error": str(e)
        }), 500

@app.route("/api/graph-status", methods=["GET"])
def graph_status():
    """Report routing graph build state for polling/debugging of unified and named areas."""
    status_dict = {UNIFIED_GRAPH_ID: get_graph_build_status(UNIFIED_GRAPH_ID)}
    for r_id in REGIONS:
        status_dict[r_id] = get_graph_build_status(r_id)
    return jsonify(status_dict)

@app.route("/api/health", methods=["GET"])
def api_health():
    """Report default or requested region readiness while including all region states."""
    region_id = request.args.get("region", DEFAULT_REGION_ID)
    if not region_graphs.is_valid_region(region_id):
        return region_error("invalid_region", f"Unknown routing region: {region_id}", requested_region=region_id)
    region_status = get_graph_build_status(region_id)
    all_statuses = {UNIFIED_GRAPH_ID: get_graph_build_status(UNIFIED_GRAPH_ID)}
    for r_id in REGIONS:
        all_statuses[r_id] = get_graph_build_status(r_id)
    http_status = 200 if region_status["ready"] else 503
    return jsonify({
        "status": "ok" if region_status["ready"] else region_status["state"],
        "region": region_id,
        "unified_routing": True,
        "graph": region_status,
        "regions": all_statuses,
    }), http_status

def get_auth_user_id(auth_header):
    if not auth_header:
        return None
    if is_scoped_api_token(auth_header):
        return None
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    try:
        resp = requests.post(f"{pb_url}/api/collections/users/auth-refresh", headers={"Authorization": auth_header}, timeout=2)
        if resp.status_code == 200:
            user_data = resp.json()
            return user_data.get("record", {}).get("id")
    except Exception as e:
        print(f"Error validating token with PocketBase: {e}")
    return None

def get_navigation_import_user_id(auth_header):
    if not auth_header:
        return None
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    if is_scoped_api_token(auth_header):
        user_id, _ = authenticate_scoped_api_token(
            pb_url,
            auth_header,
            required_scope=DEFAULT_API_TOKEN_SCOPE,
            requests_mod=requests,
        )
        return user_id
    return get_auth_user_id(auth_header)

def clamp_number(value, minimum, maximum):
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return max(minimum, min(maximum, numeric))

def normalize_place_query(value):
    return re.sub(r"\s+", " ", str(value or "").strip().lower())

def escape_pocketbase_filter_value(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"')

def get_request_source(default="backend"):
    source = request.headers.get("X-Client-Source") or request.args.get("source") or default
    source = str(source or default).strip().lower()
    if source not in {"backend", "web", "ios"}:
        return default
    return source

def request_auth_user_id():
    return get_auth_user_id(request.headers.get("Authorization"))

def client_analytics_fields(data=None):
    data = data if isinstance(data, dict) else {}
    return {
        "client_session_id": request.headers.get("X-Client-Session-Id") or data.get("client_session_id"),
        "client_event_id": request.headers.get("X-Client-Event-Id") or data.get("client_event_id"),
    }

def clean_optional_text(value, max_length=500):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:max_length]

def clean_optional_number(value):
    try:
        if value is None or value == "":
            return None
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return numeric

def clean_optional_json(value):
    return value if isinstance(value, (dict, list)) else None

def compact_route_metadata(segments):
    type_counts = {}
    names = []
    for segment in segments[:500]:
        seg_type = segment.get("type") or "unknown"
        type_counts[seg_type] = type_counts.get(seg_type, 0) + 1
        name = clean_optional_text(segment.get("name"), 120)
        if name and name not in names and len(names) < 20:
            names.append(name)
    return {
        "segment_type_counts": type_counts,
        "sample_street_names": names,
    }

def write_pocketbase_analytics(collection, payload):
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    metric_collection = collection if collection in METRIC_ANALYTICS_COLLECTIONS else "other"
    try:
        resp = requests.post(
            f"{pb_url}/api/collections/{collection}/records",
            json=payload,
            timeout=3
        )
        if resp.status_code >= 400:
            print(f"[-] Analytics write failed for {collection}: {resp.status_code} {resp.text[:300]}")
            analytics_writes_total.labels(metric_collection, "error").inc()
            return False
        analytics_writes_total.labels(metric_collection, "ok").inc()
        return True
    except Exception as e:
        print(f"[-] Analytics write failed for {collection}: {e}")
        analytics_writes_total.labels(metric_collection, "error").inc()
        return False

def record_place_search_event(query, limit=None, result_count=None, target=None, selected_place=None, metadata=None, source=None):
    normalized_query = normalize_place_query(query)
    if not normalized_query:
        return False
    selected_place = selected_place if isinstance(selected_place, dict) else {}
    resolved_source = source or get_request_source("backend")
    cleaned_result_count = clean_optional_number(result_count)
    payload = {
        "source": resolved_source,
        "target": clean_optional_text(target, 40),
        "query": clean_optional_text(query, 500) or normalized_query,
        "normalized_query": normalized_query,
        "limit": clean_optional_number(limit),
        "result_count": cleaned_result_count,
        "selected_place_id": clean_optional_text(selected_place.get("id"), 120),
        "selected_place_name": clean_optional_text(selected_place.get("name"), 300),
        "metadata": clean_optional_json(metadata),
        "occurred_at": utc_now_iso(),
        **client_analytics_fields(metadata),
    }
    user_id = request_auth_user_id()
    auth_mode = "user" if user_id else "guest"
    if user_id:
        payload["user"] = user_id
    else:
        payload["guest_owner_hash"] = get_guest_owner_hash()
    if payload["selected_place_id"] or payload["selected_place_name"]:
        outcome = "selected"
    elif cleaned_result_count is not None and cleaned_result_count <= 0:
        outcome = "empty"
    else:
        outcome = "results"
    place_searches_total.labels(
        normalize_metric_source(resolved_source),
        outcome,
        normalize_metric_search_target(target),
        auth_mode,
    ).inc()
    return write_pocketbase_analytics("place_search_events", payload)

def record_route_analytics_event(event_type, data=None, source=None):
    data = data if isinstance(data, dict) else {}
    resolved_source = source or get_request_source("backend")
    metadata_payload = clean_optional_json(data.get("metadata"))
    raw_region = clean_optional_text(data.get("region"), 40)
    normalized_region = raw_region.lower() if raw_region and raw_region.lower() in VALID_REGION_IDS else None
    if normalized_region:
        if isinstance(metadata_payload, dict):
            metadata_payload = {**metadata_payload, "region": normalized_region}
        elif metadata_payload is None:
            metadata_payload = {"region": normalized_region}

    payload = {
        "source": resolved_source,
        "event_type": clean_optional_text(event_type, 80) or "route_event",
        "route_type": clean_optional_text(data.get("route_type"), 80),
        "route_id": clean_optional_text(data.get("route_id"), 120),
        "start_lat": clean_optional_number(data.get("start_lat")),
        "start_lon": clean_optional_number(data.get("start_lon")),
        "end_lat": clean_optional_number(data.get("end_lat")),
        "end_lon": clean_optional_number(data.get("end_lon")),
        "waypoint_count": clean_optional_number(data.get("waypoint_count")),
        "total_length_meters": clean_optional_number(data.get("total_length_meters")),
        "total_weight": clean_optional_number(data.get("total_weight")),
        "segment_count": clean_optional_number(data.get("segment_count")),
        "start_point_name": clean_optional_text(data.get("start_point_name"), 300),
        "end_point_name": clean_optional_text(data.get("end_point_name"), 300),
        "weights": clean_optional_json(data.get("weights")),
        "offsets": clean_optional_json(data.get("offsets")),
        "metadata": metadata_payload,
        "occurred_at": clean_optional_text(data.get("occurred_at"), 80) or utc_now_iso(),
        **client_analytics_fields(data),
    }
    user_id = request_auth_user_id()
    auth_mode = "user" if user_id else "guest"
    if user_id:
        payload["user"] = user_id
    else:
        payload["guest_owner_hash"] = get_guest_owner_hash()
    analytics_events_total.labels(
        normalize_metric_route_event(payload["event_type"]),
        normalize_metric_source(resolved_source),
        normalize_metric_route_type(payload["route_type"]),
        auth_mode,
    ).inc()
    if payload["event_type"] == "route_created":
        metric_region = normalized_region or "unknown"
        if payload["total_length_meters"] is not None and payload["total_length_meters"] >= 0:
            route_distance_meters.labels(
                metric_region,
                normalize_metric_route_type(payload["route_type"]),
            ).observe(payload["total_length_meters"])
        if payload["waypoint_count"] is not None and payload["waypoint_count"] >= 0:
            route_waypoints_histogram.labels(metric_region).observe(payload["waypoint_count"])
    return write_pocketbase_analytics("route_analytics_events", payload)

def place_record_to_api(record):
    return {
        "id": record.get("id"),
        "name": record.get("name") or "",
        "type": record.get("type") or "place",
        "lat": record.get("lat"),
        "lng": record.get("lng"),
        "source": record.get("source") or "osm"
    }

PLACE_TYPE_PRIORITY = {
    "playground": 5,
    "park": 8,
    "pedestrian": 10,
    "trailhead": 12,
    "path": 14,
    "cycleway": 16,
    "footway": 18,
    "bus_stop": 25,
    "restaurant": 30,
    "cafe": 30,
    "library": 30,
    "school": 35,
    "university": 35,
    "peak": 40,
    "secondary": 70,
    "tertiary": 75,
    "residential": 80,
    "unclassified": 82,
    "service": 90,
    "proposed": 95,
}

def place_type_priority(place_type):
    return PLACE_TYPE_PRIORITY.get(str(place_type or "").lower(), 60)

def place_match_score(record, query, ref_coord=None):
    name = normalize_place_query(record.get("name", ""))
    score = 0.0
    if record.get("_fuzzy_score") is not None:
        score -= float(record.get("_fuzzy_score") or 0) * 75
    if name == query:
        score -= 100
    elif name.startswith(query):
        score -= 50
    elif f" {query}" in name:
        score -= 25
    score += place_type_priority(record.get("type"))
    if ref_coord is not None:
        try:
            lat = float(record.get("lat"))
            lng = float(record.get("lng"))
            dist_km = haversine_distance(ref_coord, (lat, lng)) / 1000.0
            # Smoothly favor places near the active map viewport without overriding strong name matches
            score += min(dist_km, 25.0) * 1.4
        except (TypeError, ValueError):
            pass
    score += min(len(name), 80) / 100.0
    return score

FRONT_RANGE_LOCALITY_ZONES = (
    ("Niwot", (40.088, -105.200, 40.105, -105.125)),
    ("Gunbarrel", (40.050, -105.215, 40.088, -105.155)),
    ("Boulder", (39.955, -105.300, 40.105, -105.185)),
    ("Superior", (39.905, -105.195, 39.962, -105.138)),
    ("Louisville", (39.960, -105.178, 40.015, -105.114)),
    ("Lafayette", (39.960, -105.114, 40.025, -105.055)),
    ("Erie", (40.025, -105.125, 40.105, -104.980)),
    ("Erie", (40.015, -105.055, 40.025, -104.980)),
    ("Broomfield", (39.914, -105.138, 39.960, -104.980)),
    ("Broomfield", (39.900, -105.138, 39.914, -105.080)),
    ("Broomfield", (39.960, -105.055, 40.015, -104.980)),
    ("Northglenn", (39.878, -105.015, 39.914, -104.930)),
    ("Westminster", (39.850, -105.140, 39.914, -105.015)),
    ("Commerce City", (39.790, -104.960, 39.850, -104.880)),
    ("Thornton", (39.840, -105.015, 39.960, -104.880)),
    ("Arvada", (39.775, -105.195, 39.875, -105.035)),
    ("Golden", (39.710, -105.265, 39.790, -105.155)),
    ("Wheat Ridge", (39.750, -105.155, 39.790, -105.053)),
    ("Lakewood", (39.660, -105.170, 39.750, -105.053)),
    ("Sheridan", (39.635, -105.053, 39.665, -105.008)),
    ("Englewood", (39.628, -105.008, 39.675, -104.960)),
    ("Cherry Hills Village", (39.625, -104.960, 39.660, -104.918)),
    ("Greenwood Village", (39.595, -104.965, 39.640, -104.865)),
    ("Littleton", (39.565, -105.080, 39.635, -104.965)),
    ("Highlands Ranch", (39.520, -105.060, 39.565, -104.900)),
    ("Lone Tree", (39.520, -104.900, 39.565, -104.840)),
    ("Centennial", (39.555, -104.980, 39.605, -104.800)),
    ("Aurora", (39.595, -104.880, 39.775, -104.700)),
    ("Commerce City", (39.775, -104.960, 39.920, -104.700)),
    ("Brighton", (39.920, -104.880, 40.040, -104.700)),
    ("Northglenn", (39.875, -105.010, 39.920, -104.950)),
    ("Thornton", (39.850, -105.010, 39.990, -104.870)),
    ("Lyons", (40.200, -105.300, 40.250, -105.220)),
    ("Longmont", (40.100, -105.220, 40.230, -104.960)),
    ("Berthoud", (40.270, -105.170, 40.340, -104.980)),
    ("Loveland", (40.340, -105.220, 40.420, -104.930)),
    ("Denver", (39.650, -105.053, 39.800, -104.880)),
)

FRONT_RANGE_LOCALITY_CENTERS = (
    ("Boulder", (40.0150, -105.2705)),
    ("Gunbarrel", (40.0680, -105.1850)),
    ("Niwot", (40.1000, -105.1700)),
    ("Superior", (39.9460, -105.1620)),
    ("Louisville", (39.9778, -105.1319)),
    ("Lafayette", (39.9936, -105.0897)),
    ("Erie", (40.0503, -105.0500)),
    ("Broomfield", (39.9205, -105.0867)),
    ("Westminster", (39.8850, -105.0550)),
    ("Northglenn", (39.8955, -104.9872)),
    ("Thornton", (39.8680, -104.9719)),
    ("Arvada", (39.8028, -105.0875)),
    ("Golden", (39.7555, -105.2211)),
    ("Wheat Ridge", (39.7661, -105.0772)),
    ("Lakewood", (39.7047, -105.0814)),
    ("Denver", (39.7392, -104.9903)),
    ("Englewood", (39.6478, -104.9878)),
    ("Sheridan", (39.6469, -105.0253)),
    ("Littleton", (39.6133, -105.0166)),
    ("Cherry Hills Village", (39.6417, -104.9594)),
    ("Greenwood Village", (39.6172, -104.9508)),
    ("Centennial", (39.5807, -104.8772)),
    ("Highlands Ranch", (39.5539, -104.9694)),
    ("Lone Tree", (39.5314, -104.8953)),
    ("Aurora", (39.7100, -104.8100)),
    ("Commerce City", (39.8083, -104.9339)),
    ("Brighton", (39.9853, -104.8205)),
    ("Longmont", (40.1672, -105.1019)),
    ("Lyons", (40.2247, -105.2714)),
    ("Berthoud", (40.3083, -105.0811)),
    ("Loveland", (40.3978, -105.0750)),
)


def format_place_type_label(place_type):
    raw = str(place_type or "place").strip().replace("_", " ")
    if not raw:
        return "Place"
    return " ".join(word.capitalize() for word in raw.split())


def infer_front_range_city(lat, lon, tags=None):
    """Return a readable Front Range town/city label for a place coordinate."""
    if isinstance(tags, dict):
        addr_city = str(tags.get("addr:city") or "").strip()
        if addr_city:
            return addr_city
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(lat) or not math.isfinite(lon):
        return None
    if not is_within_unified_service_bbox(lat, lon):
        return None
    for city_name, (south, west, north, east) in FRONT_RANGE_LOCALITY_ZONES:
        if south <= lat <= north and west <= lon <= east:
            return city_name
    nearest_city = min(
        FRONT_RANGE_LOCALITY_CENTERS,
        key=lambda item: haversine_distance((lat, lon), item[1]),
    )[0]
    return nearest_city


def _extract_tags_dict(record):
    tags = record.get("tags")
    if isinstance(tags, dict):
        return tags
    return None


def _build_place_subtitle(place_type, city):
    type_label = format_place_type_label(place_type)
    if city:
        return f"{type_label} · {city}"
    return type_label


def _merge_cluster_tags(cluster, record):
    tags = _extract_tags_dict(record)
    if tags and tags.get("addr:city") and not (cluster.get("tags") or {}).get("addr:city"):
        cluster["tags"] = tags


def _cluster_to_autocomplete_item(item):
    count = item["count"]
    avg_lat = item["lat_total"] / count
    avg_lng = item["lng_total"] / count
    city = infer_front_range_city(avg_lat, avg_lng, tags=item.get("tags"))
    return {
        "id": item["id"],
        "name": item["name"],
        "type": item["type"],
        "lat": avg_lat,
        "lng": avg_lng,
        "source": item["source"],
        "match_count": count,
        "city": city,
        "subtitle": _build_place_subtitle(item["type"], city),
    }


def _create_place_cluster(record, name, lat, lng, score):
    return {
        "id": record.get("id"),
        "name": name,
        "type": record.get("type") or "place",
        "lat_total": lat,
        "lng_total": lng,
        "count": 1,
        "source": record.get("source") or "osm",
        "score": score,
        "tags": _extract_tags_dict(record),
    }


def _update_place_cluster(cluster, record, lat, lng, score):
    cluster["lat_total"] += lat
    cluster["lng_total"] += lng
    cluster["count"] += 1
    _merge_cluster_tags(cluster, record)
    if score < cluster["score"]:
        cluster["id"] = record.get("id")
        cluster["type"] = record.get("type") or cluster["type"]
        cluster["source"] = record.get("source") or cluster["source"]
        cluster["score"] = score


def aggregate_place_records(records, query, limit, ref_coord=None):
    clusters_by_name = {}
    for record in records:
        name = str(record.get("name") or "").strip()
        lat = record.get("lat")
        lng = record.get("lng")
        if not name or lat is None or lng is None:
            continue
        try:
            lat = float(lat)
            lng = float(lng)
        except (TypeError, ValueError):
            continue

        name_key = normalize_place_query(name)
        score = place_match_score(record, query, ref_coord=ref_coord)
        clusters = clusters_by_name.setdefault(name_key, [])

        # Merge only nearby duplicate OSM/GIS entries (<= 400m) so same-named places in
        # different towns (e.g. Boulder vs Broomfield Community Park) stay distinct.
        matched_cluster = None
        for cluster in clusters:
            c_lat = cluster["lat_total"] / cluster["count"]
            c_lng = cluster["lng_total"] / cluster["count"]
            if haversine_distance((c_lat, c_lng), (lat, lng)) <= 400.0:
                matched_cluster = cluster
                break

        if matched_cluster is None:
            clusters.append(_create_place_cluster(record, name, lat, lng, score))
            continue

        _update_place_cluster(matched_cluster, record, lat, lng, score)

    results = [
        _cluster_to_autocomplete_item(item)
        for clusters in clusters_by_name.values()
        for item in clusters
    ]

    results.sort(key=lambda item: (
        place_match_score(item, query, ref_coord=ref_coord),
        normalize_place_query(item.get("name", ""))
    ))
    return results[:limit]

def fuzzy_place_score(query, search_name):
    query = normalize_place_query(query)
    search_name = normalize_place_query(search_name)
    if not query or not search_name:
        return 0.0
    name_parts = [search_name]
    name_parts.extend(part for part in re.split(r"[^a-z0-9]+", search_name) if part)
    return max(difflib.SequenceMatcher(None, query, part).ratio() for part in name_parts)

def fetch_fuzzy_place_candidates(pb_url, query):
    candidates = []
    page = 1
    per_page = 500
    while page <= 20:
        resp = requests.get(
            f"{pb_url}/api/collections/places/records",
            params={
                "page": page,
                "perPage": per_page,
                "sort": "search_name",
            },
            timeout=8
        )
        if resp.status_code != 200:
            return [], resp
        data = resp.json()
        for record in data.get("items", []):
            score = fuzzy_place_score(query, record.get("search_name") or record.get("name") or "")
            if score >= 0.72:
                candidates.append({**record, "_fuzzy_score": score})
        if page >= int(data.get("totalPages") or 1):
            break
        page += 1

    candidates.sort(key=lambda record: (
        -float(record.get("_fuzzy_score", 0)),
        place_type_priority(record.get("type")),
        normalize_place_query(record.get("name", ""))
    ))
    return candidates[:250], None

@app.route("/api/autocomplete", methods=["GET"])
def autocomplete_places():
    query = normalize_place_query(request.args.get("q", ""))
    if len(query) < 2:
        return jsonify([])

    limit = clamp_number(request.args.get("limit", 10), 1, 25) or 10
    ref_coord = None
    lat_param = clean_optional_number(request.args.get("lat"))
    lng_param = clean_optional_number(request.args.get("lng") or request.args.get("lon"))
    if lat_param is not None and lng_param is not None and -90 <= lat_param <= 90 and -180 <= lng_param <= 180:
        ref_coord = (lat_param, lng_param)
    else:
        region_param = str(request.args.get("region") or "").strip().lower()
        if region_param in REGIONS:
            ref_coord = tuple(REGIONS[region_param]["center"])
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    escaped_query = escape_pocketbase_filter_value(query)

    try:
        resp = requests.get(
            f"{pb_url}/api/collections/places/records",
            params={
                "filter": f'search_name ~ "{escaped_query}"',
                "sort": "search_name",
                "perPage": max(int(limit) * 30, 100),
            },
            timeout=5
        )
        if resp.status_code == 404:
            return jsonify({"error": "Places collection has not been migrated yet."}), 503
        if resp.status_code != 200:
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code

        records = resp.json().get("items", [])
        if not records:
            records, fuzzy_resp = fetch_fuzzy_place_candidates(pb_url, query)
            if fuzzy_resp is not None:
                return jsonify({"error": f"PocketBase returned {fuzzy_resp.status_code}: {fuzzy_resp.text}"}), fuzzy_resp.status_code
        results = aggregate_place_records(records, query, int(limit), ref_coord=ref_coord)
        record_place_search_event(
            query,
            limit=limit,
            result_count=len(results),
            target=request.args.get("target"),
            metadata={"request_path": "/api/autocomplete"},
            source=get_request_source("backend")
        )
        return jsonify(results), 200
    except Exception as e:
        return jsonify({"error": f"Failed to fetch autocomplete places: {e}"}), 500

# Landmark priorities for coordinates-to-place resolving (lower = higher priority / more recognizable)
LANDMARK_PRIORITIES = {
    "park": 1.0,
    "playground": 1.0,
    "trailhead": 1.0,
    "peak": 1.1,
    "viewpoint": 1.2,
    "cafe": 1.2,
    "pub": 1.2,
    "bar": 1.2,
    "restaurant": 1.3,
    "fast_food": 1.3,
    "library": 1.3,
    "university": 1.4,
    "school": 1.4,
    "community_centre": 1.4,
    "place_of_worship": 1.5,
    "bus_stop": 1.8,
    "bicycle_rental": 2.0,
    "fuel": 2.0,
    "parking": 2.5,
    "drinking_water": 3.0,
    "toilets": 4.0,
    "shelter": 4.0,
    "bench": 5.0,
    "bicycle_parking": 5.0,
}

@app.route("/api/nearest-place", methods=["GET"])
def get_nearest_place():
    try:
        lat_val = request.args.get("lat")
        lng_val = request.args.get("lng") or request.args.get("lon")
        
        if not lat_val or not lng_val:
            return jsonify({"error": "Missing lat or lng query parameters"}), 400
            
        lat = float(lat_val)
        lng = float(lng_val)
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid lat or lng values"}), 400

    return jsonify(resolve_nearest_place(lat, lng)), 200

def resolve_nearest_place(lat, lng, pb_url=None):
    """Resolve a coordinate to the same weighted place used by the public API."""
    pb_url = pb_url or os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")

    # Try query bounding boxes of increasing sizes: 500m (~0.005), 1.5km (~0.015), 5km (~0.05)
    deltas = [0.005, 0.015, 0.05]
    records = []
    
    for delta in deltas:
        min_lat = lat - delta
        max_lat = lat + delta
        min_lng = lng - delta
        max_lng = lng + delta
        
        try:
            resp = requests.get(
                f"{pb_url}/api/collections/places/records",
                params={
                    "filter": f"lat >= {min_lat} && lat <= {max_lat} && lng >= {min_lng} && lng <= {max_lng}",
                    "perPage": 200
                },
                timeout=5
            )
            if resp.status_code == 200:
                records = resp.json().get("items", [])
                if records:
                    break
        except Exception as e:
            print(f"[-] Error querying PocketBase for nearest place (delta={delta}): {e}")
            
    # If still no records, query a small sample of the database as fallback
    if not records:
        try:
            resp = requests.get(
                f"{pb_url}/api/collections/places/records",
                params={"perPage": 50},
                timeout=5
            )
            if resp.status_code == 200:
                records = resp.json().get("items", [])
        except Exception as e:
            print(f"[-] Error querying PocketBase fallback: {e}")
            
    if not records:
        return {
            "place": None,
            "display_name": f"near {lat:.6f}, {lng:.6f}"
        }
        
    closest_place = None
    min_score = float("inf")
    closest_distance = float("inf")
    
    for record in records:
        try:
            p_lat = float(record.get("lat"))
            p_lng = float(record.get("lng"))
        except (ValueError, TypeError):
            continue
            
        dist = haversine_distance((lat, lng), (p_lat, p_lng))
        p_type = str(record.get("type") or "").lower()
        
        # Apply score penalty for less descriptive places
        multiplier = LANDMARK_PRIORITIES.get(p_type, 1.5)
        score = dist * multiplier
        
        if score < min_score:
            min_score = score
            closest_place = record
            closest_distance = dist
            
    if closest_place and closest_distance <= 5000:
        name = closest_place.get("name") or "Unknown Landmark"
        return {
            "place": {
                "id": closest_place.get("id"),
                "name": name,
                "type": closest_place.get("type"),
                "lat": closest_place.get("lat"),
                "lng": closest_place.get("lng"),
                "distance_meters": closest_distance
            },
            "display_name": f"near {name}"
        }
    else:
        return {
            "place": None,
            "display_name": f"near {lat:.6f}, {lng:.6f}"
        }

def resolved_near_name(lat, lng, pb_url=None):
    """Return a persistable nearest-place label, excluding coordinate fallbacks."""
    try:
        resolved = resolve_nearest_place(float(lat), float(lng), pb_url=pb_url)
    except (TypeError, ValueError):
        return None
    return resolved.get("display_name") if resolved.get("place") else None

def navigation_near_names(data, pb_url=None):
    """Fill only missing route endpoint labels so client-provided values remain stable."""
    start_name = clean_optional_text(data.get("start_near_name"), 300)
    end_name = clean_optional_text(data.get("end_near_name"), 300)
    if not start_name:
        start_name = resolved_near_name(data.get("start_lat"), data.get("start_lon"), pb_url=pb_url)
    if not end_name:
        end_name = resolved_near_name(data.get("end_lat"), data.get("end_lon"), pb_url=pb_url)
    return start_name, end_name

@app.route("/api/analytics/place-search", methods=["POST", "OPTIONS"])
def analytics_place_search():
    if request.method == "OPTIONS":
        return "", 200

    data = request.json or {}
    query = data.get("query")
    if not normalize_place_query(query):
        return jsonify({"error": "Missing query"}), 400

    selected_place = data.get("selected_place") if isinstance(data.get("selected_place"), dict) else None
    record_place_search_event(
        query,
        limit=data.get("limit"),
        result_count=data.get("result_count"),
        target=data.get("target"),
        selected_place=selected_place,
        metadata=clean_optional_json(data.get("metadata")),
        source=data.get("source") or get_request_source("web")
    )
    return jsonify({"ok": True}), 202

@app.route("/api/analytics/route-event", methods=["POST", "OPTIONS"])
def analytics_route_event():
    if request.method == "OPTIONS":
        return "", 200

    data = request.json or {}
    event_type = clean_optional_text(data.get("event_type"), 80)
    if not event_type:
        return jsonify({"error": "Missing event_type"}), 400

    allowed_events = {
        "route_rendered",
        "official_route_selected",
        "navigation_started",
        "navigation_ended",
        "route_previewed",
    }
    if event_type not in allowed_events:
        return jsonify({"error": "Unsupported event_type"}), 400

    record_route_analytics_event(event_type, data, source=data.get("source") or get_request_source("web"))
    return jsonify({"ok": True}), 202

def sanitize_route_tuning_payload(data, partial=False):
    """Validate and normalize route tuning profile payloads."""
    if not isinstance(data, dict):
        return None, "Invalid JSON payload"

    payload = {}

    if not partial or "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return None, "Profile name is required"
        payload["name"] = name[:80]

    weight_meta = {item["key"]: item for item in WEIGHTS_METADATA}
    raw_weights = data.get("weights")
    if raw_weights is None and not partial:
        raw_weights = {}
    if raw_weights is not None:
        if not isinstance(raw_weights, dict):
            return None, "weights must be an object"
        weights = {}
        for key, value in raw_weights.items():
            meta = weight_meta.get(key)
            if not meta:
                continue
            numeric = clamp_number(value, float(meta["min"]), float(meta["max"]))
            if numeric is not None:
                weights[key] = numeric
        for key, meta in weight_meta.items():
            if key not in weights and not partial:
                weights[key] = float(meta["default"])
        payload["weights"] = weights

    raw_offsets = data.get("offsets")
    if raw_offsets is None and not partial:
        raw_offsets = {}
    if raw_offsets is not None:
        if not isinstance(raw_offsets, dict):
            return None, "offsets must be an object"
        offsets = {}
        for key, value in raw_offsets.items():
            if not isinstance(key, str):
                continue
            numeric = clamp_number(value, -1000.0, 1000.0)
            if numeric is not None:
                offsets[key[:64]] = numeric
        payload["offsets"] = offsets

    if "is_default" in data:
        payload["is_default"] = bool(data.get("is_default"))
    elif not partial:
        payload["is_default"] = bool(data.get("isDefault", False))

    return payload, None

def route_tuning_record_to_api(record):
    return {
        "id": record.get("id"),
        "name": record.get("name") or "Routing Profile",
        "weights": record.get("weights") or {},
        "offsets": record.get("offsets") or {},
        "is_default": bool(record.get("is_default")),
        "created": record.get("created"),
        "updated": record.get("updated"),
        "user": record.get("user")
    }


def _parse_finite_coordinate(value, min_val, max_val):
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric < min_val or numeric > max_val:
        return None
    return numeric


def sanitize_saved_route_payload(data, partial=False):
    """Validate and normalize saved route payloads."""
    if not isinstance(data, dict):
        return None, "Invalid JSON payload"

    payload = {}

    if not partial or "name" in data:
        name = str(data.get("name") or "").strip()
        if not name:
            return None, "Route name is required"
        payload["name"] = name[:160]

    coord_specs = [
        ("start_lat", -90.0, 90.0),
        ("start_lon", -180.0, 180.0),
        ("end_lat", -90.0, 90.0),
        ("end_lon", -180.0, 180.0),
    ]
    for field, min_val, max_val in coord_specs:
        if not partial or field in data:
            parsed = _parse_finite_coordinate(data.get(field), min_val, max_val)
            if parsed is None:
                return None, f"{field} must be a valid coordinate"
            payload[field] = parsed

    if not partial or "start_point_name" in data:
        payload["start_point_name"] = str(data.get("start_point_name") or "").strip()[:200]

    if not partial or "end_point_name" in data:
        payload["end_point_name"] = str(data.get("end_point_name") or "").strip()[:200]

    if "waypoints" in data or not partial:
        waypoints, wp_error = sanitize_waypoints_list(data.get("waypoints"))
        if wp_error:
            return None, wp_error
        payload["waypoints"] = waypoints

    if not partial or "region" in data:
        payload["region"] = str(data.get("region") or "").strip()[:64]

    if "total_length_meters" in data:
        raw_len = data.get("total_length_meters")
        if raw_len is not None:
            parsed_len = _parse_finite_coordinate(raw_len, 0.0, 1e8)
            if parsed_len is None:
                return None, "total_length_meters must be a non-negative number"
            payload["total_length_meters"] = parsed_len
        elif not partial:
            payload["total_length_meters"] = 0.0
    elif not partial:
        payload["total_length_meters"] = 0.0

    if not partial or "notes" in data:
        payload["notes"] = str(data.get("notes") or "").strip()[:2000]

    if partial and not payload:
        return None, "No updatable fields provided"

    return payload, None


def saved_route_record_to_api(record):
    waypoints = normalize_stored_waypoints(record.get("waypoints"))
    raw_length = record.get("total_length_meters")
    total_length_meters = float(raw_length) if isinstance(raw_length, (int, float)) and math.isfinite(raw_length) else None
    return {
        "id": record.get("id"),
        "name": record.get("name") or "Saved Route",
        "start_lat": record.get("start_lat"),
        "start_lon": record.get("start_lon"),
        "end_lat": record.get("end_lat"),
        "end_lon": record.get("end_lon"),
        "start_point_name": record.get("start_point_name") or "",
        "end_point_name": record.get("end_point_name") or "",
        "waypoints": waypoints,
        "region": record.get("region") or "",
        "total_length_meters": total_length_meters,
        "notes": record.get("notes") or "",
        "created": record.get("created"),
        "updated": record.get("updated"),
        "user": record.get("user")
    }

def sanitize_navigation_route_update_payload(data):
    """Validate and normalize user-editable navigation route fields."""
    if not isinstance(data, dict):
        return None, "Invalid JSON payload"

    payload = {}

    if "display_name" in data:
        display_name = str(data.get("display_name") or "").strip()
        payload["display_name"] = display_name[:120]

    if "notes" in data:
        notes = str(data.get("notes") or "").strip()
        payload["notes"] = notes[:1000]

    if "start_point_name" in data:
        start_point_name = str(data.get("start_point_name") or "").strip()
        if not start_point_name:
            return None, "Start point name cannot be empty"
        payload["start_point_name"] = start_point_name[:120]

    if "end_point_name" in data:
        end_point_name = str(data.get("end_point_name") or "").strip()
        if not end_point_name:
            return None, "End point name cannot be empty"
        payload["end_point_name"] = end_point_name[:120]

    if "status" in data:
        status = str(data.get("status") or "").strip()
        if status not in {"active", "completed", "cancelled", "deleted"}:
            return None, "Invalid route status"
        payload["status"] = status

    return payload, None

def sanitize_home_location_payload(data):
    """Validate and normalize home location coordinates."""
    if not isinstance(data, dict):
        return None, "Invalid JSON payload"

    lat = clamp_number(data.get("lat"), -90.0, 90.0)
    lng = clamp_number(data.get("lng"), -180.0, 180.0)
    if lat is None or lng is None:
        return None, "Home location requires valid lat and lng coordinates"

    return {"lat": lat, "lng": lng}, None

def home_location_record_to_api(record):
    value = record.get("value") or {}
    return {
        "id": record.get("id"),
        "lat": value.get("lat"),
        "lng": value.get("lng"),
        "created": record.get("created"),
        "updated": record.get("updated")
    }

def sanitize_map_layers_payload(data):
    """Validate and normalize persisted map layer preferences."""
    if not isinstance(data, dict):
        return None, "Invalid JSON payload"

    return {
        "show_official_bike_routes": bool(data.get("show_official_bike_routes", False))
    }, None

def map_layers_record_to_api(record):
    value = record.get("value") or {}
    return {
        "id": record.get("id"),
        "show_official_bike_routes": bool(value.get("show_official_bike_routes", False)),
        "created": record.get("created"),
        "updated": record.get("updated")
    }

def get_user_config_record(pb_url, user_id, auth_header, key):
    headers = {"Authorization": auth_header} if auth_header else {}
    resp = requests.get(
        f"{pb_url}/api/collections/user_configs/records",
        headers=headers,
        params={
            "filter": f"user='{user_id}' && key='{key}'",
            "limit": 1
        },
        timeout=5
    )
    if resp.status_code != 200:
        return None, resp
    items = resp.json().get("items", [])
    return (items[0] if items else None), resp

def get_home_location_record(pb_url, user_id, auth_header):
    return get_user_config_record(pb_url, user_id, auth_header, "home_location")

def get_guest_owner_hash():
    guest_id = (request.headers.get("X-Guest-Id") or "").strip()
    guest_token = (request.headers.get("X-Guest-Token") or "").strip()
    if not guest_id or not guest_token or len(guest_id) > 128 or len(guest_token) > 256:
        return None
    return hashlib.sha256(f"{guest_id}:{guest_token}".encode("utf-8")).hexdigest()

def get_navigation_route_for_user(pb_url, route_id, auth_header):
    """Fetch a navigation route and verify account or guest-installation ownership."""
    headers = {"Authorization": auth_header} if auth_header else {}
    try:
        resp = requests.get(
            f"{pb_url}/api/collections/navigation_routes/records/{route_id}",
            headers=headers,
            timeout=5
        )
    except Exception as e:
        return None, None, (jsonify({"error": str(e)}), 500)

    if resp.status_code != 200:
        return None, None, (jsonify({"error": "Route not found"}), 404)

    route = resp.json()
    route_owner = route.get("user")
    guest_owner_hash = route.get("guest_owner_hash")
    user_id = get_auth_user_id(auth_header)

    if auth_header and not user_id:
        return None, None, (jsonify({"error": "Unauthorized"}), 401)

    if route_owner:
        if not user_id:
            return None, None, (jsonify({"error": "Unauthorized"}), 401)
        if route_owner != user_id:
            return None, None, (jsonify({"error": "Forbidden"}), 403)
        return route, user_id, None

    if guest_owner_hash:
        supplied_guest_hash = get_guest_owner_hash()
        if not supplied_guest_hash:
            return None, user_id, (jsonify({"error": "Guest credentials required"}), 401)
        if not hmac.compare_digest(guest_owner_hash, supplied_guest_hash):
            return None, user_id, (jsonify({"error": "Forbidden"}), 403)
        return route, user_id, None

    # Legacy guest routes predate installation credentials. Only an authenticated
    # user with the route ID may claim or delete one during migration.
    if user_id:
        return route, user_id, None
    return None, None, (jsonify({"error": "Guest route ownership unavailable"}), 403)

def clear_other_default_route_tuning_profiles(pb_url, user_id, auth_header, selected_id=None):
    try:
        resp = requests.get(
            f"{pb_url}/api/collections/route_tuning_profiles/records",
            headers={"Authorization": auth_header} if auth_header else {},
            params={
                "filter": f"user='{user_id}' && is_default=true",
                "limit": 200
            },
            timeout=5
        )
        if resp.status_code != 200:
            return
        for item in resp.json().get("items", []):
            if selected_id and item.get("id") == selected_id:
                continue
            requests.patch(
                f"{pb_url}/api/collections/route_tuning_profiles/records/{item.get('id')}",
                json={"is_default": False},
                headers={"Authorization": auth_header} if auth_header else {},
                timeout=5
            )
    except Exception as e:
        print(f"[-] Failed to clear default route tuning profiles: {e}")

@app.route("/api/settings/home", methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"])
def home_location_settings():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)

    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    headers = {"Authorization": auth_header} if auth_header else {}

    try:
        existing, existing_resp = get_home_location_record(pb_url, user_id, auth_header)
        if existing_resp.status_code != 200:
            return jsonify({"error": f"PocketBase returned {existing_resp.status_code}: {existing_resp.text}"}), existing_resp.status_code

        if request.method == "GET":
            if not existing:
                return jsonify({"home": None}), 200
            return jsonify({"home": home_location_record_to_api(existing)}), 200

        if request.method == "DELETE":
            if not existing:
                return jsonify({"home": None}), 200
            resp = requests.delete(
                f"{pb_url}/api/collections/user_configs/records/{existing.get('id')}",
                headers=headers,
                timeout=5
            )
            if resp.status_code not in [200, 204]:
                return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
            return jsonify({"home": None}), 200

        payload, error = sanitize_home_location_payload(request.json or {})
        if error:
            return jsonify({"error": error}), 400

        if request.method == "POST" and existing:
            return jsonify({"error": "Home location already exists"}), 409

        if existing:
            resp = requests.patch(
                f"{pb_url}/api/collections/user_configs/records/{existing.get('id')}",
                json={"value": payload},
                headers=headers,
                timeout=5
            )
        else:
            resp = requests.post(
                f"{pb_url}/api/collections/user_configs/records",
                json={"user": user_id, "key": "home_location", "value": payload},
                headers=headers,
                timeout=5
            )

        if resp.status_code not in [200, 201]:
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code

        return jsonify({"home": home_location_record_to_api(resp.json())}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/settings/map-layers", methods=["GET", "POST", "PATCH", "PUT", "OPTIONS"])
def map_layer_settings():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)

    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    headers = {"Authorization": auth_header} if auth_header else {}

    try:
        existing, existing_resp = get_user_config_record(pb_url, user_id, auth_header, "map_layers")
        if existing_resp.status_code != 200:
            return jsonify({"error": f"PocketBase returned {existing_resp.status_code}: {existing_resp.text}"}), existing_resp.status_code

        if request.method == "GET":
            if not existing:
                return jsonify({"map_layers": None}), 200
            return jsonify({"map_layers": map_layers_record_to_api(existing)}), 200

        payload, error = sanitize_map_layers_payload(request.json or {})
        if error:
            return jsonify({"error": error}), 400

        if request.method == "POST" and existing:
            return jsonify({"error": "Map layer settings already exist"}), 409

        if existing:
            resp = requests.patch(
                f"{pb_url}/api/collections/user_configs/records/{existing.get('id')}",
                json={"value": payload},
                headers=headers,
                timeout=5
            )
        else:
            resp = requests.post(
                f"{pb_url}/api/collections/user_configs/records",
                json={"user": user_id, "key": "map_layers", "value": payload},
                headers=headers,
                timeout=5
            )

        if resp.status_code not in [200, 201]:
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code

        return jsonify({"map_layers": map_layers_record_to_api(resp.json())}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/navigation/start", methods=["POST", "OPTIONS"])
def nav_start():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    data = request.json or {}
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    
    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)

    # A supplied but invalid token represents an expired authenticated session.
    # Do not silently create a guest route that the user cannot later manage.
    if auth_header and not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    guest_owner_hash = None
    if not user_id:
        guest_owner_hash = get_guest_owner_hash()
        if not guest_owner_hash:
            return jsonify({"error": "Guest credentials required"}), 401
    
    import datetime
    now_str = datetime.datetime.utcnow().isoformat() + "Z"
    start_near_name, end_near_name = navigation_near_names(data, pb_url=pb_url)
    waypoints, wp_error = sanitize_waypoints_list(data.get("waypoints"))
    if wp_error:
        return region_error("invalid_waypoints", wp_error)
    try:
        navigation_points = [
            parse_route_point((data.get("start_lat"), data.get("start_lon")), "start"),
            *[parse_route_point(wp, "waypoint", idx) for idx, wp in enumerate(waypoints)],
            parse_route_point((data.get("end_lat"), data.get("end_lon")), "destination"),
        ]
    except ValueError as error:
        return region_error("unsupported_coordinate", str(error))
    region_id, resolution_error = resolve_route_region(navigation_points, data.get("region"))
    if resolution_error:
        code, message, details = resolution_error
        return region_error(code, message, **details)
    
    pb_payload = {
        "region": normalize_persisted_region(region_id),
        "user": user_id,
        "guest_owner_hash": guest_owner_hash,
        "display_name": data.get("display_name"),
        "notes": data.get("notes"),
        "start_lat": data.get("start_lat"),
        "start_lon": data.get("start_lon"),
        "end_lat": data.get("end_lat"),
        "end_lon": data.get("end_lon"),
        "start_point_name": data.get("start_point_name") or "Start Point",
        "end_point_name": data.get("end_point_name") or "Destination",
        "start_near_name": start_near_name,
        "end_near_name": end_near_name,
        "waypoints": waypoints,
        "route_geojson": data.get("route_geojson"),
        "total_length_meters": data.get("total_length_meters", 0),
        "total_estimated_time_seconds": data.get("total_estimated_time_seconds", 0),
        "status": "active",
        "started_at": now_str,
        "device_type": data.get("device_type") or "web",
        "weights": data.get("weights") or {},
        "display_distance_meters": data.get("total_length_meters", 0),
        "display_duration_seconds": data.get("total_estimated_time_seconds", 0),
        "display_average_speed": (
            float(data.get("total_length_meters") or 0.0) / float(data.get("total_estimated_time_seconds") or 0.0)
            if float(data.get("total_estimated_time_seconds") or 0.0) > 0
            else 0.0
        )
    }
    
    try:
        resp = requests.post(f"{pb_url}/api/collections/navigation_routes/records", json=pb_payload, timeout=5)
        if resp.status_code in [200, 201]:
            record = resp.json()
            nav_source = data.get("device_type") or get_request_source("backend")
            navigation_sessions_total.labels(
                "started",
                normalize_metric_source(nav_source),
                "user" if record.get("user") else "guest",
            ).inc()
            record_route_analytics_event("navigation_started", {
                "route_id": record.get("id"),
                "start_lat": record.get("start_lat"),
                "start_lon": record.get("start_lon"),
                "end_lat": record.get("end_lat"),
                "end_lon": record.get("end_lon"),
                "start_point_name": record.get("start_point_name"),
                "end_point_name": record.get("end_point_name"),
                "total_length_meters": record.get("total_length_meters"),
                "weights": record.get("weights"),
                "metadata": {
                    "region": record.get("region"),
                    "device_type": record.get("device_type"),
                    "status": record.get("status"),
                },
                "client_session_id": data.get("client_session_id"),
                "client_event_id": data.get("client_event_id"),
            }, source=nav_source)
            return jsonify({
                "status": "success",
                "route_id": record.get("id"),
                "started_at": record.get("started_at")
            }), 201
        else:
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/navigation/<route_id>/tick", methods=["POST", "OPTIONS"])
def nav_tick(route_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    data = request.json or {}
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    _, _, auth_error = get_navigation_route_for_user(
        pb_url, route_id, request.headers.get("Authorization")
    )
    tick_source = normalize_metric_source(get_request_source("backend"))
    if auth_error:
        navigation_ticks_total.labels(tick_source, "rejected").inc()
        return auth_error
    
    import datetime
    ts = data.get("timestamp") or datetime.datetime.utcnow().isoformat() + "Z"
    
    pb_payload = {
        "route": route_id,
        "lat": data.get("lat"),
        "lon": data.get("lon"),
        "speed": data.get("speed"),
        "direction": data.get("direction"),
        "accuracy": data.get("accuracy"),
        "altitude": data.get("altitude"),
        "timestamp": ts,
        "battery_level": data.get("battery_level")
    }
    
    try:
        resp = requests.post(f"{pb_url}/api/collections/navigation_ticks/records", json=pb_payload, timeout=5)
        if resp.status_code in [200, 201]:
            try:
                route_resp = requests.get(f"{pb_url}/api/collections/navigation_routes/records/{route_id}", timeout=5)
                if route_resp.status_code == 200:
                    route_record = route_resp.json()
                    ticks_resp = requests.get(
                        f"{pb_url}/api/collections/navigation_ticks/records?filter=route='{route_id}'&sort=timestamp&limit=5000",
                        timeout=5
                    )
                    if ticks_resp.status_code == 200:
                        ticks = ticks_resp.json().get("items", [])
                        metrics = calculate_navigation_metrics(route_record, ticks=ticks, status=route_record.get("status"))
                        if route_record.get("status") == "active" and metrics.get("_idle_cutoff_at"):
                            requests.patch(
                                f"{pb_url}/api/collections/navigation_routes/records/{route_id}",
                                json={
                                    "status": "cancelled",
                                    "ended_at": metrics["_idle_cutoff_at"],
                                    **navigation_metrics_payload(metrics)
                                },
                                timeout=5
                            )
            except Exception as e:
                print(f"[-] Error checking idle navigation route {route_id}: {e}")
            navigation_ticks_total.labels(tick_source, "accepted").inc()
            return jsonify({"status": "success"}), 201
        else:
            navigation_ticks_total.labels(tick_source, "rejected").inc()
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        navigation_ticks_total.labels(tick_source, "rejected").inc()
        return jsonify({"error": str(e)}), 500

@app.route("/api/navigation/<route_id>/end", methods=["POST", "OPTIONS"])
def nav_end(route_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    data = request.json or {}
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    route_record, _, auth_error = get_navigation_route_for_user(
        pb_url, route_id, request.headers.get("Authorization")
    )
    if auth_error:
        return auth_error
    
    now_str = data.get("ended_at") or datetime.datetime.utcnow().isoformat() + "Z"
    status = data.get("status") or "completed"
    
    ticks = []
    route_record = route_record or {}
    batched_ticks = data.get("ticks") or []
    try:
        if isinstance(batched_ticks, list):
            for tick in batched_ticks[:5000]:
                if not isinstance(tick, dict):
                    continue
                lat = tick.get("lat")
                lon = tick.get("lon")
                timestamp = tick.get("timestamp")
                if lat is None or lon is None or not timestamp:
                    continue
                pb_tick_payload = {
                    "route": route_id,
                    "lat": lat,
                    "lon": lon,
                    "speed": tick.get("speed"),
                    "direction": tick.get("direction"),
                    "accuracy": tick.get("accuracy"),
                    "altitude": tick.get("altitude"),
                    "timestamp": timestamp,
                    "battery_level": tick.get("battery_level")
                }
                tick_create_resp = requests.post(
                    f"{pb_url}/api/collections/navigation_ticks/records",
                    json=pb_tick_payload,
                    timeout=3
                )
                if tick_create_resp.status_code in [200, 201]:
                    ticks.append(tick_create_resp.json())
        
        ticks_resp = requests.get(f"{pb_url}/api/collections/navigation_ticks/records?filter=route='{route_id}'&sort=timestamp&limit=5000", timeout=5)
        if ticks_resp.status_code == 200:
            ticks = ticks_resp.json().get("items", [])
    except Exception as e:
        print(f"Error fetching ticks for calculations: {e}")
    
    metrics = calculate_navigation_metrics(route_record, ticks=ticks, ended_at=now_str, status=status)
    idle_cutoff_at = metrics.get("_idle_cutoff_at")
    if idle_cutoff_at:
        now_str = idle_cutoff_at
        if status == "active":
            status = "cancelled"
    
    pb_update = {
        "status": status,
        "ended_at": now_str,
        "ended_lat": data.get("ended_lat"),
        "ended_lon": data.get("ended_lon"),
        **navigation_metrics_payload(metrics)
    }
    
    try:
        resp = requests.patch(f"{pb_url}/api/collections/navigation_routes/records/{route_id}", json=pb_update, timeout=5)
        if resp.status_code == 200:
            updated_route = resp.json()
            nav_end_source = route_record.get("device_type") or updated_route.get("device_type") or get_request_source("backend")
            nav_end_event = "cancelled" if status == "cancelled" else "completed"
            navigation_sessions_total.labels(
                nav_end_event,
                normalize_metric_source(nav_end_source),
                "user" if (route_record.get("user") or updated_route.get("user")) else "guest",
            ).inc()
            record_route_analytics_event("navigation_ended", {
                "route_id": route_id,
                "start_lat": route_record.get("start_lat") or updated_route.get("start_lat"),
                "start_lon": route_record.get("start_lon") or updated_route.get("start_lon"),
                "end_lat": route_record.get("end_lat") or updated_route.get("end_lat"),
                "end_lon": route_record.get("end_lon") or updated_route.get("end_lon"),
                "start_point_name": route_record.get("start_point_name") or updated_route.get("start_point_name"),
                "end_point_name": route_record.get("end_point_name") or updated_route.get("end_point_name"),
                "total_length_meters": updated_route.get("total_length_meters") or route_record.get("total_length_meters"),
                "weights": route_record.get("weights") or updated_route.get("weights"),
                "metadata": {
                    "status": status,
                    "ended_lat": data.get("ended_lat"),
                    "ended_lon": data.get("ended_lon"),
                    "actual_distance_meters": metrics.get("actual_distance_meters"),
                    "actual_duration_seconds": metrics.get("actual_duration_seconds"),
                    "tick_count": len(ticks),
                },
                "client_session_id": data.get("client_session_id"),
                "client_event_id": data.get("client_event_id"),
            }, source=nav_end_source)
            return jsonify({
                "status": "success",
                **navigation_metrics_payload(metrics)
            })
        else:
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/navigation/history", methods=["GET"])
def nav_history():
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    
    auth_header = request.headers.get("Authorization")
    user_id = get_navigation_import_user_id(auth_header)

    # An invalid supplied token is an expired/invalid session, not an anonymous
    # history request. Returning [] here makes clients look signed in with an
    # empty account and hides the authentication failure.
    if auth_header and not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        page = max(1, int(request.args.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        raw_per_page = request.args.get("per_page") or request.args.get("limit") or 50
        per_page = max(1, min(500, int(raw_per_page)))
    except (TypeError, ValueError):
        per_page = 50

    url = f"{pb_url}/api/collections/navigation_routes/records"
    params = {"sort": "-started_at", "page": page, "perPage": per_page}
    filter_parts = []
    if user_id:
        filter_parts.append(f'user="{escape_pocketbase_filter_value(user_id)}"')
    else:
        guest_owner_hash = get_guest_owner_hash()
        if not guest_owner_hash:
            return jsonify({"error": "Guest credentials required"}), 401
        route_ids_str = request.args.get("route_ids")
        if route_ids_str:
            route_ids = [rid.strip() for rid in route_ids_str.split(",") if re.fullmatch(r"[A-Za-z0-9]{15}", rid.strip())]
            if not route_ids:
                return jsonify([])
            filter_query = "||".join([f'id="{rid}"' for rid in route_ids])
            filter_parts.append(f'guest_owner_hash="{escape_pocketbase_filter_value(guest_owner_hash)}"&&({filter_query})')
        else:
            filter_parts.append(f'guest_owner_hash="{escape_pocketbase_filter_value(guest_owner_hash)}"')

    source_filter = (request.args.get("source") or "").strip().lower()
    if source_filter:
        if source_filter == "native":
            filter_parts.append('external_source=""')
        else:
            norm_source = normalize_external_source(source_filter)
            if norm_source:
                filter_parts.append(f'external_source="{escape_pocketbase_filter_value(norm_source)}"')

    mode_filter = normalize_transport_mode(request.args.get("mode"))
    if mode_filter:
        filter_parts.append(f'transport_mode="{escape_pocketbase_filter_value(mode_filter)}"')

    params["filter"] = " && ".join(filter_parts)

    try:
        resp = requests.get(url, params=params, timeout=5)
        if resp.status_code == 200:
            payload = resp.json()
            items = payload.get("items", [])
            normalized_items = [route_with_display_metrics(item) for item in items]
            normalized_items.sort(key=route_date_sort_key, reverse=True)
            response = jsonify(normalized_items)
            total_items = payload.get("totalItems", len(normalized_items))
            total_pages = payload.get("totalPages", 1)
            response.headers["X-Total-Count"] = str(total_items)
            response.headers["X-Page"] = str(payload.get("page", page))
            response.headers["X-Per-Page"] = str(payload.get("perPage", per_page))
            response.headers["X-Total-Pages"] = str(total_pages)
            return response
        else:
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/navigation/<route_id>", methods=["GET", "PATCH", "DELETE", "OPTIONS"])
def nav_detail(route_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    auth_header = request.headers.get("Authorization")
    headers = {"Authorization": auth_header} if auth_header else {}
    route, _, auth_error = get_navigation_route_for_user(pb_url, route_id, auth_header)
    if auth_error:
        return auth_error

    if request.method in ["PATCH", "DELETE"]:
        if request.method == "DELETE":
            try:
                tick_resp = requests.get(
                    f"{pb_url}/api/collections/navigation_ticks/records",
                    headers=headers,
                    params={
                        "filter": f"route='{route_id}'",
                        "limit": 5000
                    },
                    timeout=5
                )
                if tick_resp.status_code == 200:
                    for tick in tick_resp.json().get("items", []):
                        requests.delete(
                            f"{pb_url}/api/collections/navigation_ticks/records/{tick.get('id')}",
                            headers=headers,
                            timeout=3
                        )

                resp = requests.delete(
                    f"{pb_url}/api/collections/navigation_routes/records/{route_id}",
                    headers=headers,
                    timeout=5
                )
                if resp.status_code in [200, 204]:
                    return jsonify({"status": "success"})
                return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
            except Exception as e:
                return jsonify({"error": str(e)}), 500

        payload, error = sanitize_navigation_route_update_payload(request.json or {})
        if error:
            return jsonify({"error": error}), 400
        if not payload:
            return jsonify({"error": "No supported fields supplied"}), 400

        try:
            resp = requests.patch(
                f"{pb_url}/api/collections/navigation_routes/records/{route_id}",
                json=payload,
                headers=headers,
                timeout=5
            )
            if resp.status_code == 200:
                return jsonify(route_with_display_metrics(resp.json()))
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    
    try:
        ticks_resp = requests.get(f"{pb_url}/api/collections/navigation_ticks/records?filter=route='{route_id}'&sort=timestamp&limit=5000", timeout=5)
        ticks = []
        if ticks_resp.status_code == 200:
            ticks = sorted_navigation_ticks(ticks_resp.json().get("items", []))
            
        route["ticks"] = ticks
        return jsonify(route_with_display_metrics(route))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/route-tuning-profiles", methods=["GET", "POST", "OPTIONS"])
def route_tuning_profiles():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    headers = {"Authorization": auth_header} if auth_header else {}

    if request.method == "GET":
        try:
            resp = requests.get(
                f"{pb_url}/api/collections/route_tuning_profiles/records",
                headers=headers,
                params={
                    "filter": f"user='{user_id}'",
                    "limit": 200
                },
                timeout=5
            )
            if resp.status_code == 200:
                items = [route_tuning_record_to_api(item) for item in resp.json().get("items", [])]
                items.sort(key=lambda item: (item.get("is_default", False), item.get("updated") or item.get("created") or ""), reverse=True)
                return jsonify(items)
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    data = request.json or {}
    payload, error = sanitize_route_tuning_payload(data, partial=False)
    if error:
        return jsonify({"error": error}), 400
    payload["user"] = user_id

    try:
        if payload.get("is_default"):
            clear_other_default_route_tuning_profiles(pb_url, user_id, auth_header)
        resp = requests.post(
            f"{pb_url}/api/collections/route_tuning_profiles/records",
            json=payload,
            headers=headers,
            timeout=5
        )
        if resp.status_code in [200, 201]:
            return jsonify(route_tuning_record_to_api(resp.json())), 201
        return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/route-tuning-profiles/<profile_id>", methods=["PATCH", "DELETE", "OPTIONS"])
def route_tuning_profile_detail(profile_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    headers = {"Authorization": auth_header} if auth_header else {}

    try:
        existing = requests.get(
            f"{pb_url}/api/collections/route_tuning_profiles/records/{profile_id}",
            headers=headers,
            timeout=5
        )
        if existing.status_code != 200:
            return jsonify({"error": "Profile not found"}), 404
        if existing.json().get("user") != user_id:
            return jsonify({"error": "Forbidden"}), 403

        if request.method == "DELETE":
            resp = requests.delete(
                f"{pb_url}/api/collections/route_tuning_profiles/records/{profile_id}",
                headers=headers,
                timeout=5
            )
            if resp.status_code in [200, 204]:
                return jsonify({"status": "success"})
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code

        payload, error = sanitize_route_tuning_payload(request.json or {}, partial=True)
        if error:
            return jsonify({"error": error}), 400
        if payload.get("is_default"):
            clear_other_default_route_tuning_profiles(pb_url, user_id, auth_header, selected_id=profile_id)

        resp = requests.patch(
            f"{pb_url}/api/collections/route_tuning_profiles/records/{profile_id}",
            json=payload,
            headers=headers,
            timeout=5
        )
        if resp.status_code == 200:
            return jsonify(route_tuning_record_to_api(resp.json()))
        return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/route-tuning-profiles/sync", methods=["POST", "OPTIONS"])
def route_tuning_profiles_sync():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.json or {}
    profiles = data.get("profiles", [])
    if not isinstance(profiles, list):
        return jsonify({"error": "profiles must be a list"}), 400

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    headers = {"Authorization": auth_header} if auth_header else {}
    synced_profiles = []
    deleted_profiles = []

    for profile in profiles:
        local_id = profile.get("local_id") or profile.get("id")
        server_id = profile.get("server_id")
        operation = profile.get("operation") or ("delete" if profile.get("deleted") else "upsert")

        try:
            if operation == "delete":
                if server_id:
                    resp = requests.delete(
                        f"{pb_url}/api/collections/route_tuning_profiles/records/{server_id}",
                        headers=headers,
                        timeout=5
                    )
                    if resp.status_code not in [200, 204, 404]:
                        print(f"[-] Failed to delete route tuning profile {server_id}: {resp.status_code} {resp.text}")
                        continue
                deleted_profiles.append({"local_id": local_id, "server_id": server_id})
                continue

            payload, error = sanitize_route_tuning_payload(profile, partial=False)
            if error:
                print(f"[-] Invalid route tuning profile {local_id}: {error}")
                continue
            payload["user"] = user_id

            if payload.get("is_default"):
                clear_other_default_route_tuning_profiles(pb_url, user_id, auth_header, selected_id=server_id)

            if server_id:
                existing = requests.get(
                    f"{pb_url}/api/collections/route_tuning_profiles/records/{server_id}",
                    headers=headers,
                    timeout=5
                )
                if existing.status_code == 200 and existing.json().get("user") == user_id:
                    resp = requests.patch(
                        f"{pb_url}/api/collections/route_tuning_profiles/records/{server_id}",
                        json=payload,
                        headers=headers,
                        timeout=5
                    )
                else:
                    resp = requests.post(
                        f"{pb_url}/api/collections/route_tuning_profiles/records",
                        json=payload,
                        headers=headers,
                        timeout=5
                    )
            else:
                resp = requests.post(
                    f"{pb_url}/api/collections/route_tuning_profiles/records",
                    json=payload,
                    headers=headers,
                    timeout=5
                )

            if resp.status_code in [200, 201]:
                record = route_tuning_record_to_api(resp.json())
                synced_profiles.append({
                    "local_id": local_id,
                    "server_id": record.get("id"),
                    "profile": record
                })
            else:
                print(f"[-] Failed to sync route tuning profile {local_id}: {resp.status_code} {resp.text}")
        except Exception as e:
            print(f"[-] Error syncing route tuning profile {local_id}: {e}")

    return jsonify({
        "status": "success",
        "synced_profiles": synced_profiles,
        "deleted_profiles": deleted_profiles
    }), 200


@app.route("/api/saved-routes", methods=["GET", "POST", "OPTIONS"])
def saved_routes():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    headers = {"Authorization": auth_header} if auth_header else {}

    if request.method == "GET":
        try:
            all_items = []
            page = 1
            while True:
                resp = requests.get(
                    f"{pb_url}/api/collections/saved_routes/records",
                    headers=headers,
                    params={
                        "filter": f"user='{user_id}'",
                        "page": page,
                        "perPage": 200
                    },
                    timeout=5
                )
                if resp.status_code != 200:
                    return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
                body = resp.json()
                page_items = body.get("items", [])
                all_items.extend(saved_route_record_to_api(item) for item in page_items)
                total_pages = int(body.get("totalPages") or 1)
                if page >= total_pages or not page_items:
                    break
                page += 1
            all_items.sort(key=lambda item: (item.get("updated") or item.get("created") or ""), reverse=True)
            return jsonify(all_items)
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    data = request.json or {}
    payload, error = sanitize_saved_route_payload(data, partial=False)
    if error:
        return jsonify({"error": error}), 400
    payload["user"] = user_id

    try:
        resp = requests.post(
            f"{pb_url}/api/collections/saved_routes/records",
            json=payload,
            headers=headers,
            timeout=5
        )
        if resp.status_code in [200, 201]:
            return jsonify(saved_route_record_to_api(resp.json())), 201
        return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/saved-routes/<saved_route_id>", methods=["PATCH", "DELETE", "OPTIONS"])
def saved_route_detail(saved_route_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    headers = {"Authorization": auth_header} if auth_header else {}

    try:
        existing = requests.get(
            f"{pb_url}/api/collections/saved_routes/records/{saved_route_id}",
            headers=headers,
            timeout=5
        )
        if existing.status_code != 200:
            return jsonify({"error": "Saved route not found"}), 404
        if existing.json().get("user") != user_id:
            return jsonify({"error": "Forbidden"}), 403

        if request.method == "DELETE":
            resp = requests.delete(
                f"{pb_url}/api/collections/saved_routes/records/{saved_route_id}",
                headers=headers,
                timeout=5
            )
            if resp.status_code in [200, 204]:
                return jsonify({"status": "success"})
            return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code

        payload, error = sanitize_saved_route_payload(request.json or {}, partial=True)
        if error:
            return jsonify({"error": error}), 400

        resp = requests.patch(
            f"{pb_url}/api/collections/saved_routes/records/{saved_route_id}",
            json=payload,
            headers=headers,
            timeout=5
        )
        if resp.status_code == 200:
            return jsonify(saved_route_record_to_api(resp.json()))
        return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/saved-routes/sync", methods=["POST", "OPTIONS"])
def saved_routes_sync():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.json or {}
    routes = data.get("routes", [])
    if not isinstance(routes, list):
        return jsonify({"error": "routes must be a list"}), 400

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    headers = {"Authorization": auth_header} if auth_header else {}
    synced_routes = []
    deleted_routes = []

    for item in routes:
        if not isinstance(item, dict):
            continue
        local_id = item.get("local_id") or item.get("id")
        server_id = item.get("server_id")
        operation = item.get("operation") or ("delete" if item.get("deleted") else "upsert")

        try:
            if operation == "delete":
                if server_id:
                    resp = requests.delete(
                        f"{pb_url}/api/collections/saved_routes/records/{server_id}",
                        headers=headers,
                        timeout=5
                    )
                    if resp.status_code not in [200, 204, 404]:
                        print(f"[-] Failed to delete saved route {server_id}: {resp.status_code} {resp.text}")
                        continue
                deleted_routes.append({"local_id": local_id, "server_id": server_id})
                continue

            payload, error = sanitize_saved_route_payload(item, partial=False)
            if error:
                print(f"[-] Invalid saved route {local_id}: {error}")
                continue
            payload["user"] = user_id

            if server_id:
                existing = requests.get(
                    f"{pb_url}/api/collections/saved_routes/records/{server_id}",
                    headers=headers,
                    timeout=5
                )
                if existing.status_code == 200 and existing.json().get("user") == user_id:
                    resp = requests.patch(
                        f"{pb_url}/api/collections/saved_routes/records/{server_id}",
                        json=payload,
                        headers=headers,
                        timeout=5
                    )
                else:
                    resp = requests.post(
                        f"{pb_url}/api/collections/saved_routes/records",
                        json=payload,
                        headers=headers,
                        timeout=5
                    )
            else:
                resp = requests.post(
                    f"{pb_url}/api/collections/saved_routes/records",
                    json=payload,
                    headers=headers,
                    timeout=5
                )

            if resp.status_code in [200, 201]:
                record = saved_route_record_to_api(resp.json())
                synced_routes.append({
                    "local_id": local_id,
                    "server_id": record.get("id"),
                    "route": record
                })
            else:
                print(f"[-] Failed to sync saved route {local_id}: {resp.status_code} {resp.text}")
        except Exception as e:
            print(f"[-] Error syncing saved route {local_id}: {e}")

    return jsonify({
        "status": "success",
        "synced_routes": synced_routes,
        "deleted_routes": deleted_routes
    }), 200


SHARE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_SHARED_PREVIEW_CACHE = OrderedDict()
_SHARED_PREVIEW_CACHE_LOCK = threading.Lock()
_SHARED_PREVIEW_CACHE_MAX = 128
_PREVIEW_RENDER_SEMAPHORE = threading.BoundedSemaphore(4)
_TRUSTED_SHARE_HOSTS = {"bike.lockdev.com"}


def _get_public_origin():
    configured = (os.environ.get("PUBLIC_ORIGIN") or "").strip().rstrip("/")
    if configured.startswith("https://") or configured.startswith("http://"):
        return configured
    raw_host = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip().lower()
    host_only = raw_host.split(":", 1)[0]
    if host_only in _TRUSTED_SHARE_HOSTS:
        return f"https://{raw_host}"
    if host_only in {"localhost", "127.0.0.1"}:
        proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").split(",")[0].strip().lower()
        proto = "https" if proto == "https" else "http"
        return f"{proto}://{raw_host}"
    return "https://bike.lockdev.com"


def _cache_get_preview(key):
    with _SHARED_PREVIEW_CACHE_LOCK:
        val = _SHARED_PREVIEW_CACHE.get(key)
        if val is not None:
            _SHARED_PREVIEW_CACHE.move_to_end(key)
        return val


def _cache_put_preview(key, png_bytes):
    with _SHARED_PREVIEW_CACHE_LOCK:
        _SHARED_PREVIEW_CACHE[key] = png_bytes
        _SHARED_PREVIEW_CACHE.move_to_end(key)
        while len(_SHARED_PREVIEW_CACHE) > _SHARED_PREVIEW_CACHE_MAX:
            _SHARED_PREVIEW_CACHE.popitem(last=False)


def _compute_route_geometry_for_share(start_lat, start_lon, end_lat, end_lon, waypoints=None, weights=None, region_id=None):
    """Best-effort internal route computation for share metadata and preview rendering."""
    try:
        waypoints = waypoints or []
        custom_weights, weights_error = validate_route_weights(weights)
        if weights_error:
            custom_weights = dict(DEFAULT_WEIGHTS)
        route_point_details = [
            parse_route_point((start_lat, start_lon), "start"),
            *[parse_route_point(wp, "waypoint", index) for index, wp in enumerate(waypoints)],
            parse_route_point((end_lat, end_lon), "destination"),
        ]
        resolved_region, resolution_error = resolve_route_region(route_point_details, region_id)
        if resolution_error:
            return [], None, None
        graph = region_graphs.graph_for(resolved_region)
        if graph is None:
            return [], None, None

        route_points = [(pt["lat"], pt["lon"]) for pt in route_point_details]
        if _is_rust_graph(graph):
            rust_res = graph.route(
                route_points,
                {k: float(v) for k, v in custom_weights.items()},
                MAX_ROUTE_SNAP_DISTANCE_METERS,
            )
            if not rust_res.get("ok"):
                return [], None, None
            segments = rust_res["segments"]
            total_length = float(rust_res["total_length_meters"])
        else:
            edge_weight = make_edge_weight(custom_weights)
            min_edge_multiplier = compute_min_edge_multiplier(custom_weights)
            segments = []
            total_length = 0.0
            for p in range(len(route_points) - 1):
                sub_start_node, sub_start_dist = find_nearest_node(graph, route_points[p])
                sub_end_node, sub_end_dist = find_nearest_node(graph, route_points[p + 1])
                if (
                    sub_start_node is None
                    or sub_end_node is None
                    or sub_start_dist > MAX_ROUTE_SNAP_DISTANCE_METERS
                    or sub_end_dist > MAX_ROUTE_SNAP_DISTANCE_METERS
                ):
                    return [], None, None
                heuristic = make_astar_heuristic(graph, sub_end_node, min_edge_multiplier)
                path_nodes = nx.astar_path(graph, source=sub_start_node, target=sub_end_node, heuristic=heuristic, weight=edge_weight)
                for i in range(len(path_nodes) - 1):
                    u, v = path_nodes[i], path_nodes[i + 1]
                    edge_data = graph.get_edge_data(u, v) or {}
                    length = float(edge_data.get("length", 0.0))
                    total_length += length
                    segments.append({
                        "coords": [
                            [graph.nodes[u]["lat"], graph.nodes[u]["lon"]],
                            [graph.nodes[v]["lat"], graph.nodes[v]["lon"]],
                        ],
                        "type": edge_data.get("type", "residential"),
                        "name": edge_data.get("name", "Unnamed Path"),
                        "length": length,
                    })

        elevation_summary, _ = build_route_elevation_data(segments)
        elev_gain = None
        if isinstance(elevation_summary, dict):
            raw_gain = elevation_summary.get("total_ascent_meters") or elevation_summary.get("ascent_meters")
            if isinstance(raw_gain, (int, float)) and math.isfinite(raw_gain):
                elev_gain = float(raw_gain)
        return segments, total_length, elev_gain
    except Exception as e:
        print(f"[-] Share route geometry computation skipped: {e}")
        return [], None, None


def sanitize_shared_route_payload(data):
    """Validate and normalize public shared-route creation payloads."""
    if not isinstance(data, dict):
        return None, "Invalid JSON payload"

    normalized_input = dict(data)
    if not str(normalized_input.get("name") or "").strip():
        start_name = str(normalized_input.get("start_point_name") or "").strip()
        end_name = str(normalized_input.get("end_point_name") or "").strip()
        if start_name and end_name:
            normalized_input["name"] = f"{start_name} to {end_name}"[:160]
        elif end_name:
            normalized_input["name"] = end_name[:160]
        else:
            normalized_input["name"] = "Shared Bike Route"

    payload, error = sanitize_saved_route_payload(normalized_input, partial=False)
    if error:
        return None, error

    raw_weights = data.get("weights")
    if raw_weights is not None:
        if not isinstance(raw_weights, dict):
            return None, "weights must be an object"
        validated_weights, weights_error = validate_route_weights(raw_weights)
        if weights_error:
            return None, weights_error
        payload["weights"] = validated_weights
    else:
        payload["weights"] = {}

    raw_offsets = data.get("offsets")
    if raw_offsets is not None:
        if not isinstance(raw_offsets, dict):
            return None, "offsets must be an object"
        offsets = {}
        for key, value in raw_offsets.items():
            if not isinstance(key, str):
                continue
            numeric = clamp_number(value, -1000.0, 1000.0)
            if numeric is not None:
                offsets[key[:64]] = numeric
        payload["offsets"] = offsets
    else:
        payload["offsets"] = {}

    raw_elev = data.get("elevation_gain_meters")
    if raw_elev is not None:
        parsed_elev = _parse_finite_coordinate(raw_elev, 0.0, 1e6)
        if parsed_elev is None:
            return None, "elevation_gain_meters must be a non-negative number"
        payload["elevation_gain_meters"] = parsed_elev
    else:
        payload["elevation_gain_meters"] = 0.0

    return payload, None


def shared_route_record_to_api(record, base_origin=None):
    token = record.get("share_token") or ""
    waypoints = normalize_stored_waypoints(record.get("waypoints"))
    raw_length = record.get("total_length_meters")
    total_length_meters = float(raw_length) if isinstance(raw_length, (int, float)) and math.isfinite(raw_length) and raw_length > 0 else None
    raw_elev = record.get("elevation_gain_meters")
    elevation_gain_meters = float(raw_elev) if isinstance(raw_elev, (int, float)) and math.isfinite(raw_elev) and raw_elev > 0 else None
    origin = (base_origin or "").rstrip("/")
    share_url = f"{origin}/?share={token}" if origin and token else f"/?share={token}"
    preview_url = f"{origin}/api/shared-routes/{token}/preview.png" if origin and token else f"/api/shared-routes/{token}/preview.png"
    return {
        "share_token": token,
        "share_url": share_url,
        "preview_image_url": preview_url,
        "name": record.get("name") or "Shared Bike Route",
        "start_lat": record.get("start_lat"),
        "start_lon": record.get("start_lon"),
        "end_lat": record.get("end_lat"),
        "end_lon": record.get("end_lon"),
        "start_point_name": record.get("start_point_name") or "",
        "end_point_name": record.get("end_point_name") or "",
        "waypoints": waypoints,
        "region": record.get("region") or "",
        "weights": record.get("weights") if isinstance(record.get("weights"), dict) else {},
        "offsets": record.get("offsets") if isinstance(record.get("offsets"), dict) else {},
        "total_length_meters": total_length_meters,
        "elevation_gain_meters": elevation_gain_meters,
        "notes": record.get("notes") or "",
        "created": record.get("created"),
    }


def _fetch_shared_route_record(pb_url, share_token):
    if not SHARE_TOKEN_RE.match(share_token or ""):
        return None, 400
    resp = requests.get(
        f"{pb_url}/api/collections/shared_routes/records",
        params={
            "filter": f"share_token='{share_token}'",
            "perPage": 1,
        },
        timeout=5,
    )
    if resp.status_code != 200:
        return None, resp.status_code
    items = resp.json().get("items") or []
    if not items:
        return None, 404
    return items[0], 200


@app.route("/api/shared-routes", methods=["POST", "OPTIONS"])
def shared_routes():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    data = request.json or {}
    payload, error = sanitize_shared_route_payload(data)
    if error:
        return jsonify({"error": error}), 400

    # Always prefer authoritative server-computed distance & elevation when graph is ready
    _, computed_len, computed_elev = _compute_route_geometry_for_share(
        payload["start_lat"],
        payload["start_lon"],
        payload["end_lat"],
        payload["end_lon"],
        waypoints=payload.get("waypoints"),
        weights=payload.get("weights") or None,
        region_id=payload.get("region") or None,
    )
    if computed_len:
        payload["total_length_meters"] = round(computed_len, 1)
    if computed_elev is not None:
        payload["elevation_gain_meters"] = round(computed_elev, 1)

    payload["share_token"] = secrets.token_urlsafe(12)
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")

    try:
        resp = requests.post(
            f"{pb_url}/api/collections/shared_routes/records",
            json=payload,
            timeout=5,
        )
        if resp.status_code in [200, 201]:
            return jsonify(shared_route_record_to_api(resp.json(), base_origin=_get_public_origin())), 201
        return jsonify({"error": f"PocketBase returned {resp.status_code}: {resp.text}"}), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/shared-routes/<share_token>", methods=["GET", "OPTIONS"])
def shared_route_detail(share_token):
    if request.method == "OPTIONS":
        return jsonify({}), 200

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    try:
        record, status = _fetch_shared_route_record(pb_url, share_token)
        if status == 400:
            return jsonify({"error": "Invalid share token"}), 400
        if status == 404 or not record:
            return jsonify({"error": "Shared route not found"}), 404
        if status != 200:
            return jsonify({"error": f"PocketBase returned {status}"}), status
        resp = jsonify(shared_route_record_to_api(record, base_origin=_get_public_origin()))
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/shared-routes/<share_token>/preview.png", methods=["GET", "HEAD"])
def shared_route_preview(share_token):
    if not SHARE_TOKEN_RE.match(share_token or ""):
        return jsonify({"error": "Invalid share token"}), 400

    cache_key = f"token:{share_token}"
    png_bytes = _cache_get_preview(cache_key)
    if png_bytes is None:
        pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
        try:
            record, status = _fetch_shared_route_record(pb_url, share_token)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
        if status == 404 or not record:
            return jsonify({"error": "Shared route not found"}), 404
        if status != 200:
            return jsonify({"error": f"PocketBase returned {status}"}), status

        if not _PREVIEW_RENDER_SEMAPHORE.acquire(timeout=5):
            return jsonify({"error": "Preview renderer busy, please retry"}), 503
        try:
            route = shared_route_record_to_api(record)
            segments, computed_len, computed_elev = _compute_route_geometry_for_share(
                route["start_lat"],
                route["start_lon"],
                route["end_lat"],
                route["end_lon"],
                waypoints=route["waypoints"],
                weights=route["weights"] or None,
                region_id=route["region"] or None,
            )
            png_bytes = render_route_preview_png(
                name=route["name"],
                start_lat=route["start_lat"],
                start_lon=route["start_lon"],
                end_lat=route["end_lat"],
                end_lon=route["end_lon"],
                start_point_name=route["start_point_name"],
                end_point_name=route["end_point_name"],
                waypoints=route["waypoints"],
                segments=segments,
                total_length_meters=computed_len or route["total_length_meters"],
                elevation_gain_meters=computed_elev or route["elevation_gain_meters"],
            )
            if segments:
                _cache_put_preview(cache_key, png_bytes)
        finally:
            _PREVIEW_RENDER_SEMAPHORE.release()

    headers = {
        "Content-Type": "image/png",
        "Content-Length": str(len(png_bytes)),
        "Cache-Control": "public, max-age=86400, immutable",
    }
    if request.method == "HEAD":
        return Response(b"", status=200, headers=headers)
    return Response(png_bytes, status=200, headers=headers)


def _parse_lat_lon_query_param(raw):
    if not raw:
        return None
    parts = str(raw).split(",")
    if len(parts) != 2:
        return None
    lat = _parse_finite_coordinate(parts[0].strip(), -90.0, 90.0)
    lon = _parse_finite_coordinate(parts[1].strip(), -180.0, 180.0)
    if lat is None or lon is None:
        return None
    return lat, lon


def _parse_compact_weights_param(raw):
    if not raw:
        return None
    parsed = {}
    for pair in str(raw).split(",")[:24]:
        if ":" not in pair:
            continue
        k, v = pair.split(":", 1)
        k = k.strip()
        if not k:
            continue
        try:
            num = float(v.strip())
        except ValueError:
            continue
        if math.isfinite(num):
            parsed[k] = num
    if not parsed:
        return None
    validated, err = validate_route_weights(parsed)
    return None if err else validated


@app.route("/api/route-preview.png", methods=["GET", "HEAD"])
def stateless_route_preview():
    start = _parse_lat_lon_query_param(request.args.get("start"))
    end = _parse_lat_lon_query_param(request.args.get("end"))
    if not start or not end:
        return jsonify({"error": "Valid start and end query coordinates are required"}), 400

    name = str(request.args.get("name") or "").strip()[:160]
    start_name = str(request.args.get("sn") or "").strip()[:200]
    end_name = str(request.args.get("en") or "").strip()[:200]
    region = str(request.args.get("region") or "").strip()[:64] or None
    custom_weights = _parse_compact_weights_param(request.args.get("w"))
    waypoints = []
    raw_wp = str(request.args.get("wp") or "").strip()
    if raw_wp:
        for item in raw_wp.split(";")[:MAX_ROUTE_WAYPOINTS]:
            parsed = _parse_lat_lon_query_param(item)
            if parsed:
                waypoints.append({"lat": parsed[0], "lon": parsed[1], "name": "", "kind": "stop"})

    if not name:
        if start_name and end_name:
            name = f"{start_name} to {end_name}"[:160]
        elif end_name:
            name = end_name[:160]
        else:
            name = "Shared Bike Route"

    weights_sig = ",".join(f"{k}:{v}" for k, v in sorted((custom_weights or {}).items()))
    cache_key = f"stateless:{start[0]:.5f},{start[1]:.5f}:{end[0]:.5f},{end[1]:.5f}:{name}:{start_name}:{end_name}:{raw_wp}:{region or ''}:{weights_sig}"
    png_bytes = _cache_get_preview(cache_key)
    if png_bytes is None:
        if not _PREVIEW_RENDER_SEMAPHORE.acquire(timeout=5):
            return jsonify({"error": "Preview renderer busy, please retry"}), 503
        try:
            segments, computed_len, computed_elev = _compute_route_geometry_for_share(
                start[0], start[1], end[0], end[1],
                waypoints=waypoints,
                weights=custom_weights,
                region_id=region,
            )
            png_bytes = render_route_preview_png(
                name=name,
                start_lat=start[0],
                start_lon=start[1],
                end_lat=end[0],
                end_lon=end[1],
                start_point_name=start_name,
                end_point_name=end_name,
                waypoints=waypoints,
                segments=segments,
                total_length_meters=computed_len,
                elevation_gain_meters=computed_elev,
            )
            if segments:
                _cache_put_preview(cache_key, png_bytes)
        finally:
            _PREVIEW_RENDER_SEMAPHORE.release()

    headers = {
        "Content-Type": "image/png",
        "Content-Length": str(len(png_bytes)),
        "Cache-Control": "public, max-age=3600",
    }
    if request.method == "HEAD":
        return Response(b"", status=200, headers=headers)
    return Response(png_bytes, status=200, headers=headers)

@app.route("/api/navigation/sync", methods=["POST", "OPTIONS"])
def nav_sync():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    
    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401
        
    data = request.json or {}
    routes = data.get("routes", [])
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    headers = {"Authorization": auth_header} if auth_header else {}
    
    synced_routes = []
    
    for r in routes:
        local_id = r.get("local_id")
        server_id = r.get("server_id")
        operation = r.get("operation") or ("delete" if r.get("deleted") else "upsert")

        if operation == "delete":
            if server_id:
                try:
                    existing, _, auth_error = get_navigation_route_for_user(pb_url, server_id, auth_header)
                    if auth_error:
                        print(f"[-] Skipping route delete {server_id}: authorization failed")
                        continue
                    requests.delete(
                        f"{pb_url}/api/collections/navigation_routes/records/{server_id}",
                        headers=headers,
                        timeout=5
                    )
                except Exception as e:
                    print(f"[-] Error deleting route {server_id}: {e}")
                    continue
            synced_routes.append({
                "local_id": local_id,
                "server_id": server_id,
                "operation": "delete"
            })
            continue

        pb_payload = {
            "region": normalize_persisted_region(
                r.get("region") or find_region_for_coordinate(r.get("start_lat"), r.get("start_lon"))
            ),
            "user": user_id,
            "guest_owner_hash": None,
            "display_name": r.get("display_name"),
            "notes": r.get("notes"),
            "start_lat": r.get("start_lat"),
            "start_lon": r.get("start_lon"),
            "end_lat": r.get("end_lat"),
            "end_lon": r.get("end_lon"),
            "start_point_name": r.get("start_point_name") or "Start Point",
            "end_point_name": r.get("end_point_name") or "Destination",
            "start_near_name": clean_optional_text(r.get("start_near_name"), 300),
            "end_near_name": clean_optional_text(r.get("end_near_name"), 300),
            "waypoints": normalize_stored_waypoints(r.get("waypoints")),
            "route_geojson": r.get("route_geojson") or {
                "type": "Feature",
                "geometry": {
                    "type": "LineString",
                    "coordinates": [
                        [r.get("start_lon") or 0.0, r.get("start_lat") or 0.0],
                        [r.get("end_lon") or 0.0, r.get("end_lat") or 0.0]
                    ]
                },
                "properties": {}
            },
            "total_length_meters": r.get("total_length_meters", 0.0),
            "total_estimated_time_seconds": r.get("total_estimated_time_seconds", 0.0),
            "status": r.get("status") or "completed",
            "started_at": r.get("started_at"),
            "ended_at": r.get("ended_at"),
            "ended_lat": r.get("ended_lat"),
            "ended_lon": r.get("ended_lon"),
            "device_type": r.get("device_type") or "web",
            "weights": r.get("weights") or {}
        }
        if not pb_payload["start_near_name"] or not pb_payload["end_near_name"]:
            start_near_name, end_near_name = navigation_near_names(pb_payload, pb_url=pb_url)
            pb_payload["start_near_name"] = start_near_name
            pb_payload["end_near_name"] = end_near_name
        
        try:
            if server_id:
                existing, _, auth_error = get_navigation_route_for_user(pb_url, server_id, auth_header)
                if auth_error:
                    print(f"[-] Skipping route update {server_id}: authorization failed")
                    continue
                resp = requests.patch(
                    f"{pb_url}/api/collections/navigation_routes/records/{server_id}",
                    json=pb_payload,
                    headers=headers,
                    timeout=5
                )
            else:
                resp = requests.post(
                    f"{pb_url}/api/collections/navigation_routes/records",
                    json=pb_payload,
                    headers=headers,
                    timeout=5
                )
            if resp.status_code in [200, 201]:
                record = resp.json()
                server_id = record.get("id")
                
                # Sync ticks
                ticks = r.get("ticks", [])
                for t in ticks if not r.get("server_id") else []:
                    pb_tick_payload = {
                        "route": server_id,
                        "lat": t.get("lat"),
                        "lon": t.get("lon"),
                        "speed": t.get("speed"),
                        "direction": t.get("direction"),
                        "accuracy": t.get("accuracy"),
                        "altitude": t.get("altitude"),
                        "timestamp": t.get("timestamp"),
                        "battery_level": t.get("battery_level")
                    }
                    requests.post(
                        f"{pb_url}/api/collections/navigation_ticks/records",
                        json=pb_tick_payload,
                        headers=headers,
                        timeout=3
                    )

                try:
                    ticks_resp = requests.get(
                        f"{pb_url}/api/collections/navigation_ticks/records?filter=route='{server_id}'&sort=timestamp&limit=5000",
                        headers=headers,
                        timeout=5
                    )
                    stored_ticks = ticks_resp.json().get("items", []) if ticks_resp.status_code == 200 else []
                    route_for_metrics = {**pb_payload, **record, "status": pb_payload.get("status")}
                    metrics = calculate_navigation_metrics(
                        route_for_metrics,
                        ticks=stored_ticks,
                        ended_at=pb_payload.get("ended_at"),
                        status=pb_payload.get("status")
                    )
                    metric_payload = navigation_metrics_payload(metrics)
                    if metrics.get("_idle_cutoff_at"):
                        metric_payload["ended_at"] = metrics["_idle_cutoff_at"]
                        if pb_payload.get("status") == "active":
                            metric_payload["status"] = "cancelled"
                    requests.patch(
                        f"{pb_url}/api/collections/navigation_routes/records/{server_id}",
                        json=metric_payload,
                        headers=headers,
                        timeout=5
                    )
                except Exception as e:
                    print(f"[-] Error recalculating synced route metrics {server_id}: {e}")
                
                navigation_sessions_total.labels(
                    "synced",
                    normalize_metric_source(pb_payload.get("device_type") or get_request_source("ios")),
                    "user",
                ).inc()
                synced_routes.append({
                    "local_id": local_id,
                    "server_id": server_id
                })
            else:
                print(f"[-] PocketBase route save returned {resp.status_code}: {resp.text}")
        except Exception as e:
            print(f"[-] Error syncing route {local_id}: {e}")
            
    return jsonify({
        "status": "success",
        "synced_routes": synced_routes
    }), 200


@app.route("/api/settings/api-tokens", methods=["GET", "POST", "OPTIONS"])
def user_api_tokens():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    # Creating or listing scoped API tokens strictly requires a full user session JWT.
    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    if request.method == "GET":
        items, err, status = list_user_api_tokens(pb_url, user_id, requests_mod=requests)
        if err:
            return jsonify({"error": err}), status
        resp = jsonify({"tokens": items})
        resp.headers["Cache-Control"] = "no-store"
        return resp, 200

    data = request.json or {}
    label = data.get("label") or "Dawarich Import"
    scope = data.get("scope") or DEFAULT_API_TOKEN_SCOPE
    created, err, status = create_user_api_token(
        pb_url,
        user_id,
        label=label,
        scope=scope,
        requests_mod=requests,
    )
    if err:
        return jsonify({"error": err}), status
    resp = jsonify(created)
    resp.headers["Cache-Control"] = "no-store"
    return resp, 201


@app.route("/api/settings/api-tokens/<token_id>", methods=["DELETE", "OPTIONS"])
def user_api_token_detail(token_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_auth_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    ok, err, status = revoke_user_api_token(pb_url, user_id, token_id, requests_mod=requests)
    if not ok:
        return jsonify({"error": err}), status
    resp = jsonify({"status": "revoked", "id": token_id})
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@app.route("/api/navigation/import/status", methods=["GET", "OPTIONS"])
def nav_import_status():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_navigation_import_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    source = normalize_external_source(request.args.get("source")) if request.args.get("source") else None
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    try:
        existing = fetch_existing_external_routes(pb_url, user_id, external_source=source, requests_mod=requests)
    except Exception as e:
        return jsonify({"error": str(e)}), 502

    by_external_id = {}
    external_ids = []
    for (src, ext_id), item in existing.items():
        key = ext_id if source else f"{src}:{ext_id}"
        external_ids.append(key)
        by_external_id[key] = {
            "id": item.get("id"),
            "external_source": src,
            "external_id": ext_id,
            "started_at": item.get("started_at"),
            "transport_mode": item.get("transport_mode"),
        }
    external_ids.sort()
    return jsonify({
        "source": source or "all",
        "count": len(external_ids),
        "external_ids": external_ids,
        "by_external_id": by_external_id,
    }), 200


def _coord_in_service_bbox(lat, lon):
    s, w, n, e = UNIFIED_SERVICE_BBOX
    return s <= lat <= n and w <= lon <= e


@app.route("/api/navigation/import", methods=["POST", "OPTIONS"])
def nav_import():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    auth_header = request.headers.get("Authorization")
    user_id = get_navigation_import_user_id(auth_header)
    if not user_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.json or {}
    routes = data.get("routes")
    if not isinstance(routes, list):
        return jsonify({"error": "routes must be a list"}), 400
    if len(routes) > MAX_IMPORT_BATCH_SIZE:
        return jsonify({"error": f"Maximum {MAX_IMPORT_BATCH_SIZE} routes per import request"}), 400

    default_source = normalize_external_source(data.get("source") or "dawarich")
    overwrite = bool(data.get("overwrite", False))
    try:
        raw_max_ticks = data.get("max_ticks_per_route", DEFAULT_MAX_TICKS_PER_ROUTE)
        max_ticks_per_route = max(0, min(MAX_TICKS_PER_ROUTE_LIMIT, int(raw_max_ticks)))
    except (TypeError, ValueError):
        max_ticks_per_route = DEFAULT_MAX_TICKS_PER_ROUTE

    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    try:
        existing_map = fetch_existing_external_routes(
            pb_url,
            user_id,
            external_source=None,
            requests_mod=requests,
        )
    except Exception as e:
        return jsonify({"error": f"Failed reading existing imports: {e}"}), 502

    imported_count = 0
    updated_count = 0
    skipped_count = 0
    failed_count = 0
    results = []

    for idx, raw_route in enumerate(routes):
        pb_payload, ticks, error = build_imported_route_payload(
            raw_route,
            user_id=user_id,
            normalize_region_fn=normalize_persisted_region,
            find_region_fn=find_region_for_coordinate,
            default_source=default_source,
            max_ticks_per_route=max_ticks_per_route,
        )
        if error or not pb_payload:
            failed_count += 1
            results.append({
                "index": idx,
                "external_id": raw_route.get("external_id") if isinstance(raw_route, dict) else None,
                "status": "failed",
                "error": error or "Invalid route payload",
            })
            continue

        key = (pb_payload["external_source"], pb_payload["external_id"])
        existing_rec = existing_map.get(key)
        if existing_rec and not overwrite:
            skipped_count += 1
            results.append({
                "index": idx,
                "external_source": pb_payload["external_source"],
                "external_id": pb_payload["external_id"],
                "server_id": existing_rec.get("id"),
                "status": "skipped",
            })
            continue

        if (not pb_payload["start_near_name"] or not pb_payload["end_near_name"]) and (
            _coord_in_service_bbox(pb_payload["start_lat"], pb_payload["start_lon"])
            or _coord_in_service_bbox(pb_payload["end_lat"], pb_payload["end_lon"])
        ):
            try:
                start_near_name, end_near_name = navigation_near_names(pb_payload, pb_url=pb_url)
                if not pb_payload["start_near_name"]:
                    pb_payload["start_near_name"] = start_near_name
                if not pb_payload["end_near_name"]:
                    pb_payload["end_near_name"] = end_near_name
            except Exception:
                pass

        try:
            if existing_rec:
                server_id = existing_rec["id"]
                resp = requests.patch(
                    f"{pb_url}/api/collections/navigation_routes/records/{server_id}",
                    json=pb_payload,
                    timeout=10,
                )
                action = "updated"
            else:
                resp = requests.post(
                    f"{pb_url}/api/collections/navigation_routes/records",
                    json=pb_payload,
                    timeout=10,
                )
                action = "imported"

            if resp.status_code not in (200, 201):
                failed_count += 1
                results.append({
                    "index": idx,
                    "external_source": pb_payload["external_source"],
                    "external_id": pb_payload["external_id"],
                    "status": "failed",
                    "error": f"PocketBase returned {resp.status_code}: {resp.text[:240]}",
                })
                continue

            record = resp.json()
            server_id = record.get("id")
            existing_map[key] = {
                "id": server_id,
                "external_source": pb_payload["external_source"],
                "external_id": pb_payload["external_id"],
                "started_at": pb_payload["started_at"],
                "transport_mode": pb_payload["transport_mode"],
            }

            ticks_saved = 0
            if ticks:
                if action == "updated":
                    old_ticks_resp = requests.get(
                        f"{pb_url}/api/collections/navigation_ticks/records",
                        params={"filter": f'route="{escape_pocketbase_filter_value(server_id)}"', "perPage": 500},
                        timeout=5,
                    )
                    if old_ticks_resp.status_code == 200:
                        for old_tick in old_ticks_resp.json().get("items") or []:
                            try:
                                requests.delete(
                                    f"{pb_url}/api/collections/navigation_ticks/records/{old_tick['id']}",
                                    timeout=3,
                                )
                            except Exception:
                                pass
                for tick in ticks:
                    tick_payload = {"route": server_id, **tick}
                    t_resp = requests.post(
                        f"{pb_url}/api/collections/navigation_ticks/records",
                        json=tick_payload,
                        timeout=5,
                    )
                    if t_resp.status_code in (200, 201):
                        ticks_saved += 1

            if action == "updated":
                updated_count += 1
            else:
                imported_count += 1
                navigation_sessions_total.labels("synced", "backend", "user").inc()

            results.append({
                "index": idx,
                "external_source": pb_payload["external_source"],
                "external_id": pb_payload["external_id"],
                "server_id": server_id,
                "status": action,
                "ticks_saved": ticks_saved,
            })
        except Exception as e:
            failed_count += 1
            results.append({
                "index": idx,
                "external_source": pb_payload["external_source"],
                "external_id": pb_payload["external_id"],
                "status": "failed",
                "error": str(e),
            })

    return jsonify({
        "status": "success" if failed_count == 0 else "partial",
        "imported": imported_count,
        "updated": updated_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "results": results,
    }), 200

_init_lock = threading.Lock()
_initialization_started = False

def get_bool_env(name, default=False):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.lower() in ("true", "1", "yes", "on", "t")

backend_debug = get_bool_env("BACKEND_DEBUG", False)
backend_reload = get_bool_env("BACKEND_RELOAD", False)

def build_all_region_graphs():
    """Build the unified routing graph covering all configured areas without blocking health endpoints."""
    print(f"[*] Building unified routing graph ({UNIFIED_GRAPH_ID})...")
    build_graph(UNIFIED_GRAPH_ID)
    graph = region_graphs.graph_for(UNIFIED_GRAPH_ID)
    if graph is None:
        print(f"[!] Warning: Unified graph ({UNIFIED_GRAPH_ID}) failed to initialize!")
    else:
        print(f"[+] Unified graph ({UNIFIED_GRAPH_ID}) ready: {graph.number_of_nodes()} nodes, {graph.number_of_edges()} edges")

def start_graph_initialization():
    """Start the background thread to load or build all regional graphs, ensuring it runs exactly once."""
    global _initialization_started
    with _init_lock:
        if _initialization_started:
            return
        _initialization_started = True
    print("[*] Starting regional graph initialization...")
    threading.Thread(target=build_all_region_graphs, name="region-graph-builder", daemon=True).start()

def should_start_graph_initialization(reload_enabled=None, environ=None):
    """Return whether this process owns graph initialization."""
    if reload_enabled is None:
        reload_enabled = backend_reload
    if not reload_enabled:
        return True
    environ = os.environ if environ is None else environ
    return environ.get("WERKZEUG_RUN_MAIN") == "true"

def run_server():
    """Verify PocketBase connection and launch the Flask server."""
    # Verify PocketBase connection
    pb_url = os.environ.get("POCKETBASE_URL", "http://127.0.0.1:8090")
    print(f"[*] PocketBase connection check: pinging {pb_url}...")
    try:
        resp = requests.get(f"{pb_url}/api/health", timeout=2)
        if resp.status_code == 200:
            print(f"[+] PocketBase is connected and healthy: {resp.json()}")
        else:
            print(f"[-] PocketBase returned status {resp.status_code}")
    except Exception as e:
        print(f"[-] PocketBase connection failed: {e}")

    print(f"[*] Starting Flask server on 0.0.0.0:3001 (debug={backend_debug}, reload={backend_reload})")
    app.run(host="0.0.0.0", port=3001, debug=backend_debug, use_reloader=backend_reload)


if __name__ == "__main__":
    print("[*] Starting Multi-Region Bike Router backend...")
    
    # Under main, launch graph initialization only when reload is disabled or WERKZEUG_RUN_MAIN identifies the serving child
    if should_start_graph_initialization():
        start_graph_initialization()
    else:
        print("[*] Gating graph initialization in supervisor process.")

    run_server()
