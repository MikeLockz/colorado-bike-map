"""Shared stdlib geometry, label hygiene/merging, and authority helpers for tile_pipeline."""

from __future__ import annotations

import copy
import math
import re

DEFAULT_LAYER_NAME = "bike_routes"
DEFAULT_MIN_ZOOM = 8
DEFAULT_MAX_ZOOM = 15

# Ground-scale physical widths (meters) aligned with MUTCD/NACTO standards and DRCOG pavement curbs.
DEFAULT_BIKE_LANE_WIDTH_M = 1.55
DEFAULT_PROTECTED_LANE_WIDTH_M = 1.85
DEFAULT_PAVED_PATH_WIDTH_M = 2.20
DEFAULT_SIDEPATH_WIDTH_M = 0.85
DEFAULT_SOFT_TRAIL_WIDTH_M = 1.00
DEFAULT_CONNECTOR_WIDTH_M = 1.80
DEFAULT_CROSSWALK_WIDTH_M = 2.50
DEFAULT_BIKE_CROSSWALK_WIDTH_M = 1.60

_WIDTH_VALUE_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(m|meter|meters|metre|metres|ft|feet|foot|'|in|inch|inches|\")?\s*$",
    re.IGNORECASE,
)

DEFAULT_TIER_MIN_ZOOM: dict[int, int] = {
    1: 8,
    2: 10,
    3: 12,
    4: 13,
    5: 15,
}

# Lower number = higher prominence on map display
FACILITY_PROMINENCE_RANK: dict[tuple[str, str], int] = {
    ("featured", ""): 0,
    ("protected", ""): 1,
    ("paths", "paved"): 2,
    ("lanes", ""): 3,
    ("paths", "sidepath"): 4,
    ("paths", "soft"): 5,
    ("designated", ""): 6,
    ("connectors", "crosswalk"): 7,
    ("connectors", ""): 7,
}

# Clear agency authority hierarchy: featured/official > local city > county > DRCOG > COTREX
AGENCY_AUTHORITY_RANK: dict[str, int] = {
    "official_loop": 0,
    "boulder": 10,
    "broomfield": 10,
    "louisville": 10,
    "lafayette": 10,
    "superior": 10,
    "erie": 10,
    "westminster": 10,
    "arvada": 10,
    "lakewood": 10,
    "denver": 10,
    "englewood": 10,
    "sheridan": 10,
    "littleton": 10,
    "greenwood_village": 10,
    "centennial": 10,
    "ssprd": 10,
    "aurora": 10,
    "thornton": 10,
    "northglenn": 10,
    "commerce_city": 10,
    "brighton": 10,
    "longmont": 10,
    "lyons": 10,
    "berthoud": 10,
    "loveland": 10,
    "boulder_county": 20,
    "jeffco": 20,
    "adams_county": 20,
    "arapahoe_county": 20,
    "douglas_county": 20,
    "larimer_county": 20,
    "weld_county": 20,
    "drcog": 30,
    "cotrex": 40,
}

JUNK_LABEL_EXACT: frozenset[str] = frozenset({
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
})

_JUNK_LABEL_RE = re.compile(
    r"(^\s*[\d_\-#./]+\s*$"
    r"|\ufffd"
    r"|\?\?+"
    r"|^\s*(not\s+applicable|n/?a|null|none|unnamed\b|do\s+not\s+add)\b"
    r"|[<>{}\[\]|\\])",
    re.IGNORECASE,
)

_GENERIC_LABELS: frozenset[str] = frozenset({
    "multi-use path",
    "soft surface trail",
    "bike park path",
    "on-street bike lane",
    "protected bike lane",
    "separated bike lane",
    "contra flow bike lane",
    "designated bike route",
    "bikeable shoulder",
    "sidepath",
    "sidewalk",
    "detached sidewalk",
    "trail",
    "path",
    "park trail",
    "trail access spur",
    "trail crosswalk",
    "pedestrian path",
    "crosswalk",
})

_ACRONYMS: dict[str, str] = {
    "us": "US",
    "sh": "SH",
    "co": "CO",
    "lobo": "LoBo",
    "nw": "NW",
    "ne": "NE",
    "sw": "SW",
    "se": "SE",
}

