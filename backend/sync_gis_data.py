import argparse
import datetime
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from graph_cache import UNIFIED_GRAPH_ID, UNIFIED_SERVICE_BBOX, invalidate_graph_cache


SOURCE_PRIORITY_CITY = 10
SOURCE_PRIORITY_COUNTY = 20
SOURCE_PRIORITY_REGIONAL = 30

# Padded envelope around UNIFIED_SERVICE_BBOX for county/regional GIS queries (min_lon, min_lat, max_lon, max_lat)
REGIONAL_QUERY_BBOX = (
    UNIFIED_SERVICE_BBOX[1] - 0.02,
    UNIFIED_SERVICE_BBOX[0] - 0.02,
    UNIFIED_SERVICE_BBOX[3] + 0.02,
    UNIFIED_SERVICE_BBOX[2] + 0.02,
)

BOULDER_DATASETS = {
    "boulder_bike_stress_data.json": "https://opendata.arcgis.com/datasets/e20bc9b72c3b4d0fac167d722a7cf1b7_0.geojson",
    "boulder_bike_offstreet_data.json": "https://opendata.arcgis.com/datasets/8cae0bbbd3154abe8264fa349b8f245f_0.geojson",
    "boulder_playground_data.json": "https://opendata.arcgis.com/datasets/b1297c2328b343528f70dfd78c6de459_1.geojson",
}

BROOMFIELD_TRAILS_ITEM_ID = "a3e0fb66f336431d8de7a72e143e2ee7"
BROOMFIELD_TRAILS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Trails/FeatureServer/0/query"
BROOMFIELD_TRAILS_CACHE = "broomfield_bike_offstreet_data.json"
BROOMFIELD_STREETS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Streets/FeatureServer/0/query"
BROOMFIELD_BIKE_LANES_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Bike_Lanes/FeatureServer/0/query"
BROOMFIELD_LOW_STRESS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Low_Stress_Network/FeatureServer/0/query"
BROOMFIELD_PARKS_SITES_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/OpenspaceParksTrails/FeatureServer/2/query"
BROOMFIELD_STRESS_CACHE = "broomfield_bike_stress_data.json"
BROOMFIELD_PLAYGROUNDS_CACHE = "broomfield_playground_data.json"
ARCGIS_PAGE_SIZE = 1000

# Boulder County GIS (County tier: priority 20)
BOULDER_COUNTY_STREETS_URL = "https://maps.bouldercounty.org/arcgis/rest/services/Transportation/STREETS/MapServer/0/query"
BOULDER_COUNTY_BIKELINKS_URL = "https://maps.bouldercounty.org/arcgis/rest/services/Community/BikeLinksWeb/MapServer/1/query"
BOULDER_COUNTY_MULTIMODAL_TRAILS_URL = "https://amsagsprod1-bouldercounty.msappproxy.net/server/rest/services/PW/genMultimodal_Trails/FeatureServer/0/query"
BOULDER_COUNTY_REGIONAL_TRAILS_URL = "https://amsagsprod1-bouldercounty.msappproxy.net/server/rest/services/POS/RegionalTrails/FeatureServer/0/query"
BOULDER_COUNTY_POS_TRAILS_URL = "https://amsagsprod1-bouldercounty.msappproxy.net/server/rest/services/POS/Trails/FeatureServer/0/query"
BOULDER_COUNTY_STRESS_CACHE = "boulder_county_bike_stress_data.json"
BOULDER_COUNTY_OFFSTREET_CACHE = "boulder_county_bike_offstreet_data.json"

# DRCOG Regional Bicycle Facility Inventory (Regional tier: priority 30)
DRCOG_BIKE_INVENTORY_URL = "https://gis.drcog.org/server/rest/services/RDC/bicycle_facility_inventory/MapServer/0/query"
DRCOG_STRESS_CACHE = "drcog_bike_stress_data.json"
DRCOG_OFFSTREET_CACHE = "drcog_bike_offstreet_data.json"

# DRCOG Bicycle & Pedestrian Counts + Active Transportation Corridors (Calibration & inspection)
DRCOG_BIKE_COUNTS_URL = "https://gis.drcog.org/server/rest/services/RDC/BICYCLE_AND_PEDESTRIAN_COUNTS/MapServer/0/query"
DRCOG_BIKE_COUNTS_CACHE = "drcog_bike_counts.json"
DRCOG_ACTIVE_CORRIDORS_URL = "https://gis.drcog.org/server/rest/services/RDC/ACTIVE_TRANSPORTATION_CORRIDORS/MapServer/0/query"
DRCOG_ACTIVE_CORRIDORS_CACHE = "drcog_active_corridors.json"

# DRCOG 2024 Regional Planimetrics Edge-of-Pavement Polygons (High-zoom road curbs & medians)
DRCOG_PAVEMENT_POLYGONS_URL = "https://gis.drcog.org/server/rest/services/RDC/PLANIMETRICS_2024_EDGE_PAVEMENT_POLYGON_TOTAL/MapServer/0/query"
DRCOG_PAVEMENT_CACHE = "drcog_pavement_polygons.json"

# COTREX Trails (Colorado Parks & Wildlife — Regional tier: priority 30)
COTREX_TRAILS_URL = "https://services5.arcgis.com/ttNGmDvKQA7oeDQ3/arcgis/rest/services/COTREXTrails/FeatureServer/0/query"
COTREX_OFFSTREET_CACHE = "cotrex_bike_offstreet_data.json"

BROOMFIELD_STREET_STRESS_MAP = {
    "local": "Low",
    "connector": "Medium",
    "minor arterial": "High",
    "major arterial": "High",
    "primary arterial": "High",
    "regional arterial": "High",
    "freeway": "High",
}


def request_json(url, params=None):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"User-Agent": "BoulderCasualBikeRouter/1.0"})
    with urllib.request.urlopen(request, timeout=90) as response:
        return json.loads(response.read().decode("utf-8"))


def atomic_json_write(path, data):
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, suffix=".tmp") as handle:
        json.dump(data, handle, separators=(",", ":"))
        temp_path = handle.name
    os.replace(temp_path, path)
    os.chmod(path, 0o644)


