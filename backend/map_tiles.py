"""MapLibre style and PMTiles v3 vector-tile serving for Colorado Bike Map."""

import copy
import hashlib
import json
import os
import threading
from flask import Blueprint, Response, jsonify, request

from pmtiles_reader import PMTilesReader

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
MAP_STYLES_DIR = os.path.join(BACKEND_DIR, "map_styles")
DEFAULT_PMTILES_PATH = os.path.join(BACKEND_DIR, "bike-routes.pmtiles")
DEFAULT_PAVEMENT_PMTILES_PATH = os.path.join(BACKEND_DIR, "road-pavement.pmtiles")
DEFAULT_BASEMAP_PMTILES_PATH = os.path.join(BACKEND_DIR, "basemap.pmtiles")
DEFAULT_BASEMAP_TILEJSON_URL = "https://tiles.openfreemap.org/planet"

BIKE_ROUTES_LAYER_IDS = (
    "bike-routes-designated",
    "bike-routes-sharrows-band",
    "bike-routes-sharrows-fill",
    "bike-routes-sharrows",
    "bike-routes-lanes-casing",
    "bike-routes-lanes",
    "bike-routes-lanes-opposite",
    "bike-routes-lanes-icons",
    "bike-routes-protected-barrier",
    "bike-routes-protected-barrier-opposite",
    "bike-routes-protected",
    "bike-routes-protected-opposite",
    "bike-routes-protected-icons",
    "bike-routes-connectors",
    "bike-routes-soft-trails",
    "bike-routes-sidepaths",
    "bike-routes-paths",
    "bike-routes-featured-halo",
    "bike-routes-featured",
    "bike-routes-featured-labels",
    "bike-routes-labels",
)

# Extensible canonical style registry (v1 ships dark + daylight; future themes register here).
MAP_STYLES = {
    "dark": {
        "id": "dark",
        "label": "Dark",
        "template": "dark.json",
        "default": True,
    },
    "daylight": {
        "id": "daylight",
        "label": "Daylight",
        "template": "daylight.json",
        "default": False,
    },
}
DEFAULT_MAP_STYLE_ID = "dark"

IMMUTABLE_TILE_CACHE_CONTROL = "public, max-age=31536000, immutable"
STYLE_CACHE_CONTROL = "public, max-age=300, stale-while-revalidate=86400"
MVT_CONTENT_TYPE = "application/vnd.mapbox-vector-tile"
BIKE_ROUTES_ATTRIBUTION = (
    "Official bike network data &copy; City of Boulder, City &amp; County of Broomfield, "
    "Boulder County, DRCOG"
)

ROAD_PAVEMENT_ATTRIBUTION = (
    "Road pavement &amp; lane markings &copy; DRCOG Regional Planimetrics (2024), OpenStreetMap contributors"
)
BASEMAP_ATTRIBUTION = (
    "&copy; <a href=\"https://www.openstreetmap.org/copyright\">OpenStreetMap</a> contributors "
    "&copy; <a href=\"https://openmaptiles.org/\">OpenMapTiles</a>"
)

_style_template_cache = {}
_style_template_lock = threading.Lock()


class BikeRoutesTileStore:
    """Thread-safe holder for a PMTiles v3 reader with graceful missing-file handling."""

    def __init__(
        self,
        path=None,
        *,
        prefix="br",
        env_var="BIKE_ROUTES_PMTILES_PATH",
        default_path=DEFAULT_PMTILES_PATH,
    ):
        self._explicit_path = path
        self._prefix = prefix
        self._env_var = env_var
        self._default_path = default_path
        self._lock = threading.RLock()
        self._reader = None
        self._stat_key = None
        self._version = None
        self._last_error = None

    @property
    def path(self):
        if self._explicit_path is not None:
            return self._explicit_path
        return os.environ.get(self._env_var, self._default_path)

    def _close_locked(self):
        if self._reader is not None:
            try:
                self._reader.close()
            finally:
                self._reader = None
        self._stat_key = None
        self._version = None

    def get_reader_and_version(self):
        """Return (PMTilesReader, version_str) or (None, None) if unavailable."""
        path = self.path
        with self._lock:
            try:
                st = os.stat(path)
                stat_key = (path, st.st_mtime_ns, st.st_size)
            except OSError as exc:
                self._close_locked()
                self._last_error = f"PMTiles archive not found at {path}: {exc}"
                return None, None

            if self._reader is not None and self._stat_key == stat_key:
                return self._reader, self._version

            self._close_locked()
            try:
                reader = PMTilesReader(path)
            except Exception as exc:
                self._last_error = f"Failed to open PMTiles archive {path}: {exc}"
                return None, None

            self._reader = reader
            self._stat_key = stat_key
            self._version = f"{self._prefix}-{reader.sha256[:10]}"
            self._last_error = None
            return self._reader, self._version

    @property
    def last_error(self):
        with self._lock:
            return self._last_error

    def close(self):
        with self._lock:
            self._close_locked()