_LABEL_ABBREVS: dict[str, str] = {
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

_LABEL_GENERIC_CORE: frozenset[str] = frozenset({
    "trail", "trails", "path", "paths", "bikeway", "bike", "greenway",
    "multi", "use", "regional", "network", "link", "links", "loop",
    "road", "avenue", "parkway", "street", "boulevard", "drive", "lane",
    "north", "south", "east", "west", "n", "s", "e", "w", "the",
    "access", "connector", "connection", "spur", "park", "open", "space",
    "farm", "shore", "tributary", "canyon", "county", "city", "side", "main",
})

_LABEL_TRAIL_HINT_RE = re.compile(
    r"\b(trail|trails|path|paths|bikeway|greenway|way|loop|walk|corridor)\b",
    re.IGNORECASE,
)


def scale_x(lat: float) -> float:
    return 111320.0 * math.cos(math.radians(lat))


def point_distance_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    sx = scale_x(0.5 * (lat1 + lat2))
    return math.hypot((lon2 - lon1) * sx, (lat2 - lat1) * 110540.0)


def polyline_length_m(coords: list) -> float:
    total = 0.0
    for a, b in zip(coords, coords[1:]):
        total += point_distance_m(float(a[0]), float(a[1]), float(b[0]), float(b[1]))
    return total


def polyline_cumulative_lengths(coords: list) -> list[float]:
    cum = [0.0]
    acc = 0.0
    for a, b in zip(coords, coords[1:]):
        acc += point_distance_m(float(a[0]), float(a[1]), float(b[0]), float(b[1]))
        cum.append(acc)
    return cum


def point_to_segment_m(
    lon: float,
    lat: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> tuple[float, float, float, float]:
    """Return (dist_m, t_clamped, closest_lon, closest_lat)."""
    sx = scale_x(lat)
    ax, ay = (x1 - lon) * sx, (y1 - lat) * 110540.0
    bx, by = (x2 - lon) * sx, (y2 - lat) * 110540.0
    vx, vy = bx - ax, by - ay
    seg_len2 = vx * vx + vy * vy
    if seg_len2 <= 1e-12:
        return math.hypot(ax, ay), 0.0, x1, y1
    t = -(ax * vx + ay * vy) / seg_len2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    cx = ax + t * vx
    cy = ay + t * vy
    return math.hypot(cx, cy), t, x1 + t * (x2 - x1), y1 + t * (y2 - y1)


def project_point_onto_polyline(
    coords: list,
    cum_lens: list[float],
    lon: float,
    lat: float,
) -> tuple[float, float, float, float]:
    """Project (lon, lat) onto polyline -> (dist_m, s_along_m, closest_lon, closest_lat)."""
    best_d = float("inf")
    best_s = 0.0
    best_lon = float(coords[0][0])
    best_lat = float(coords[0][1])
    for i in range(len(coords) - 1):
        x1, y1 = float(coords[i][0]), float(coords[i][1])
        x2, y2 = float(coords[i + 1][0]), float(coords[i + 1][1])
        d, t, clon, clat = point_to_segment_m(lon, lat, x1, y1, x2, y2)
        if d < best_d:
            best_d = d
            seg_len = cum_lens[i + 1] - cum_lens[i]
            best_s = cum_lens[i] + t * seg_len
            best_lon = clon
            best_lat = clat
    return best_d, best_s, best_lon, best_lat


def slice_polyline_by_distance(
    coords: list,
    cum_lens: list[float],
    s0: float,
    s1: float,
) -> list[list[float]]:
    """Extract exact sub-polyline between arc-lengths [s0, s1] along `coords`."""
    total = cum_lens[-1]
    if total <= 1e-6 or len(coords) < 2:
        return []
    a = max(0.0, min(total, float(s0)))
    b = max(0.0, min(total, float(s1)))
    if b - a <= 1e-3:
        return []
    if a <= 1e-3 and total - b <= 1e-3:
        return [[float(p[0]), float(p[1])] for p in coords]

    def _interp_at(dist: float) -> tuple[int, list[float]]:
        if dist <= 0.0:
            return 0, [float(coords[0][0]), float(coords[0][1])]
        if dist >= total:
            return len(coords) - 2, [float(coords[-1][0]), float(coords[-1][1])]
        lo, hi = 0, len(cum_lens) - 1
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if cum_lens[mid] <= dist:
                lo = mid
            else:
                hi = mid
        seg_len = cum_lens[lo + 1] - cum_lens[lo]
        t = (dist - cum_lens[lo]) / seg_len if seg_len > 1e-9 else 0.0
        t = max(0.0, min(1.0, t))
        lon = float(coords[lo][0]) + t * (float(coords[lo + 1][0]) - float(coords[lo][0]))
        lat = float(coords[lo][1]) + t * (float(coords[lo + 1][1]) - float(coords[lo][1]))
        return lo, [lon, lat]

    i0, pt0 = _interp_at(a)
    i1, pt1 = _interp_at(b)

    out: list[list[float]] = [pt0]
    for k in range(i0 + 1, i1 + 1):
        if a + 1e-4 < cum_lens[k] < b - 1e-4:
            p = [float(coords[k][0]), float(coords[k][1])]
            if abs(p[0] - out[-1][0]) > 1e-7 or abs(p[1] - out[-1][1]) > 1e-7:
                out.append(p)
    if abs(pt1[0] - out[-1][0]) > 1e-7 or abs(pt1[1] - out[-1][1]) > 1e-7:
        out.append(pt1)
    return out if len(out) >= 2 else []


def is_junk_label(text: object) -> bool:
    """Return True for placeholder, null, or junk GIS name/label strings."""
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return True
    if cleaned.lower() in JUNK_LABEL_EXACT:
        return True
    if _JUNK_LABEL_RE.search(cleaned):
        return True
    return False


def format_bike_route_label(raw_name: object) -> str:
    """Return a clean title-cased label for map display, or '' for generic/junk strings."""
    text = " ".join(str(raw_name or "").strip().split())
    if is_junk_label(text):
        return ""
    low = text.lower()
    if low in _GENERIC_LABELS:
        return ""
    if any(low.endswith(s) for s in (" multi-use path", " soft surface trail", " bike lane")) and any(
        low.startswith(p)
        for p in (
            "broomfield ", "boulder ", "lafayette ", "louisville ",
            "westminster ", "arvada ", "superior ", "erie ", "jeffco ",
        )
    ):
        return ""
    if text == text.upper():
        words = []
        for tok in text.split(" "):
            tlow = tok.lower()
            if tlow in _ACRONYMS:
                words.append(_ACRONYMS[tlow])
            elif "-" in tok:
                words.append("-".join(_ACRONYMS.get(p.lower(), p.capitalize()) for p in tok.split("-")))
            else:
                words.append(tok.capitalize())
        return " ".join(words)
    return text


def _label_clean_tokens(text: str) -> list[str]:
    norm = re.sub(r"['’]s\b|['’]", "", str(text or "").lower())
    norm = re.sub(r"longmont[\s-]+to[\s-]+boulder", "lobo", norm)
    norm = re.sub(r"[^a-z0-9\s]", " ", norm)
    out: list[str] = []
    for tok in norm.split():
        expanded = _LABEL_ABBREVS.get(tok, tok)
        out.extend(expanded.split())
    return out


def _label_acronym(text: str) -> str:
    toks = [
        t for t in _label_clean_tokens(text)
        if t not in {"the", "of", "and", "multi", "use", "path", "trail"}
    ]
    return "".join(t[0] for t in toks if t)


def merge_bike_route_labels(primary_label: object, secondary_label: object, max_len: int = 48) -> str:
    """Combine primary & secondary trail labels matching app._merge_bike_route_labels semantics."""
    p = format_bike_route_label(primary_label)
    s = format_bike_route_label(secondary_label)
    if not p:
        return s
    if not s:
        return p
    if not _LABEL_TRAIL_HINT_RE.search(s):
        return p
    if re.search(r"\b(os|open space|park)\s+path\b", s, re.IGNORECASE):
        return p

    ct1 = [t for t in _label_clean_tokens(p) if t not in _LABEL_GENERIC_CORE]
    ct2 = [t for t in _label_clean_tokens(s) if t not in _LABEL_GENERIC_CORE]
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
    if j1 == _label_acronym(s) or j2 == _label_acronym(p):
        return p

    combined = f"{p} / {s}"
    if len(combined) > max_len:
        return p
    return combined


def facility_prominence_rank(props: dict) -> int:
    cat = str(props.get("route_category") or "")
    sub = str(props.get("path_subtype") or "")
    return FACILITY_PROMINENCE_RANK.get((cat, sub), FACILITY_PROMINENCE_RANK.get((cat, ""), 6))


def agency_authority_rank(props: dict) -> int:
    sr = str(props.get("source_region") or props.get("SOURCE_REGION") or "").strip().lower()
    if sr in AGENCY_AUTHORITY_RANK:
        return AGENCY_AUTHORITY_RANK[sr]
    return 35


def feature_authority_key(props: dict) -> tuple:
    """Lower tuple = higher precedence when merging overlapping agency GIS features.

    Precedence: official loop > featured route > facility class (protected > paths/lanes >
    designated > connectors) > agency authority (local city > county > DRCOG > COTREX) >
    path subtype prominence (paved > sidepath > soft) > bike_tier > has_label.
    """
    feat_slug = str(props.get("featured_route") or "").strip()
    cat = str(props.get("route_category") or "")
    is_official_loop = 0 if (cat == "featured" or str(props.get("source_region") or "").lower() == "official_loop") else 1
    is_featured = 0 if feat_slug else 1
    # Coarse facility class keeps on-street hierarchy & protected > lanes > designated intact
    # while letting local city/county authority win over coarser DRCOG/COTREX on path_subtype!
    coarse_cat_rank = {
        "featured": 0,
        "protected": 1,
        "paths": 2,
        "lanes": 3,
        "designated": 4,
        "connectors": 5,
    }.get(cat, 4)
    agency_rank = agency_authority_rank(props)
    fac_rank = facility_prominence_rank(props)
    try:
        tier = int(props.get("bike_tier") or 4)
    except (TypeError, ValueError):
        tier = 4
    has_label = 0 if str(props.get("label_name") or "").strip() else 1
    return (is_official_loop, is_featured, coarse_cat_rank, agency_rank, fac_rank, tier, has_label)


def copy_feature(feat: dict) -> dict:
    """Fast deep copy of a GeoJSON Feature dict without mutating the original."""
    geom = feat.get("geometry")
    geom_copy = None
    if isinstance(geom, dict):
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if gtype == "LineString" and isinstance(coords, list):
            geom_copy = {
                "type": "LineString",
                "coordinates": [[float(v) for v in p] for p in coords],
            }
        elif gtype == "MultiLineString" and isinstance(coords, list):
            geom_copy = {
                "type": "MultiLineString",
                "coordinates": [[[float(v) for v in p] for p in line] for line in coords],
            }
        elif isinstance(coords, list):
            geom_copy = {"type": gtype, "coordinates": list(coords)}
        else:
            geom_copy = dict(geom)

    raw_props = feat.get("properties") or {}
    props_copy = {
        k: (copy.deepcopy(v) if isinstance(v, (dict, list)) else v)
        for k, v in raw_props.items()
    }
    out: dict = {
        "type": feat.get("type", "Feature"),
        "properties": props_copy,
        "geometry": geom_copy,
    }
    if "tippecanoe" in feat and isinstance(feat["tippecanoe"], dict):
        out["tippecanoe"] = copy.deepcopy(feat["tippecanoe"])
    if "id" in feat:
        out["id"] = feat["id"]
    return out


def copy_geojson(geojson: dict) -> dict:
    """Fast clean copy of a GeoJSON FeatureCollection dict."""
    out = {
        "type": geojson.get("type", "FeatureCollection"),
        "features": [copy_feature(f) for f in (geojson.get("features") or ())],
    }
    if isinstance(geojson.get("metadata"), dict):
        out["metadata"] = copy.deepcopy(geojson["metadata"])
    return out


def canonical_line_key(coords: list) -> tuple[tuple[float, float], ...]:
    """Order-invariant canonical coordinate key (6-decimal rounding) for exact duplicate checks."""
    fwd = tuple((round(float(p[0]), 6), round(float(p[1]), 6)) for p in coords)
    rev = fwd[::-1]
    return fwd if fwd <= rev else rev


def parse_osm_width_m(raw_value) -> float | None:
    """Parse an OSM or GIS width string/number (m, ft, in) into meters, or None if invalid."""
    if raw_value is None or isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
        return val if val > 0.0 else None
    text = str(raw_value).strip()
    if not text:
        return None
    # Handle semicolon-delimited multi-values by taking the first parseable entry
    if ";" in text:
        text = text.split(";", 1)[0].strip()
    m = _WIDTH_VALUE_RE.match(text)
    if not m:
        return None
    num = float(m.group(1))
    if num <= 0.0:
        return None
    unit = (m.group(2) or "m").lower()
    if unit in ("ft", "feet", "foot", "'"):
        return num * 0.3048
    if unit in ("in", "inch", "inches", '"'):
        return num * 0.0254
    return num


def resolve_bike_route_width_m(props: dict, *, osm_width_m: float | None = None) -> float:
    """Return a physically realistic ground width in meters for any bike_routes feature.

    Precedence:
      1. Explicit positive ``props["width_m"]`` (e.g., aerial-measured override)
      2. Positive GIS ``props["width_ft"]`` converted to meters
      3. Matched OSM ``width`` / ``cycleway*:width`` in meters
      4. MUTCD/NACTO default for the facility category/subtype

    Values are clamped to realistic per-facility physical bounds so anomalous GIS/OSM tags
    (such as full roadway width tagged on a bike lane) never distort map rendering.
    """
    cat = str(props.get("route_category") or "").strip().lower()
    onroad_sub = str(props.get("onroad_subtype") or "").strip().lower()
    path_sub = str(props.get("path_subtype") or "").strip().lower()

    if cat == "protected" or onroad_sub == "protected":
        default_m, lo_m, hi_m = DEFAULT_PROTECTED_LANE_WIDTH_M, 1.20, 3.20
    elif cat == "lanes" or onroad_sub == "lane":
        default_m, lo_m, hi_m = DEFAULT_BIKE_LANE_WIDTH_M, 1.00, 2.60
    elif cat == "paths" and path_sub == "soft":
        if str(props.get("featured_route") or "").strip():
            default_m, lo_m, hi_m = 2.60, 2.00, 4.00
        else:
            default_m, lo_m, hi_m = DEFAULT_SOFT_TRAIL_WIDTH_M, 0.75, 1.40
    elif cat == "paths" and path_sub == "sidepath":
        if str(props.get("featured_route") or "").strip():
            default_m, lo_m, hi_m = DEFAULT_PAVED_PATH_WIDTH_M, 1.60, 4.00
        else:
            default_m, lo_m, hi_m = DEFAULT_SIDEPATH_WIDTH_M, 0.65, 1.00
    elif cat == "paths":
        default_m, lo_m, hi_m = DEFAULT_PAVED_PATH_WIDTH_M, 1.60, 4.00
    elif cat == "connectors":
        default_m, lo_m, hi_m = DEFAULT_CONNECTOR_WIDTH_M, 1.20, 3.50
    elif cat == "featured":
        default_m, lo_m, hi_m = DEFAULT_PAVED_PATH_WIDTH_M, 1.80, 4.00
    else:
        default_m, lo_m, hi_m = DEFAULT_BIKE_LANE_WIDTH_M, 1.00, 3.00

    candidate: float | None = None
    try:
        wm = float(props.get("width_m") or 0.0)
        if wm > 0.0:
            candidate = wm
    except (TypeError, ValueError):
        pass

    if candidate is None:
        try:
            wft = float(props.get("width_ft") or 0.0)
            if wft > 0.0:
                candidate = wft * 0.3048
        except (TypeError, ValueError):
            pass

    if candidate is None and osm_width_m is not None and osm_width_m > 0.0:
        candidate = float(osm_width_m)

    if candidate is None:
        return round(default_m, 2)
    return round(max(lo_m, min(hi_m, candidate)), 2)