def iter_line_coordinates(geometry):
    if geometry.get("type") == "LineString":
        yield geometry.get("coordinates", [])
    elif geometry.get("type") == "MultiLineString":
        yield from geometry.get("coordinates", [])


def _round_coord_pair(pt, precision=6):
    return [round(float(pt[0]), precision), round(float(pt[1]), precision)]


def round_geometry_coords(geometry, precision=6):
    """Round coordinate pairs to ~0.1m precision to keep GIS caches lean."""
    if not geometry:
        return geometry
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype == "Point" and isinstance(coords, list) and len(coords) >= 2:
        return {"type": "Point", "coordinates": _round_coord_pair(coords, precision)}
    if gtype == "LineString" and isinstance(coords, list):
        return {
            "type": "LineString",
            "coordinates": [_round_coord_pair(pt, precision) for pt in coords if len(pt) >= 2],
        }
    if gtype == "MultiLineString" and isinstance(coords, list):
        return {
            "type": "MultiLineString",
            "coordinates": [
                [_round_coord_pair(pt, precision) for pt in line if len(pt) >= 2]
                for line in coords
            ],
        }
    if gtype == "Polygon" and isinstance(coords, list):
        return {
            "type": "Polygon",
            "coordinates": [
                [_round_coord_pair(pt, precision) for pt in ring if len(pt) >= 2]
                for ring in coords
            ],
        }
    if gtype == "MultiPolygon" and isinstance(coords, list):
        return {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    [_round_coord_pair(pt, precision) for pt in ring if len(pt) >= 2]
                    for ring in polygon
                ]
                for polygon in coords
            ],
        }
    return geometry


BOULDER_KEEP_PROPERTIES = {
    "boulder_bike_stress_data.json": (
        "BIKESTRESS",
        "FACILITYTYPE",
        "STREETNAME",
        "NAME",
        "SOURCE_PRIORITY",
        "SOURCE_REGION",
    ),
    "boulder_bike_offstreet_data.json": (
        "FACILITYTYPE",
        "NAME",
        "STREETNAME",
        "BICYCLES",
        "EBIKE",
        "COMFORT_CLASS",
        "SOURCE_PRIORITY",
        "SOURCE_REGION",
    ),
    "boulder_playground_data.json": (
        "OBJECTID",
        "GLOBALID",
        "PROPNAME",
        "NAME",
        "PLAYTYPE",
        "SOURCE_REGION",
    ),
}


def slim_boulder_dataset(filename, data, precision=6):
    """Strip unused ArcGIS metadata and round coordinates on City of Boulder GeoJSON."""
    keep_keys = BOULDER_KEEP_PROPERTIES.get(os.path.basename(filename))
    if not keep_keys or not isinstance(data, dict):
        return data
    slim_features = []
    for feature in data.get("features", []):
        props = feature.get("properties") or {}
        slim_props = {key: props[key] for key in keep_keys if key in props and props[key] is not None}
        if "SOURCE_REGION" not in slim_props:
            slim_props["SOURCE_REGION"] = "boulder"
        if "SOURCE_PRIORITY" in keep_keys and "SOURCE_PRIORITY" not in slim_props:
            slim_props["SOURCE_PRIORITY"] = SOURCE_PRIORITY_CITY
        slim_features.append({
            "type": "Feature",
            "geometry": round_geometry_coords(feature.get("geometry"), precision=precision),
            "properties": slim_props,
        })
    result = {"type": "FeatureCollection", "features": slim_features}
    if isinstance(data.get("metadata"), dict):
        result["metadata"] = data["metadata"]
    return result


def validate_line_collection(features, label="GIS dataset"):
    if not features:
        raise ValueError(f"{label} returned no eligible line features")
    bounds = [180.0, 90.0, -180.0, -90.0]
    coordinate_count = 0
    for feature in features:
        for line in iter_line_coordinates(feature["geometry"]):
            for coordinate in line:
                if len(coordinate) < 2:
                    raise ValueError(f"{label} geometry contains an invalid coordinate")
                lon, lat = coordinate[:2]
                if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                    raise ValueError(f"{label} geometry is not WGS84")
                bounds = [min(bounds[0], lon), min(bounds[1], lat), max(bounds[2], lon), max(bounds[3], lat)]
                coordinate_count += 1
    if coordinate_count == 0:
        raise ValueError(f"{label} contains no line coordinates")
    return bounds


def fetch_arcgis_geojson_pages(
    url,
    where="1=1",
    out_fields="*",
    order_by="OBJECTID",
    bbox=None,
    page_size=ARCGIS_PAGE_SIZE,
    geometry_precision=None,
):
    features = []
    offset = 0
    base_params = {
        "where": where,
        "outFields": out_fields,
        "returnGeometry": "true",
        "outSR": 4326,
        "f": "geojson",
        "orderByFields": order_by,
        "resultRecordCount": page_size,
    }
    if geometry_precision is not None:
        base_params["geometryPrecision"] = int(geometry_precision)
    if bbox is not None:
        base_params.update({
            "geometry": ",".join(str(v) for v in bbox),
            "geometryType": "esriGeometryEnvelope",
            "inSR": 4326,
            "spatialRel": "esriSpatialRelIntersects",
        })
    while True:
        params = dict(base_params, resultOffset=offset)
        page = request_json(url, params)
        if not isinstance(page, dict):
            raise RuntimeError(f"Unexpected ArcGIS response type at {url}: {type(page).__name__}")
        if "error" in page:
            raise RuntimeError(f"ArcGIS query error at {url}: {page['error']}")
        page_features = page.get("features")
        if not isinstance(page_features, list):
            raise RuntimeError(f"ArcGIS response missing features list at {url}")
        features.extend(page_features)
        if len(page_features) < page_size:
            break
        offset += len(page_features)
    return features


# --- Broomfield Normalizers (City GIS: priority 10) ---