_default_tile_store = BikeRoutesTileStore()
_default_pavement_tile_store = BikeRoutesTileStore(
    prefix="rp",
    env_var="ROAD_PAVEMENT_PMTILES_PATH",
    default_path=DEFAULT_PAVEMENT_PMTILES_PATH,
)
_default_basemap_tile_store = BikeRoutesTileStore(
    prefix="bm",
    env_var="BASEMAP_PMTILES_PATH",
    default_path=DEFAULT_BASEMAP_PMTILES_PATH,
)


def get_tile_store():
    return _default_tile_store


def set_tile_store_path(path):
    """Override the bike-routes PMTiles path (useful in tests)."""
    global _default_tile_store
    _default_tile_store.close()
    _default_tile_store = BikeRoutesTileStore(path=path)
    return _default_tile_store


def get_pavement_tile_store():
    return _default_pavement_tile_store


def set_pavement_tile_store_path(path):
    """Override the road-pavement PMTiles path (useful in tests)."""
    global _default_pavement_tile_store
    _default_pavement_tile_store.close()
    _default_pavement_tile_store = BikeRoutesTileStore(
        path=path,
        prefix="rp",
        env_var="ROAD_PAVEMENT_PMTILES_PATH",
        default_path=DEFAULT_PAVEMENT_PMTILES_PATH,
    )
    return _default_pavement_tile_store


def get_basemap_tile_store():
    return _default_basemap_tile_store


def set_basemap_tile_store_path(path):
    """Override the basemap PMTiles path (useful in tests)."""
    global _default_basemap_tile_store
    _default_basemap_tile_store.close()
    _default_basemap_tile_store = BikeRoutesTileStore(
        path=path,
        prefix="bm",
        env_var="BASEMAP_PMTILES_PATH",
        default_path=DEFAULT_BASEMAP_PMTILES_PATH,
    )
    return _default_basemap_tile_store


def get_basemap_tilejson_url(base_url=None, basemap_tile_store=None):
    val = (os.environ.get("BASEMAP_TILEJSON_URL") or "").strip()
    if val:
        return val
    if base_url:
        bm_store = basemap_tile_store or get_basemap_tile_store()
        _, bm_version = bm_store.get_reader_and_version()
        if bm_version:
            return f"{base_url}/tiles/{bm_version}/basemap/tilejson.json"
    return DEFAULT_BASEMAP_TILEJSON_URL


def resolve_public_base_url(req=None):
    """Resolve the absolute public origin (scheme://host[:port]) for MapLibre style/TileJSON URLs."""
    req = req or request
    proto_raw = req.headers.get("X-Forwarded-Proto", "")
    proto = proto_raw.split(",")[0].strip().lower() if proto_raw else ""
    if proto not in ("http", "https"):
        proto = (req.scheme or "http").lower()

    host_raw = req.headers.get("X-Forwarded-Host") or req.headers.get("Host") or req.host or "localhost"
    host = host_raw.split(",")[0].strip()
    return f"{proto}://{host}"


def _normalize_etag_token(token):
    cleaned = (token or "").strip()
    if cleaned.startswith("W/") or cleaned.startswith("w/"):
        cleaned = cleaned[2:].strip()
    return cleaned


def _etag_matches(header_value, etag):
    if not header_value or not etag:
        return False
    target = _normalize_etag_token(etag)
    for part in header_value.split(","):
        candidate = part.strip()
        if candidate == "*" or _normalize_etag_token(candidate) == target:
            return True
    return False