_BROOMFIELD_GENERIC_NAMES = {
    "",
    "none",
    "null",
    "n/a",
    "unknown",
    "field",
    "new",
    "bikeway",
    "bikeway eastbound",
    "bikeway westbound",
    "bikeway northbound",
    "bikeway southbound",
    "neighborhood trail connection",
}

_TRAIL_NAME_ACRONYMS = {"us": "US", "sh": "SH", "co": "CO", "lobo": "LoBo", "nw": "NW", "ne": "NE", "sw": "SW", "se": "SE"}


def _title_case_trail_name(raw_name):
    text = re.sub(r"\s+", " ", str(raw_name or "").strip())
    if not text:
        return ""
    if text != text.upper():
        return text
    words = []
    for tok in text.split(" "):
        low = tok.lower()
        if low in _TRAIL_NAME_ACRONYMS:
            words.append(_TRAIL_NAME_ACRONYMS[low])
        elif "-" in tok:
            parts = [
                _TRAIL_NAME_ACRONYMS.get(p.lower(), p.capitalize())
                for p in tok.split("-")
            ]
            words.append("-".join(parts))
        else:
            words.append(tok.capitalize())
    return " ".join(words)


def _extract_broomfield_trail_name(properties):
    """Extract the best human-readable trail name from Broomfield Trails ArcGIS attributes."""
    candidates = [
        properties.get("SITE_NAME"),
        properties.get("ALTERNATE_NAME"),
        properties.get("USER_COMMENT"),
    ]
    historic = str(properties.get("HISTORIC_VALUES") or "")
    match = re.search(r"System Name:\s*([^,]+)", historic)
    if match:
        candidates.append(match.group(1))

    fallback_generic = None
    for raw in candidates:
        cleaned = re.sub(r"\s+", " ", str(raw or "").strip())
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in _BROOMFIELD_GENERIC_NAMES:
            if low == "neighborhood trail connection" and fallback_generic is None:
                fallback_generic = "Neighborhood Trail"
            continue
        return _title_case_trail_name(cleaned)
    return fallback_generic or "Unnamed Broomfield Trail"


def normalize_broomfield_trail(feature):
    properties = feature.get("properties") or {}
    status = str(properties.get("STATUS") or "").strip().upper()
    bike_allowed = str(properties.get("BAT_BIKE") or "").strip().lower()
    geometry = feature.get("geometry") or {}
    if status != "EXISTING" or bike_allowed not in {"yes", "y", "true", "1"}:
        return None
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    trail_type = str(properties.get("TRAIL_TYPE") or properties.get("BAT_TRAILTYPE") or "").strip()
    bat_trail_type = str(properties.get("BAT_TRAILTYPE") or "").strip()
    surface_type = str(properties.get("BAT_SURTYPE") or "").strip()
    facility_types = {
        "multi-use path": "Multi-Use Path",
        "soft surface trail": "Soft Surface Trail",
        "on-street bike lane": "On-Street Bike Lane",
        "detached sidewalk": "Sidewalk",
        "attached sidewalk": "Sidewalk",
        "8ft attached sidewalk": "Sidewalk",
        "cross-walk": "Pedestrian Path",
    }
    facility_type = facility_types.get(trail_type.lower())
    if facility_type is None:
        return None
    normalized = {
        "FACILITYTYPE": facility_type,
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": _extract_broomfield_trail_name(properties),
        "SOURCE_REGION": "broomfield",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_TRAIL_TYPE": trail_type,
        "SOURCE_BAT_TRAILTYPE": bat_trail_type,
        "SOURCE_SURFACE_TYPE": surface_type,
        "COMFORT_CLASS": "soft_surface" if "soft" in surface_type.lower() else "hard_surface",
    }
    raw_width = properties.get("WIDTH")
    if isinstance(raw_width, (int, float)) and raw_width > 0:
        normalized["WIDTH_FT"] = int(round(raw_width))
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": normalized,
    }


def normalize_broomfield_street_stress(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    func_class = str(properties.get("FUNCTIONAL_CLASS") or "").strip()
    stress = BROOMFIELD_STREET_STRESS_MAP.get(func_class.lower())
    if not stress:
        return None
    street_name = (properties.get("FULL_STREETNAME") or properties.get("STREET_NAME") or "Unnamed Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": street_name,
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Streets",
            "SOURCE_CLASS": func_class,
        },
    }


def normalize_broomfield_bike_lane(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("Trail_Status") or "").strip().lower()
    if status != "existing lane":
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "None",
            "FACILITYTYPE": "On-Street Bike Lane",
            "STREETNAME": "Broomfield Bike Lane",
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Bike_Lanes",
            "SOURCE_CLASS": properties.get("Trail_Type") or "On-street Bike Lane",
        },
    }


def normalize_broomfield_low_stress_onstreet(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    corridor_type = str(properties.get("Type") or "").strip().lower()
    if corridor_type != "on-street bike":
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "Low",
            "FACILITYTYPE": "Designated Bike Route",
            "STREETNAME": "Broomfield Low-Stress Bikeway",
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Low_Stress_Network",
            "SOURCE_CLASS": properties.get("Type") or "On-Street Bike",
        },
    }


def normalize_broomfield_park_playground(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") != "Point":
        return None
    amenities = str(properties.get("AMENITIES") or "").lower()
    if "playground" not in amenities:
        return None
    place_name = str(properties.get("PLACE_NAME") or "").strip()
    if not place_name:
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "OBJECTID": properties.get("OBJECTID") or properties.get("GIS_ID"),
            "PROPNAME": place_name,
            "NAME": f"{place_name} Playground",
            "PLAYTYPE": "Park Playground",
            "SITE_TYPE": properties.get("SITE_TYPE") or "Park",
            "ADDRESS": properties.get("ADDRESS") or "",
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "OpenspaceParksTrails",
        },
    }


# --- Boulder County Normalizers (County BLTS / BikeLinks / Trails: priority 20) ---