def _load_style_template(theme_id):
    meta = MAP_STYLES.get(theme_id)
    if meta is None:
        return None
    template_path = os.path.join(MAP_STYLES_DIR, meta["template"])
    with _style_template_lock:
        try:
            st = os.stat(template_path)
            stat_key = (st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        cached = _style_template_cache.get(theme_id)
        if cached is not None and cached[0] == stat_key:
            return cached[1]
        with open(template_path, "r", encoding="utf-8") as handle:
            parsed = json.load(handle)
        _style_template_cache[theme_id] = (stat_key, parsed)
        return parsed


def render_style_json(
    theme_id,
    base_url,
    tile_store=None,
    pavement_tile_store=None,
    basemap_tile_store=None,
):
    """Build a canonical MapLibre style document with absolute source URLs."""
    template = _load_style_template(theme_id)
    if template is None:
        return None
    store = tile_store or get_tile_store()
    _, version = store.get_reader_and_version()
    tile_version = version or "unavailable"

    pave_store = pavement_tile_store or get_pavement_tile_store()
    _, pave_version = pave_store.get_reader_and_version()
    pavement_tile_version = pave_version or "unavailable"

    style = copy.deepcopy(template)
    basemap_url = get_basemap_tilejson_url(base_url=base_url, basemap_tile_store=basemap_tile_store)
    bike_routes_tilejson_url = f"{base_url}/tiles/{tile_version}/bike-routes/tilejson.json"
    road_pavement_tilejson_url = f"{base_url}/tiles/{pavement_tile_version}/road-pavement/tilejson.json"

    sources = style.get("sources") or {}
    if "openmaptiles" in sources:
        sources["openmaptiles"]["url"] = basemap_url
    if "bike-routes" in sources:
        sources["bike-routes"]["url"] = bike_routes_tilejson_url
    if "road-pavement" in sources:
        sources["road-pavement"]["url"] = road_pavement_tilejson_url
    style["sources"] = sources
    if style.get("sprite") == "{{SPRITE_URL}}":
        style["sprite"] = f"{base_url}/map-sprites/cbm"
    return style


def get_map_config_metadata(req=None, tile_store=None, pavement_tile_store=None, basemap_tile_store=None):
    """Return map_styles and tile_versions metadata for GET /api/config."""
    req = req or request
    store = tile_store or get_tile_store()
    pave_store = pavement_tile_store or get_pavement_tile_store()
    bm_store = basemap_tile_store or get_basemap_tile_store()
    base_url = resolve_public_base_url(req)
    _, version = store.get_reader_and_version()
    _, pave_version = pave_store.get_reader_and_version()
    _, bm_version = bm_store.get_reader_and_version()

    themes = [
        {
            "id": meta["id"],
            "label": meta["label"],
            "path": f"/map-styles/{meta['id']}.json",
            "url": f"{base_url}/map-styles/{meta['id']}.json",
            "default": bool(meta.get("default", False)),
        }
        for meta in MAP_STYLES.values()
    ]
    return {
        "map_styles": {
            "default": DEFAULT_MAP_STYLE_ID,
            "themes": themes,
            "bike_routes_layers": list(BIKE_ROUTES_LAYER_IDS),
        },
        "tile_versions": {
            "bike_routes": version,
            "bike_routes_available": version is not None,
            "bike_routes_tilejson_url": (
                f"{base_url}/tiles/{version}/bike-routes/tilejson.json" if version else None
            ),
            "road_pavement": pave_version,
            "road_pavement_available": pave_version is not None,
            "road_pavement_tilejson_url": (
                f"{base_url}/tiles/{pave_version}/road-pavement/tilejson.json" if pave_version else None
            ),
            "basemap": bm_version,
            "basemap_available": bm_version is not None,
            "basemap_tilejson_url": (
                f"{base_url}/tiles/{bm_version}/basemap/tilejson.json" if bm_version else None
            ),
        },
    }


def _unavailable_response(store, *, error_code="bike_routes_tiles_unavailable", default_msg="bike-routes.pmtiles is not available"):
    return (
        jsonify(
            {
                "error": error_code,
                "message": store.last_error or default_msg,
            }
        ),
        503,
    )


def create_map_tiles_blueprint():
    bp = Blueprint("map_tiles", __name__)

    @bp.route("/map-styles/<theme>.json", methods=["GET"])
    def get_map_style(theme):
        if theme not in MAP_STYLES:
            return jsonify({"error": "unknown_map_style", "theme": theme}), 404
        base_url = resolve_public_base_url(request)
        store = get_tile_store()
        pave_store = get_pavement_tile_store()
        bm_store = get_basemap_tile_store()
        _, version = store.get_reader_and_version()
        _, pave_version = pave_store.get_reader_and_version()
        _, bm_version = bm_store.get_reader_and_version()
        style = render_style_json(
            theme,
            base_url,
            tile_store=store,
            pavement_tile_store=pave_store,
            basemap_tile_store=bm_store,
        )
        if style is None:
            return jsonify({"error": "style_template_missing", "theme": theme}), 500

        payload = json.dumps(style, separators=(",", ":"))
        etag = f'"{hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]}"'
        headers = {
            "ETag": etag,
            "Cache-Control": STYLE_CACHE_CONTROL,
            "Vary": "Host, X-Forwarded-Proto, Accept-Encoding",
            "X-Bike-Tile-Version": version or "unavailable",
            "X-Road-Pavement-Tile-Version": pave_version or "unavailable",
            "X-Basemap-Tile-Version": bm_version or "external",
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=headers)
        return Response(payload, mimetype="application/json", headers=headers)

    @bp.route("/tiles/<version>/bike-routes/tilejson.json", methods=["GET"])
    def get_bike_routes_tilejson(version):
        store = get_tile_store()
        reader, active_version = store.get_reader_and_version()
        if reader is None or active_version is None:
            return _unavailable_response(store)
        if version != active_version:
            return jsonify({"error": "tile_version_not_found", "requested": version}), 404

        base_url = resolve_public_base_url(request)
        header = reader.header
        vector_layers = reader.metadata.get("vector_layers") or [
            {
                "id": "bike_routes",
                "description": "Official Front Range bike network",
                "minzoom": header.min_zoom,
                "maxzoom": header.max_zoom,
                "fields": {
                    "route_category": "String",
                    "FACILITYTYPE": "String",
                    "name": "String",
                    "onroad_subtype": "String",
                    "lane_side": "String",
                    "road_class": "String",
                    "is_oneway": "Boolean",
                    "divided_carriageway": "Boolean",
                    "bike_tier": "Number",
                    "is_atc": "Boolean",
                    "is_spur": "Boolean",
                    "osm_network": "String",
                    "daily_bikes": "Number",
                    "width_ft": "Number",
                    "width_m": "Number",
                },
            }
        ]
        tilejson = {
            "tilejson": "3.0.0",
            "name": "Colorado Bike Map Official Bike Routes",
            "description": "Official Front Range multi-use paths, protected bike lanes, bike lanes, and designated bike routes",
            "version": active_version,
            "scheme": "xyz",
            "tiles": [f"{base_url}/tiles/{active_version}/bike-routes/{{z}}/{{x}}/{{y}}.pbf"],
            "minzoom": header.min_zoom,
            "maxzoom": header.max_zoom,
            "bounds": [header.min_lon, header.min_lat, header.max_lon, header.max_lat],
            "center": [header.center_lon, header.center_lat, min(12, header.max_zoom)],
            "attribution": BIKE_ROUTES_ATTRIBUTION,
            "vector_layers": vector_layers,
        }
        payload = json.dumps(tilejson, separators=(",", ":"))
        etag = f'"{hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]}"'
        headers = {
            "ETag": etag,
            "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
            "Vary": "Host, X-Forwarded-Proto, Accept-Encoding",
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=headers)
        return Response(payload, mimetype="application/json", headers=headers)

    @bp.route("/map-sprites/<filename>", methods=["GET", "HEAD"])
    def get_map_sprite(filename):
        allowed = {
            "cbm.json": "application/json",
            "cbm.png": "image/png",
            "cbm@2x.json": "application/json",
            "cbm@2x.png": "image/png",
        }
        mime = allowed.get(filename)
        if not mime:
            return jsonify({"error": "unknown_map_sprite"}), 404
        sprites_dir = os.path.join(os.path.dirname(BACKEND_DIR), "frontend", "map-sprites")
        sprite_path = os.path.join(sprites_dir, filename)
        if not os.path.isfile(sprite_path):
            return jsonify({"error": "map_sprite_unavailable"}), 404
        with open(sprite_path, "rb") as handle:
            data = handle.read()
        etag = f'"{hashlib.sha256(data).hexdigest()[:24]}"'
        headers = {
            "ETag": etag,
            "Cache-Control": STYLE_CACHE_CONTROL,
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=headers)
        if request.method == "HEAD":
            return Response(status=200, mimetype=mime, headers=headers)
        return Response(data, mimetype=mime, headers=headers)

    @bp.route("/tiles/<version>/bike-routes/<int:z>/<int:x>/<int:y>.pbf", methods=["GET"])
    def get_bike_routes_tile(version, z, x, y):
        store = get_tile_store()
        reader, active_version = store.get_reader_and_version()
        if reader is None or active_version is None:
            return _unavailable_response(store)
        if version != active_version:
            return jsonify({"error": "tile_version_not_found", "requested": version}), 404
        if z < 0 or z > 22:
            return jsonify({"error": "invalid_tile_coordinates"}), 404
        dim = 1 << z
        if x < 0 or y < 0 or x >= dim or y >= dim:
            return jsonify({"error": "invalid_tile_coordinates"}), 404

        etag = f'"{active_version}-{z}-{x}-{y}"'
        base_headers = {
            "ETag": etag,
            "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=base_headers)

        tile_bytes = reader.get_tile_gzipped(z, x, y)
        if tile_bytes is None:
            return Response(status=204, headers=base_headers)

        headers = {
            **base_headers,
            "Content-Encoding": "gzip",
        }
        return Response(tile_bytes, mimetype=MVT_CONTENT_TYPE, headers=headers)

    @bp.route("/tiles/<version>/road-pavement/tilejson.json", methods=["GET"])
    def get_road_pavement_tilejson(version):
        store = get_pavement_tile_store()
        reader, active_version = store.get_reader_and_version()
        if reader is None or active_version is None:
            return _unavailable_response(
                store,
                error_code="road_pavement_tiles_unavailable",
                default_msg="road-pavement.pmtiles is not available",
            )
        if version != active_version:
            return jsonify({"error": "tile_version_not_found", "requested": version}), 404

        base_url = resolve_public_base_url(request)
        header = reader.header
        vector_layers = reader.metadata.get("vector_layers") or [
            {
                "id": "road_pavement",
                "description": "DRCOG 2024 surveyed road pavement and medians",
                "minzoom": header.min_zoom,
                "maxzoom": header.max_zoom,
                "fields": {"pave_kind": "String"},
            },
            {
                "id": "road_markings",
                "description": "High-zoom lane markings, turn arrows, and intersection markings",
                "minzoom": header.min_zoom,
                "maxzoom": header.max_zoom,
                "fields": {"mark_kind": "String"},
            },
        ]
        tilejson = {
            "tilejson": "3.0.0",
            "name": "Colorado Bike Map Road Pavement & Markings",
            "description": "DRCOG 2024 surveyed curb-to-curb road pavement, medians, and high-zoom road markings",
            "version": active_version,
            "scheme": "xyz",
            "tiles": [f"{base_url}/tiles/{active_version}/road-pavement/{{z}}/{{x}}/{{y}}.pbf"],
            "minzoom": header.min_zoom,
            "maxzoom": header.max_zoom,
            "bounds": [header.min_lon, header.min_lat, header.max_lon, header.max_lat],
            "center": [header.center_lon, header.center_lat, min(15, header.max_zoom)],
            "attribution": ROAD_PAVEMENT_ATTRIBUTION,
            "vector_layers": vector_layers,
        }
        payload = json.dumps(tilejson, separators=(",", ":"))
        etag = f'"{hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]}"'
        headers = {
            "ETag": etag,
            "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
            "Vary": "Host, X-Forwarded-Proto, Accept-Encoding",
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=headers)
        return Response(payload, mimetype="application/json", headers=headers)

    @bp.route("/tiles/<version>/road-pavement/<int:z>/<int:x>/<int:y>.pbf", methods=["GET"])
    def get_road_pavement_tile(version, z, x, y):
        store = get_pavement_tile_store()
        reader, active_version = store.get_reader_and_version()
        if reader is None or active_version is None:
            return _unavailable_response(
                store,
                error_code="road_pavement_tiles_unavailable",
                default_msg="road-pavement.pmtiles is not available",
            )
        if version != active_version:
            return jsonify({"error": "tile_version_not_found", "requested": version}), 404
        if z < 0 or z > 22:
            return jsonify({"error": "invalid_tile_coordinates"}), 404
        dim = 1 << z
        if x < 0 or y < 0 or x >= dim or y >= dim:
            return jsonify({"error": "invalid_tile_coordinates"}), 404

        etag = f'"{active_version}-{z}-{x}-{y}"'
        base_headers = {
            "ETag": etag,
            "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=base_headers)

        tile_bytes = reader.get_tile_gzipped(z, x, y)
        if tile_bytes is None:
            return Response(status=204, headers=base_headers)

        headers = {
            **base_headers,
            "Content-Encoding": "gzip",
        }
        return Response(tile_bytes, mimetype=MVT_CONTENT_TYPE, headers=headers)

    @bp.route("/tiles/<version>/basemap/tilejson.json", methods=["GET"])
    def get_basemap_tilejson(version):
        store = get_basemap_tile_store()
        reader, active_version = store.get_reader_and_version()
        if reader is None or active_version is None:
            return _unavailable_response(
                store,
                error_code="basemap_tiles_unavailable",
                default_msg="basemap.pmtiles is not available",
            )
        if version != active_version:
            return jsonify({"error": "tile_version_not_found", "requested": version}), 404

        base_url = resolve_public_base_url(request)
        header = reader.header
        vector_layers = reader.metadata.get("vector_layers") or []
        tilejson = {
            "tilejson": "3.0.0",
            "name": "Colorado Bike Map Basemap",
            "description": "Self-hosted OpenMapTiles-compatible vector basemap for Colorado",
            "version": active_version,
            "scheme": "xyz",
            "tiles": [f"{base_url}/tiles/{active_version}/basemap/{{z}}/{{x}}/{{y}}.pbf"],
            "minzoom": header.min_zoom,
            "maxzoom": header.max_zoom,
            "bounds": [header.min_lon, header.min_lat, header.max_lon, header.max_lat],
            "center": [header.center_lon, header.center_lat, min(11, header.max_zoom)],
            "attribution": BASEMAP_ATTRIBUTION,
            "vector_layers": vector_layers,
        }
        payload = json.dumps(tilejson, separators=(",", ":"))
        etag = f'"{hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]}"'
        headers = {
            "ETag": etag,
            "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
            "Vary": "Host, X-Forwarded-Proto, Accept-Encoding",
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=headers)
        return Response(payload, mimetype="application/json", headers=headers)

    @bp.route("/tiles/<version>/basemap/<int:z>/<int:x>/<int:y>.pbf", methods=["GET"])
    def get_basemap_tile(version, z, x, y):
        store = get_basemap_tile_store()
        reader, active_version = store.get_reader_and_version()
        if reader is None or active_version is None:
            return _unavailable_response(
                store,
                error_code="basemap_tiles_unavailable",
                default_msg="basemap.pmtiles is not available",
            )
        if version != active_version:
            return jsonify({"error": "tile_version_not_found", "requested": version}), 404
        if z < 0 or z > 22:
            return jsonify({"error": "invalid_tile_coordinates"}), 404
        dim = 1 << z
        if x < 0 or y < 0 or x >= dim or y >= dim:
            return jsonify({"error": "invalid_tile_coordinates"}), 404

        etag = f'"{active_version}-{z}-{x}-{y}"'
        base_headers = {
            "ETag": etag,
            "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
        }
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return Response(status=304, headers=base_headers)

        tile_bytes = reader.get_tile_gzipped(z, x, y)
        if tile_bytes is None:
            return Response(status=204, headers=base_headers)

        headers = {
            **base_headers,
            "Content-Encoding": "gzip",
        }
        return Response(tile_bytes, mimetype=MVT_CONTENT_TYPE, headers=headers)

    return bp