def classify_boulder_county_blts(feature_type_code, speed_limit):
    """Map Boulder County street CFCC + speed limit to canonical Low/Medium/High stress."""
    code = str(feature_type_code or "").strip().upper()
    try:
        speed = int(speed_limit) if speed_limit is not None else 0
    except (TypeError, ValueError):
        speed = 0

    if code in {"A10", "A11", "A15", "A20", "A21", "A25"} or speed >= 40:
        return "High"
    if code in {"A30", "A31", "A34", "A35"} or 30 <= speed < 40:
        return "Medium"
    if code in {"A40", "A41", "A45"}:
        return "Low"
    return None


def normalize_boulder_county_street_blts(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    code = str(properties.get("FEATURETYPECODE") or "").strip().upper()
    speed = properties.get("SPEEDLIMIT")
    stress = classify_boulder_county_blts(code, speed)
    if not stress:
        return None
    street_name = (properties.get("LABELNAME") or properties.get("STREETNAME") or "Unnamed Road").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": street_name,
            "SPEEDLIMIT": speed,
            "SOURCE_REGION": "boulder_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "STREETS_BLTS",
            "SOURCE_CLASS": code,
        },
    }


def normalize_boulder_county_bikelinks(feature):
    """Normalize Boulder County BikeLinksWeb/MapServer/1 into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None

    cls = properties.get("BIKELINKSCLASS")
    location = str(properties.get("LOCATION") or "Boulder County").strip()
    geom = round_geometry_coords(geometry)

    # Off-street paths
    if cls == 3:  # Multi-Use Path (paved)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": f"{location} Multi-Use Path",
                "SOURCE_REGION": "boulder_county",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
                "SOURCE_LAYER": "BikeLinksWeb",
                "COMFORT_CLASS": "hard_surface",
            },
        }
    if cls == 1:  # Multi-Use Path (soft surface)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": f"{location} Soft Surface Trail",
                "SOURCE_REGION": "boulder_county",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
                "SOURCE_LAYER": "BikeLinksWeb",
                "COMFORT_CLASS": "soft_surface",
            },
        }

    # On-street facilities
    onstreet_map = {
        2: ("None", "On-Street Bike Lane"),
        6: ("None", "On-Street Bike Lane"),
        7: ("None", "Contra Flow Bike Lane"),
        4: ("Low", "Designated Bike Route"),
        5: ("None", "Bikeable Shoulder"),
    }
    mapped = onstreet_map.get(cls)
    if not mapped:
        return None, None

    stress, facility_type = mapped
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": facility_type,
            "STREETNAME": f"{location} {facility_type}",
            "SOURCE_REGION": "boulder_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "BikeLinksWeb",
            "SOURCE_CLASS": str(cls),
        },
    }, None


def normalize_boulder_county_trail(feature, source_layer):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    # Filter closed or no-bike trails
    seg_status = str(properties.get("SegmentStatus") or properties.get("ASSETSTATUS") or "Open").strip().lower()
    if seg_status in {"closed", "retired", "planned", "proposed"}:
        return None
    bikes = str(properties.get("BIKES") or "Yes").strip().lower()
    if bikes in {"no", "n", "false", "0"}:
        return None

    ebike_raw = str(properties.get("ELECTRICBIKE") or "Yes").strip().lower()
    ebike = "No" if ebike_raw in {"no", "n", "false", "0"} else "Yes"

    raw_type = str(
        properties.get("MULTIMODAL_TRAIL_TYPE")
        or properties.get("TRAIL_CATEGORY")
        or properties.get("TRAILTYPE")
        or ""
    ).strip().lower()
    surface = str(
        properties.get("SURFACETYPE")
        or properties.get("PAVETYPE")
        or properties.get("SURFACEMATERIAL")
        or ""
    ).strip().lower()

    soft_surface_keywords = (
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
    if "sidewalk" in raw_type:
        facility_type = "Sidewalk"
        comfort = "hard_surface"
    elif any(k in surface for k in soft_surface_keywords):
        facility_type = "Soft Surface Trail"
        comfort = "soft_surface"
    elif any(k in surface for k in ("concrete", "asphalt", "paved")) or "multi-use" in raw_type or "bikeway" in raw_type:
        facility_type = "Multi-Use Path"
        comfort = "hard_surface"
    else:
        facility_type = "Soft Surface Trail"
        comfort = "soft_surface"

    name = (
        properties.get("TRAILNAME")
        or properties.get("FEAT_NAME")
        or properties.get("TRAIL_SYSTEM")
        or "Boulder County Trail"
    )
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": facility_type,
            "BICYCLES": "Yes",
            "EBIKE": ebike,
            "NAME": str(name).strip(),
            "SOURCE_REGION": "boulder_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": source_layer,
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": comfort,
        },
    }


# --- DRCOG Regional Normalizers (Regional tier: priority 30) ---

def normalize_drcog_facility(feature):
    """Normalize DRCOG bicycle_facility_inventory into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None


    status = str(properties.get("status") or "").strip().upper()
    if status != "EXISTING":
        return None, None


    fac_type = str(properties.get("fac_type") or "").strip().upper()
    surface = str(properties.get("surface") or "").strip().upper()
    name = str(properties.get("name") or properties.get("alt_name") or "DRCOG Bikeway").strip()
    geom = round_geometry_coords(geometry)

    # On-street facilities
    if fac_type == "SEPARATED BICYCLE LANE":
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Protected Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None
    if fac_type in {"BICYCLE LANE", "BUFFERED BICYCLE LANE"}:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None
    if fac_type in {"BIKE BOULEVARD", "NEIGHBORHOOD BIKEWAY", "SIGNED ROUTE", "SHARED ROADWAY"}:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Designated Bike Route",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None
    if "SHOULDER" in fac_type:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "Bikeable Shoulder",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None

    # Off-street paths
    if fac_type in {"SHARED USE PATH", "SIDEPATH", "LOCAL PATH", "UNPAVED PATH"}:
        is_unpaved = fac_type == "UNPAVED PATH" or surface == "UNPAVED"
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail" if is_unpaved else "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "soft_surface" if is_unpaved else "hard_surface",
            },
        }
    return None, None


# --- COTREX Trails Normalizer (CPW Regional tier: priority 30) ---

def normalize_cotrex_trail(feature):
    """Normalize a CPW COTREX trail feature into our canonical offstreet GeoJSON schema."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    bike_raw = str(properties.get("bike") or "").strip().lower()
    if bike_raw in {"no", "n", "false", "0", "prohibited", "closed"}:
        bicycles_allowed = "No"
    else:
        bicycles_allowed = "Yes"

    surface_raw = str(properties.get("surface") or "").strip()
    surface_low = surface_raw.lower()
    if any(tok in surface_low for tok in ("paved", "asphalt", "concrete", "hard", "chip")):
        facility_type = "Multi-Use Path"
        comfort_class = "hard_surface"
    elif any(
        tok in surface_low
        for tok in ("dirt", "gravel", "crushed", "stone", "natural", "soil", "native", "unpaved", "sand", "rock", "grass", "soft")
    ):
        facility_type = "Soft Surface Trail"
        comfort_class = "soft_surface"
    else:
        # Unknown/blank surface on COTREX defaults to Soft Surface Trail (conservative for casual cycling)
        facility_type = "Soft Surface Trail"
        comfort_class = "soft_surface"

    name = (
        str(properties.get("name") or "").strip()
        or str(properties.get("name_1") or "").strip()
        or str(properties.get("name_2") or "").strip()
        or "COTREX Trail"
    )
    manager = str(properties.get("manager") or "").strip()
    plowed = str(properties.get("plowed") or "").strip()
    seasonality = str(properties.get("seasonalit") or properties.get("seasonality") or "").strip()

    normalized_props = {
        "FACILITYTYPE": facility_type,
        "BICYCLES": bicycles_allowed,
        "EBIKE": "No" if bicycles_allowed == "No" else "Yes",
        "NAME": name,
        "SOURCE_REGION": "cotrex",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
        "SOURCE_LAYER": "COTREXTrails",
        "SOURCE_SURFACE_TYPE": surface_raw,
        "COMFORT_CLASS": comfort_class,
    }
    if manager:
        normalized_props["MANAGER"] = manager
    if plowed:
        normalized_props["PLOWED"] = plowed
    if seasonality:
        normalized_props["SEASONALITY"] = seasonality

    return {
        "type": "Feature",
        "id": feature.get("id") or properties.get("FID"),
        "geometry": round_geometry_coords(geometry),
        "properties": normalized_props,
    }


def fetch_cotrex_data(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        COTREX_TRAILS_URL,
        where="1=1",
        out_fields="FID,name,name_1,name_2,surface,bike,type,manager,plowed,seasonalit",
        order_by="FID",
        bbox=bbox,
        page_size=ARCGIS_PAGE_SIZE,
    )
    normalized = [item for f in raw_features if (item := normalize_cotrex_trail(f))]
    return _build_collection(
        normalized,
        [COTREX_TRAILS_URL],
        label="COTREX Trails (CPW)",
    )


# --- DRCOG Bike Counts & Active Transportation Corridors ---

def aggregate_drcog_bike_counts(raw_features):
    """Aggregate raw DRCOG count rows by COUNT_LOC_ID into median/mean daily bicycle volume."""
    grouped = {}
    for feat in raw_features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        count_type = str(props.get("COUNT_TYPE") or "").strip().lower()
        if count_type and "bike" not in count_type and "bicycl" not in count_type:
            continue
        raw_total = props.get("COUNT_TOTAL")
        if raw_total is None:
            continue
        try:
            total = float(raw_total)
        except (TypeError, ValueError):
            continue
        if total < 0:
            continue

        # Normalize partial-day counts cautiously only when HOURS is valid (prefer >= 8h)
        try:
            hours = float(props.get("HOURS") or 24.0)
        except (TypeError, ValueError):
            hours = 24.0
        if hours <= 0:
            hours = 24.0
        daily_est = total if hours >= 20.0 else total * (24.0 / max(hours, 4.0))

        coords = geom.get("coordinates") if geom.get("type") == "Point" else None
        lon = props.get("LONG")
        lat = props.get("LAT")
        if (lon is None or lat is None) and isinstance(coords, list) and len(coords) >= 2:
            lon, lat = coords[0], coords[1]
        if lon is None or lat is None:
            continue
        try:
            lon_f = round(float(lon), 6)
            lat_f = round(float(lat), 6)
        except (TypeError, ValueError):
            continue

        loc_id = str(props.get("COUNT_LOC_ID") or "").strip() or f"{lat_f:.5f},{lon_f:.5f}"
        entry = grouped.get(loc_id)
        if entry is None:
            entry = {
                "count_loc_id": loc_id,
                "name": str(props.get("NAME") or "DRCOG Count Station").strip(),
                "county": str(props.get("COUNTY") or "").strip(),
                "data_source": str(props.get("DATA_SOURCE") or "").strip(),
                "loc_detail": str(props.get("Loc_Detail") or "").strip(),
                "lat": lat_f,
                "lon": lon_f,
                "daily_values": [],
                "years": [],
            }
            grouped[loc_id] = entry
        entry["daily_values"].append(daily_est)
        year_str = str(props.get("YEAR") or "").strip()
        if year_str.isdigit():
            entry["years"].append(int(year_str))

    features = []
    for loc_id, entry in sorted(grouped.items()):
        vals = sorted(entry["daily_values"])
        n = len(vals)
        mid = n // 2
        median_v = vals[mid] if n % 2 == 1 else (vals[mid - 1] + vals[mid]) / 2.0
        mean_v = sum(vals) / n
        props = {
            "COUNT_LOC_ID": loc_id,
            "NAME": entry["name"],
            "COUNTY": entry["county"],
            "DATA_SOURCE": entry["data_source"],
            "LOC_DETAIL": entry["loc_detail"],
            "MEDIAN_DAILY_BIKES": round(median_v, 1),
            "MEAN_DAILY_BIKES": round(mean_v, 1),
            "SAMPLE_COUNT": n,
            "LATEST_YEAR": max(entry["years"]) if entry["years"] else None,
            "SOURCE_REGION": "drcog",
        }
        features.append({
            "type": "Feature",
            "id": loc_id,
            "geometry": {"type": "Point", "coordinates": [entry["lon"], entry["lat"]]},
            "properties": props,
        })
    return features


def fetch_drcog_bike_counts(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        DRCOG_BIKE_COUNTS_URL,
        where="COUNT_TYPE = 'Bicycle'",
        out_fields="OBJECTID,NAME,COUNT_LOC_ID,COUNTY,LONG,LAT,DATA_SOURCE,HOURS,YEAR,COUNT_TOTAL,COUNT_TYPE,Loc_Detail",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=ARCGIS_PAGE_SIZE,
    )
    aggregated = aggregate_drcog_bike_counts(raw_features)
    return _build_collection(
        aggregated,
        [DRCOG_BIKE_COUNTS_URL],
        label="DRCOG Bicycle Counts",
        validate_lines=False,
    )


def normalize_drcog_active_corridor(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    name = str(properties.get("name") or properties.get("alt_name") or "DRCOG Active Corridor").strip()
    if not name:
        name = "DRCOG Active Corridor"
    return {
        "type": "Feature",
        "id": feature.get("id") or properties.get("objectid"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "NAME": name,
            "FAC_TYPE": str(properties.get("fac_type") or "").strip(),
            "STATUS": str(properties.get("status") or "").strip(),
            "SURFACE": str(properties.get("surface") or "").strip(),
            "ATC": str(properties.get("atc") or "YES").strip(),
            "ON_OFF": str(properties.get("on_off") or "").strip(),
            "SOURCE_REGION": "drcog",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
            "SOURCE_LAYER": "DRCOG_ATC",
        },
    }


def fetch_drcog_active_corridors(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        DRCOG_ACTIVE_CORRIDORS_URL,
        where="1=1",
        out_fields="objectid,fac_type,status,name,alt_name,surface,atc,on_off",
        order_by="objectid",
        bbox=bbox,
        page_size=ARCGIS_PAGE_SIZE,
    )
    normalized = [item for f in raw_features if (item := normalize_drcog_active_corridor(f))]
    return _build_collection(
        normalized,
        [DRCOG_ACTIVE_CORRIDORS_URL],
        label="DRCOG Active Transportation Corridors",
    )


# --- Fetch & Wrap Helpers ---

def _build_collection(features, source_urls, label, validate_lines=True):
    bounds = validate_line_collection(features, label=label) if validate_lines else None
    checksum = hashlib.sha256(json.dumps(features, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    metadata = {
        "source_urls": source_urls if isinstance(source_urls, list) else [source_urls],
        "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "feature_count": len(features),
        "sha256": checksum,
    }
    if bounds is not None:
        metadata["bounds"] = bounds
    return {
        "type": "FeatureCollection",
        "features": features,
        "metadata": metadata,
    }


def fetch_broomfield_stress():
    where_streets = (
        "FUNCTIONAL_CLASS IN ('Local','Connector','Minor Arterial',"
        "'Major Arterial','Primary Arterial','Regional Arterial','Freeway')"
    )
    raw_streets = fetch_arcgis_geojson_pages(
        BROOMFIELD_STREETS_URL,
        where=where_streets,
        out_fields="OBJECTID,FULL_STREETNAME,STREET_NAME,FUNCTIONAL_CLASS",
        order_by="OBJECTID",
    )
    raw_bike_lanes = fetch_arcgis_geojson_pages(
        BROOMFIELD_BIKE_LANES_URL,
        where="Trail_Status = 'Existing Lane'",
        out_fields="ObjectId,Trail_Type,Trail_Status",
        order_by="ObjectId",
    )
    raw_low_stress = fetch_arcgis_geojson_pages(
        BROOMFIELD_LOW_STRESS_URL,
        where="Type = 'On-Street Bike'",
        out_fields="ObjectId,Type",
        order_by="ObjectId",
    )

    normalized = []
    normalized.extend(item for f in raw_streets if (item := normalize_broomfield_street_stress(f)))
    normalized.extend(item for f in raw_bike_lanes if (item := normalize_broomfield_bike_lane(f)))
    normalized.extend(item for f in raw_low_stress if (item := normalize_broomfield_low_stress_onstreet(f)))

    return _build_collection(
        normalized,
        [BROOMFIELD_STREETS_URL, BROOMFIELD_BIKE_LANES_URL, BROOMFIELD_LOW_STRESS_URL],
        label="Broomfield Stress",
    )


def fetch_broomfield_trails():
    features = fetch_arcgis_geojson_pages(BROOMFIELD_TRAILS_URL, where="1=1", out_fields="*", order_by="OBJECTID")
    normalized = [item for feature in features if (item := normalize_broomfield_trail(feature))]
    collection = _build_collection(normalized, [BROOMFIELD_TRAILS_URL], label="Broomfield Trails")
    collection["metadata"]["source_item_id"] = BROOMFIELD_TRAILS_ITEM_ID
    collection["metadata"]["source_url"] = BROOMFIELD_TRAILS_URL
    collection["metadata"]["source_feature_count"] = len(features)
    return collection


def fetch_broomfield_playgrounds():
    raw_sites = fetch_arcgis_geojson_pages(
        BROOMFIELD_PARKS_SITES_URL,
        where="1=1",
        out_fields="OBJECTID,GIS_ID,PLACE_NAME,ADDRESS,SITE_TYPE,AMENITIES",
        order_by="OBJECTID",
    )
    normalized = [item for f in raw_sites if (item := normalize_broomfield_park_playground(f))]
    return _build_collection(
        normalized,
        [BROOMFIELD_PARKS_SITES_URL],
        label="Broomfield Playgrounds",
        validate_lines=False,
    )


def fetch_boulder_county_data(bbox=REGIONAL_QUERY_BBOX):
    raw_streets = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_STREETS_URL,
        where="FEATURETYPECODE IN ('A10','A11','A15','A20','A21','A25','A30','A31','A34','A35','A40','A41','A45')",
        out_fields="OBJECTID,LABELNAME,STREETNAME,FEATURETYPECODE,SPEEDLIMIT,LCOM",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_bikelinks = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_BIKELINKS_URL,
        where="1=1",
        out_fields="OBJECTID,BIKELINKSCLASS,LOCATION",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_multimodal = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_MULTIMODAL_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,MULTIMODAL_TRAIL_TYPE,TRAIL_SYSTEM,SURFACETYPE,ASSETSTATUS",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_regional = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_REGIONAL_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,FEAT_NAME,TRAIL_CATEGORY,PAVETYPE",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_pos = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_POS_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,TRAILNAME,TRAILTYPE,SURFACEMATERIAL,BIKES,ELECTRICBIKE,SegmentStatus",
        order_by="OBJECTID",
        bbox=bbox,
    )

    stress_features = []
    offstreet_features = []

    for f in raw_streets:
        item = normalize_boulder_county_street_blts(f)
        if item:
            stress_features.append(item)

    for f in raw_bikelinks:
        s_item, o_item = normalize_boulder_county_bikelinks(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)

    for layer_name, raw_list in [
        ("PW_Multimodal_Trails", raw_multimodal),
        ("POS_RegionalTrails", raw_regional),
        ("POS_Trails", raw_pos),
    ]:
        for f in raw_list:
            item = normalize_boulder_county_trail(f, layer_name)
            if item:
                offstreet_features.append(item)

    stress_collection = _build_collection(
        stress_features,
        [BOULDER_COUNTY_STREETS_URL, BOULDER_COUNTY_BIKELINKS_URL],
        label="Boulder County Stress & BikeLinks",
    )
    offstreet_collection = _build_collection(
        offstreet_features,
        [
            BOULDER_COUNTY_BIKELINKS_URL,
            BOULDER_COUNTY_MULTIMODAL_TRAILS_URL,
            BOULDER_COUNTY_REGIONAL_TRAILS_URL,
            BOULDER_COUNTY_POS_TRAILS_URL,
        ],
        label="Boulder County Trails & Multi-Use Paths",
    )
    return stress_collection, offstreet_collection


def fetch_drcog_data(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        DRCOG_BIKE_INVENTORY_URL,
        where="status = 'EXISTING'",
        out_fields="objectid,fac_type,status,name,alt_name,surface,on_off",
        order_by="objectid",
        bbox=bbox,
        page_size=2000,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_features:
        s_item, o_item = normalize_drcog_facility(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)

    stress_collection = _build_collection(
        stress_features,
        [DRCOG_BIKE_INVENTORY_URL],
        label="DRCOG On-Street Bicycle Facilities",
    )
    offstreet_collection = _build_collection(
        offstreet_features,
        [DRCOG_BIKE_INVENTORY_URL],
        label="DRCOG Off-Street Bicycle Facilities",
    )
    return stress_collection, offstreet_collection


# --- Sync Orchestrators ---

def sync_boulder(backend_dir, replaced_regions):
    for filename, url in BOULDER_DATASETS.items():
        data = request_json(url)
        if not data.get("features"):
            raise ValueError(f"{filename} returned no features")
        data = slim_boulder_dataset(filename, data)
        atomic_json_write(os.path.join(backend_dir, filename), data)
        if filename in ["boulder_bike_stress_data.json", "boulder_bike_offstreet_data.json"]:
            replaced_regions.add("boulder")
        print(f"Saved {filename} ({len(data['features'])} features)")


def sync_broomfield(backend_dir, replaced_regions):
    trails_data = fetch_broomfield_trails()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_TRAILS_CACHE), trails_data)
    replaced_regions.add("broomfield")
    print(f"Saved {BROOMFIELD_TRAILS_CACHE} ({len(trails_data['features'])} features)")

    stress_data = fetch_broomfield_stress()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_STRESS_CACHE), stress_data)
    replaced_regions.add("broomfield")
    print(f"Saved {BROOMFIELD_STRESS_CACHE} ({len(stress_data['features'])} features)")

    playgrounds_data = fetch_broomfield_playgrounds()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_PLAYGROUNDS_CACHE), playgrounds_data)
    print(f"Saved {BROOMFIELD_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} features)")


def sync_boulder_county(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_boulder_county_data()
    atomic_json_write(os.path.join(backend_dir, BOULDER_COUNTY_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, BOULDER_COUNTY_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {BOULDER_COUNTY_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {BOULDER_COUNTY_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_drcog(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_drcog_data()
    atomic_json_write(os.path.join(backend_dir, DRCOG_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, DRCOG_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {DRCOG_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {DRCOG_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")

    counts_data = fetch_drcog_bike_counts()
    atomic_json_write(os.path.join(backend_dir, DRCOG_BIKE_COUNTS_CACHE), counts_data)
    print(f"Saved {DRCOG_BIKE_COUNTS_CACHE} ({len(counts_data['features'])} stations)")

    corridors_data = fetch_drcog_active_corridors()
    atomic_json_write(os.path.join(backend_dir, DRCOG_ACTIVE_CORRIDORS_CACHE), corridors_data)
    print(f"Saved {DRCOG_ACTIVE_CORRIDORS_CACHE} ({len(corridors_data['features'])} features)")


def _round_polygon_coords(coords, decimals=6):
    if not isinstance(coords, list):
        return coords
    if coords and isinstance(coords[0], (int, float)):
        return [round(float(coords[0]), decimals), round(float(coords[1]), decimals)]
    return [_round_polygon_coords(item, decimals) for item in coords]


def classify_drcog_pavement_kind(raw_type, raw_surface):
    t = str(raw_type or "").strip().lower()
    s = str(raw_surface or "").strip().lower()
    if t == "median":
        if s == "paved":
            return "median"
        return "median_green"
    if t == "corridor":
        if s == "unpaved":
            return "corridor_unpaved"
        return "corridor"
    return None


def fetch_drcog_pavement_polygons(bbox=REGIONAL_QUERY_BBOX, page_size=250):
    """Fetch DRCOG 2024 Regional Planimetrics Edge-of-Pavement polygons for the Front Range."""
    raw_features = fetch_arcgis_geojson_pages(
        DRCOG_PAVEMENT_POLYGONS_URL,
        out_fields="OBJECTID,Type,Surface",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=page_size,
        geometry_precision=6,
    )
    normalized = []
    for feat in raw_features:
        if not isinstance(feat, dict):
            continue
        geom = feat.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        coords = geom.get("coordinates")
        if not coords:
            continue
        props = feat.get("properties") or {}
        pave_kind = classify_drcog_pavement_kind(props.get("Type"), props.get("Surface"))
        if not pave_kind:
            continue
        normalized.append({
            "type": "Feature",
            "properties": {
                "pave_kind": pave_kind,
            },
            "geometry": {
                "type": geom["type"],
                "coordinates": _round_polygon_coords(coords, decimals=6),
            },
        })
    return {
        "type": "FeatureCollection",
        "metadata": {
            "source": "DRCOG 2024 Regional Planimetrics Edge of Pavement Polygons",
            "url": DRCOG_PAVEMENT_POLYGONS_URL,
            "bbox": list(bbox) if bbox is not None else None,
            "feature_count": len(normalized),
        },
        "features": normalized,
    }


def sync_drcog_pavement(backend_dir):
    pavement_data = fetch_drcog_pavement_polygons()
    out_path = os.path.join(backend_dir, DRCOG_PAVEMENT_CACHE)
    atomic_json_write(out_path, pavement_data)
    size_mb = os.path.getsize(out_path) / (1024.0 * 1024.0)
    print(f"Saved {DRCOG_PAVEMENT_CACHE} ({len(pavement_data['features'])} polygons, {size_mb:.1f} MiB)")
    return out_path


def sync_cotrex(backend_dir, replaced_regions):
    cotrex_data = fetch_cotrex_data()
    atomic_json_write(os.path.join(backend_dir, COTREX_OFFSTREET_CACHE), cotrex_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {COTREX_OFFSTREET_CACHE} ({len(cotrex_data['features'])} features)")


def main():
    parser = argparse.ArgumentParser(description="Refresh validated routing GIS caches")
    parser.add_argument("--boulder", action="store_true", help="refresh City of Boulder GIS caches")
    parser.add_argument("--broomfield", action="store_true", help="refresh City & County of Broomfield GIS caches")
    parser.add_argument("--boulder-county", action="store_true", help="refresh Boulder County BLTS, BikeLinks, and Trails caches")
    parser.add_argument("--drcog", action="store_true", help="refresh DRCOG Regional Bicycle Facility Inventory, Counts, and Active Corridors caches")
    parser.add_argument("--drcog-calibration", action="store_true", help="refresh only DRCOG Bike Counts and Active Transportation Corridors caches")
    parser.add_argument("--pavement", action="store_true", help="refresh DRCOG 2024 Edge-of-Pavement polygon cache for high-zoom road rendering")
    parser.add_argument("--cotrex", action="store_true", help="refresh CPW COTREX Trails cache")
    parser.add_argument("--elevation", action="store_true", help="refresh USGS 3DEP 1/3 arc-second compact elevation grid")
    parser.add_argument("--build-tiles", action="store_true", help="rebuild bike-routes.pmtiles vector tiles")
    parser.add_argument("--no-build-tiles", action="store_true", help="skip rebuilding bike-routes.pmtiles after GIS sync")
    args = parser.parse_args()
    backend_dir = os.path.dirname(os.path.abspath(__file__))

    want_boulder = getattr(args, "boulder", False) is True
    want_broomfield = getattr(args, "broomfield", False) is True
    want_boulder_county = getattr(args, "boulder_county", False) is True
    want_drcog = getattr(args, "drcog", False) is True
    want_drcog_cal = getattr(args, "drcog_calibration", False) is True
    want_pavement = getattr(args, "pavement", False) is True
    want_cotrex = getattr(args, "cotrex", False) is True
    want_elevation = getattr(args, "elevation", False) is True
    any_data_flag = any([
        want_boulder,
        want_broomfield,
        want_boulder_county,
        want_drcog,
        want_drcog_cal,
        want_pavement,
        want_cotrex,
        want_elevation,
    ])
    want_tiles_only = getattr(args, "build_tiles", False) is True and not any_data_flag

    if not want_tiles_only and not any_data_flag:
        want_boulder = want_broomfield = want_boulder_county = want_drcog = want_cotrex = True

    replaced_regions = set()
    try:
        if want_boulder:
            sync_boulder(backend_dir, replaced_regions)
        if want_broomfield:
            sync_broomfield(backend_dir, replaced_regions)
        if want_boulder_county:
            sync_boulder_county(backend_dir, replaced_regions)
        if want_drcog:
            sync_drcog(backend_dir, replaced_regions)
        elif want_drcog_cal:
            counts_data = fetch_drcog_bike_counts()
            atomic_json_write(os.path.join(backend_dir, DRCOG_BIKE_COUNTS_CACHE), counts_data)
            print(f"Saved {DRCOG_BIKE_COUNTS_CACHE} ({len(counts_data['features'])} stations)")
            corridors_data = fetch_drcog_active_corridors()
            atomic_json_write(os.path.join(backend_dir, DRCOG_ACTIVE_CORRIDORS_CACHE), corridors_data)
            print(f"Saved {DRCOG_ACTIVE_CORRIDORS_CACHE} ({len(corridors_data['features'])} features)")
        if want_cotrex:
            sync_cotrex(backend_dir, replaced_regions)
        if want_pavement:
            sync_drcog_pavement(backend_dir)
        if want_elevation:
            from sync_elevation_data import sync_elevation_data

            sync_elevation_data(backend_dir=backend_dir)
            replaced_regions.add(UNIFIED_GRAPH_ID)
    finally:
        if replaced_regions:
            replaced_regions.add(UNIFIED_GRAPH_ID)
        for region_id in sorted(replaced_regions):
            success, reason = invalidate_graph_cache(region_id)
            print(f"Proactive cache invalidation for {region_id}: {reason}")

    should_build_tiles = (
        getattr(args, "build_tiles", False)
        or (bool(replaced_regions) and not getattr(args, "no_build_tiles", False))
    )
    if should_build_tiles:
        from build_tiles import build_bike_routes_tiles

        build_bike_routes_tiles()


if __name__ == "__main__":
    main()
