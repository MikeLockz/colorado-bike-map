"""Shared golden corridor route definitions, assertions, and map-compression helpers.

Single source of truth used by both:
- `GET/POST /api/golden-routes` (live hosted `/golden-routes.html` visual review page)
- `tools/test_corridor_routes.py` (CI and local corridor regression suite)
"""

INFRA_COLORS = {
    "separated_path": "#00e676",
    "residential": "#81c784",
    "sharrow_minor": "#ffb300",
    "sidewalk": "#00e5ff",
    "busy_with_lane": "#ff5722",
    "busy_with_sharrow": "#ff1744",
    "busy_undesignated": "#9c27b0",
    "sidewalk_forced": "#e91e63",
    "crossing_safe": "#00bfa5",
    "crossing_unsafe": "#ff9100",
}

OFFICIAL_LAYER_COLORS = {
    "featured": "#22d3ee",
    "loop": "#f59e0b",
    "paths": "#2dd4bf",
    "protected": "#818cf8",
    "lanes": "#38bdf8",
    "sidepath": "#7fa9a0",
    "soft": "#e2b07e",
    "sharrow": "#a78bfa",
    "designated": "#c084fc",
    "connectors": "#94a3b8",
    "other": "#94a3b8",
}

OFFICIAL_LAYER_COLORS_DAYLIGHT = {
    "featured": "#0369a1",
    "loop": "#d97706",
    "paths": "#0d9488",
    "protected": "#4f46e5",
    "lanes": "#0284c7",
    "sidepath": "#58938a",
    "soft": "#b45309",
    "sharrow": "#8b5cf6",
    "designated": "#7c3aed",
    "connectors": "#475569",
    "other": "#475569",
}

GOLDEN_LAYER_INSPECTIONS = [
    {
        "id": "lowell_sheridan_pkwy",
        "name": "Lowell Blvd & Sheridan Pkwy — Official Bike Routes Layer",
        "group": "broomfield",
        "center": [39.97833, -105.03452],
        "zoom": 17,
        "bbox": [39.9758, -105.0363, 39.9801, -105.0327],  # [south, west, north, east]
        "min_paths_polylines": 9,
        "max_paths_polylines": 18,
        "min_sidepath_polylines": 3,
        "min_soft_polylines": 2,
        "min_connector_polylines": 1,
        "min_lanes_polylines": 2,
        "max_lanes_polylines": 5,
        "require_featured_routes": ["broomfield_trail"],
        # Seam-overlap deduplication clips redundant DRCOG vertices overlapping Broomfield's
        # higher-authority sidepaths while preserving all 69 Anthem Hilltop switchback vertices.
        "min_total_vertices": 175,
        "description": (
            "Verifies road-centerline bike lanes on Sheridan Pkwy & Lowell Blvd, Broomfield Trail "
            "sidepaths, preserved Anthem Hilltop switchback curve, Siena soft-surface trails, and "
            "z16+ crosswalk connectors."
        ),
    },
    {
        "id": "broomfield_lake_link_trails",
        "name": "Broomfield — Lake Link Trail, Southeast Loop & Big Dry Creek",
        "group": "broomfield",
        "render_source": "pmtiles",
        "center": [39.9365, -105.0550],
        "zoom": 13,
        "bbox": [39.9150, -105.0950, 39.9580, -105.0150],
        "min_paths_polylines": 50,
        "require_featured_routes": ["lake_link", "se_community_loop", "big_dry_creek", "broomfield_trail"],
        "description": (
            "Renders live bike-routes.pmtiles vector tiles to verify distinct color-coded highlighting "
            "and labels for Lake Link Trail, Southeast Community Loop, Broomfield Trail, and Big Dry Creek Trail."
        ),
    },
    {
        "id": "boulder_official_loops",
        "name": "Boulder — B-180 & B-360 Official Loops + Boulder Creek Path",
        "group": "boulder",
        "render_source": "pmtiles",
        "center": [40.0220, -105.2550],
        "zoom": 13,
        "bbox": [39.9900, -105.2950, 40.0520, -105.2100],
        "min_paths_polylines": 50,
        "require_featured_routes": ["b180", "b360", "boulder_creek"],
        "description": (
            "Renders live bike-routes.pmtiles vector tiles to verify official Boulder B-180 & B-360 "
            "loop overlays alongside Boulder Creek Path and Boulder's centerline bike lanes."
        ),
    },
    {
        "id": "broomfield_community_ditch_labels",
        "name": "Broomfield — Unified Basemap & Dual-Name Trail Labels (Snowy Owl Dr & Aspen St)",
        "group": "broomfield",
        "render_source": "pmtiles",
        "center": [39.94045, -105.06275],
        "zoom": 16.3,
        "bbox": [39.9384, -105.0644, 39.9428, -105.0612],
        "min_paths_polylines": 3,
        "require_featured_routes": ["broomfield_trail"],
        "compare_variants": [
            {
                "id": "legacy_before",
                "label": "Previous Style (Before)",
                "badge": "BEFORE",
                "summary": "Old neon-cyan bold bike labels vs dim uppercase basemap roads and duplicate COMMUNITY DITCH TRAIL.",
            },
            {
                "id": "baseline",
                "label": "Live Style (Unified Bold — Active)",
                "badge": "LIVE",
                "summary": "Canonical style: unified Title Case basemap & bike typography with 1.9px halo, subtle bold signature trails, and merged dual names.",
            },
        ],
        "description": (
            "Side-by-side live PMTiles comparison at Snowy Owl Dr & Aspen St comparing merged dual trail "
            "names (Broomfield Trail / Community Ditch Trail) and unified basemap/bike label typography."
        ),
    },
    {
        "id": "broomfield_centerline_road_labels",
        "name": "Broomfield — W 136th Ave & Aspen St (Unified Labels Over Bike-Lane Centerlines)",
        "group": "broomfield",
        "render_source": "pmtiles",
        "center": [39.94326, -105.06255],
        "zoom": 16.2,
        "bbox": [39.9415, -105.0650, 39.9450, -105.0600],
        "min_paths_polylines": 4,
        "require_featured_routes": ["broomfield_trail"],
        "compare_variants": [
            {
                "id": "legacy_before",
                "label": "Previous Style (Before)",
                "badge": "BEFORE",
                "summary": "Old dim uppercase WEST 136TH AVENUE disappears into the blue bike-lane centerline.",
            },
            {
                "id": "baseline",
                "label": "Live Style (Unified Bold — Active)",
                "badge": "LIVE",
                "summary": "Canonical style: crisp Title Case road & trail labels with 1.9px knockout halo cut cleanly across bike-lane centerlines.",
            },
        ],
        "description": (
            "Side-by-side live PMTiles comparison at W 136th Ave & Aspen St verifying unified road and "
            "bike-route label contrast directly over bike-lane centerlines."
        ),
    },
]

GOLDEN_ROUTE_SCENARIOS = [
    {
        "name": "Sheridan Blvd Underpass (Highland Park <-> Country Vista)",
        "start": (39.9219, -105.0598),
        "end": (39.9218, -105.0468),
        "max_miles": 2.5,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 75.0,
        "forbid_street_substr": ["Sheridan Boulevard", "Sheridan Blvd"],
    },
    {
        "name": "120th Ave Crossing Avoidance (Broomfield Commons <-> 120th South)",
        "start": (39.9270, -105.0800),
        "end": (39.9085, -105.0725),
        "max_miles": 3.5,
        "max_busy_road_m": 250.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 65.0,
    },
    {
        "name": "Midway Blvd Corridor (Community Park <-> Broomfield Commons)",
        "start": (39.9188, -105.0865),
        "end": (39.9275, -105.0600),
        "max_miles": 3.5,
        "max_busy_road_m": 200.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 70.0,
    },
    {
        "name": "US-287 East-West Crossing (Broomfield West <-> East)",
        "start": (39.9360, -105.1050),
        "end": (39.9360, -105.0780),
        "max_miles": 3.5,
        "max_busy_road_m": 250.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 65.0,
    },
    {
        "name": "US-36 Bikeway (Boulder Table Mesa -> Broomfield Commons)",
        "start": (40.0085, -105.2435),
        "end": (39.9270, -105.0800),
        "waypoints": [
            {"lat": 39.963, "lon": -105.166, "name": "", "kind": "via"},
            {"lat": 39.946, "lon": -105.125, "name": "", "kind": "via"},
        ],
        "min_miles": 10.0,
        "max_miles": 18.0,
        "max_busy_road_m": 500.0,
        "max_unsafe_crossings": 0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "Boulder -> Louisville -> Lafayette (Seam & Coal Creek Corridor)",
        "start": (39.9985, -105.2470),
        "end": (39.9945, -105.0895),
        "waypoints": [
            {"lat": 39.9745, "lon": -105.1675, "name": "", "kind": "via"},
            {"lat": 39.9780, "lon": -105.1325, "name": "", "kind": "via"},
        ],
        "min_miles": 8.0,
        "max_miles": 16.0,
        "max_busy_road_m": 600.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 70.0,
    },
    {
        "name": "Lafayette -> Old Town Erie (North Corridor Expansion)",
        "start": (39.9945, -105.0895),
        "end": (40.0503, -105.0500),
        "min_miles": 4.0,
        "max_miles": 9.5,
        "max_busy_road_m": 500.0,
        # Coal Creek Trail in Erie includes a few unmarked tertiary/collector trail crossings
        # that are intentionally preserved as crossing_unsafe instead of masked as separated_path.
        "max_unsafe_crossings": 4,
        "min_quiet_pct": 65.0,
    },
    {
        "name": "Broomfield -> Westminster / Standley Lake (South Corridor Expansion)",
        "start": (39.9145, -105.0870),
        "end": (39.8650, -105.0850),
        "min_miles": 3.0,
        "max_miles": 8.5,
        "max_busy_road_m": 600.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 60.0,
    },
    {
        "name": "Highway 7 / CO-7 Crossing (Lafayette -> Erie Commons)",
        "start": (40.0055, -105.0850),
        "end": (40.0365, -105.0525),
        "min_miles": 3.0,
        "max_miles": 8.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 80.0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "Dillon Rd Crossing (Louisville Coal Creek -> Rock Creek Farm)",
        "start": (39.9690, -105.1250),
        "end": (39.9506, -105.0935),
        "min_miles": 2.0,
        "max_miles": 7.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 80.0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "McCaslin Blvd Crossing (Superior Rock Creek West -> East)",
        "start": (39.9460, -105.1740),
        "end": (39.9460, -105.1540),
        "max_miles": 3.5,
        "max_busy_road_m": 100.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "forbid_street_substr": ["McCaslin Boulevard", "McCaslin Blvd"],
    },
    {
        "name": "South Boulder Rd Corridor (Table Mesa -> Old Town Louisville)",
        "start": (39.9850, -105.2350),
        "end": (39.9780, -105.1325),
        "min_miles": 5.0,
        "max_miles": 9.5,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_sep_pct": 65.0,
    },
    {
        "name": "Big Dry Creek Trail (Westminster -> Broomfield Big Dry Creek)",
        "start": (39.8880, -105.0720),
        "end": (39.9272, -105.0099),
        "min_miles": 4.0,
        "max_miles": 8.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_sep_pct": 75.0,
    },
    {
        "name": "Broomfield West of Sheridan -> Broadlands East Park (North Sheridan Street Crossing)",
        "start": (39.9315, -105.0615),
        "end": (39.954637, -105.025471),
        "max_miles": 4.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_lat": 39.9295,
        "require_initial_north": True,
        "require_sheridan_crossing_north_of": 39.9350,
    },
    {
        "name": "Broomfield West of Sheridan -> Broadlands East Park (Trail-Preferring Weights)",
        "start": (39.9315, -105.0615),
        "end": (39.954637, -105.025471),
        "weights": {"separated_path": 0.1, "offstreet_multiuse": 0.3},
        "max_miles": 4.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
        "min_lat": 39.9295,
        "require_initial_north": True,
        "require_sheridan_crossing_north_of": 39.9350,
    },
    {
        "name": "Boulder Broadway Safe Crossing Detour (North Boulder / Cedar Ave)",
        "start": (40.028446, -105.281088),
        "end": (40.0280, -105.2831),
        "max_miles": 1.0,
        "max_busy_road_m": 100.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 75.0,
    },
    {
        "name": "Boulder Iris Ave Safe Crossing (Hermosa Dr -> 22nd St Path)",
        "start": (40.0360, -105.2682),
        "end": (40.0370, -105.2680),
        "max_miles": 0.8,
        "max_busy_road_m": 100.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 80.0,
    },
    {
        "name": "Boulder North Boulder -> Iris Ave (Low-Stress & Offstreet)",
        "start": (40.028446, -105.281088),
        "end": (40.038662, -105.263852),
        "min_miles": 1.0,
        "max_miles": 3.0,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
    },
    {
        "name": "Boulder B-180 Loop (Valmont Bike Park, ~12 mi)",
        "start": (40.030, -105.234),
        "end": (40.030, -105.234),
        "waypoints": [
            {"lat": 40.040, "lon": -105.265, "name": "", "kind": "via"},
            {"lat": 40.015, "lon": -105.292, "name": "", "kind": "via"},
            {"lat": 39.998, "lon": -105.263, "name": "", "kind": "via"},
        ],
        "min_miles": 10.0,
        "max_miles": 16.0,
        "max_busy_road_m": 300.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
    },
    {
        "name": "Boulder B-360 Loop (Valmont Bike Park, ~24 mi)",
        "start": (40.030, -105.234),
        "end": (40.030, -105.234),
        "waypoints": [
            {"lat": 40.060, "lon": -105.275, "name": "", "kind": "via"},
            {"lat": 39.998, "lon": -105.283, "name": "", "kind": "via"},
            {"lat": 39.970, "lon": -105.245, "name": "", "kind": "via"},
            # East Boulder / Valmont & 61st built bikeway corridor (replaces an earlier
            # Andrus Rd coordinate that previously routed over unbuilt highway=proposed way 1040917312).
            {"lat": 40.029, "lon": -105.213, "name": "", "kind": "via"},
        ],
        "min_miles": 20.0,
        "max_miles": 30.0,
        "max_busy_road_m": 1200.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
    },
    {
        "name": "Boulder North Boulder -> Chautauqua Park (Cedar Ave & 13th St)",
        "start": (40.0280, -105.280296),
        "end": (39.99875, -105.2798),
        "min_miles": 1.8,
        "max_miles": 3.5,
        "max_busy_road_m": 150.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 85.0,
    },
    {
        "name": "Boulder Creek Path Flat Corridor (Broadway -> 55th St)",
        "start": (40.0149, -105.2795),
        "end": (40.0170, -105.2350),
        "min_miles": 2.2,
        "max_miles": 4.0,
        "max_busy_road_m": 100.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 90.0,
        "max_ascent_meters": 35.0,
    },
    {
        "name": "Boulder Table Mesa -> NCAR Climb (Elevation Profile Check)",
        "start": (39.9850, -105.2490),
        "end": (39.9781, -105.2747),
        "min_miles": 2.0,
        "max_miles": 4.5,
        "max_busy_road_m": 400.0,
        "max_unsafe_crossings": 0,
        "min_quiet_pct": 50.0,
        "min_ascent_meters": 150.0,
    },
]


def scenario_group(name):
    lower = str(name or "").lower()
    if any(tok in lower for tok in ("sheridan", "120th", "midway", "287", "broadlands", "big dry", "westminster")):
        return "broomfield"
    return "boulder"


def summarize_route(data):
    segments = data.get("segments", [])
    total_m = float(data.get("total_length_meters") or 0.0)
    by_type = {}
    high_stress_m = 0.0
    unsafe_crossings = 0
    street_names = set()
    for seg in segments:
        seg_type = seg.get("type", "unknown")
        length = float(seg.get("length") or 0.0)
        by_type[seg_type] = by_type.get(seg_type, 0.0) + length
        if seg.get("bikestress") == "High" and seg_type not in {"separated_path", "crossing_safe"}:
            high_stress_m += length
        if seg_type == "crossing_unsafe":
            unsafe_crossings += 1
        name = (seg.get("name") or "").strip()
        if name:
            street_names.add(name)
    sep_m = by_type.get("separated_path", 0.0)
    quiet_m = (
        sep_m
        + by_type.get("residential", 0.0)
        + by_type.get("sharrow_minor", 0.0)
        + by_type.get("crossing_safe", 0.0)
    )
    busy_road_m = (
        by_type.get("busy_undesignated", 0.0)
        + by_type.get("busy_with_sharrow", 0.0)
        + by_type.get("sidewalk_forced", 0.0)
    )
    coords = [pt for seg in segments for pt in (seg.get("coords") or [])]
    lats = [pt[0] for pt in coords]
    elev_summary = data.get("elevation_summary") if isinstance(data.get("elevation_summary"), dict) else None
    signed_m = sum(float(seg.get("length") or 0.0) for seg in segments if seg.get("bike_route_network"))
    return {
        "total_m": total_m,
        "miles": total_m / 1609.344,
        "sep_pct": (sep_m / total_m * 100.0) if total_m else 0.0,
        "quiet_pct": (quiet_m / total_m * 100.0) if total_m else 0.0,
        "signed_pct": (signed_m / total_m * 100.0) if total_m else 0.0,
        "busy_road_m": busy_road_m,
        "high_stress_m": high_stress_m,
        "unsafe_crossings": unsafe_crossings,
        "by_type": by_type,
        "names": street_names,
        "min_lat": min(lats) if lats else None,
        "max_lat": max(lats) if lats else None,
        "coords": coords,
        "elevation_summary": elev_summary,
    }


def evaluate_scenario(sc, data):
    """Evaluate golden-route assertions against a `/api/route`-shaped response dict."""
    s = summarize_route(data)
    errs = []
    if s["total_m"] <= 0:
        errs.append("empty route")
    if "min_miles" in sc and s["miles"] < sc["min_miles"]:
        errs.append(f"too short: {s['miles']:.2f} mi < {sc['min_miles']} mi")
    if "max_miles" in sc and s["miles"] > sc["max_miles"]:
        errs.append(f"too long: {s['miles']:.2f} mi > {sc['max_miles']} mi")
    if "max_busy_road_m" in sc and s["busy_road_m"] > sc["max_busy_road_m"]:
        errs.append(f"busy_road={s['busy_road_m']:.0f}m > {sc['max_busy_road_m']:.0f}m")
    if "max_unsafe_crossings" in sc and s["unsafe_crossings"] > sc["max_unsafe_crossings"]:
        errs.append(f"unsafe_crossings={s['unsafe_crossings']} > {sc['max_unsafe_crossings']}")
    if "min_sep_pct" in sc and s["sep_pct"] < sc["min_sep_pct"]:
        errs.append(f"sep_pct={s['sep_pct']:.1f}% < {sc['min_sep_pct']}%")
    if "min_quiet_pct" in sc and s["quiet_pct"] < sc["min_quiet_pct"]:
        errs.append(f"quiet_pct={s['quiet_pct']:.1f}% < {sc['min_quiet_pct']}%")
    elev_summary = s.get("elevation_summary")
    if elev_summary is not None:
        ascent_m = float(elev_summary.get("total_ascent_meters") or 0.0)
        if "max_ascent_meters" in sc and ascent_m > sc["max_ascent_meters"]:
            errs.append(f"ascent={ascent_m:.1f}m > {sc['max_ascent_meters']:.1f}m")
        if "min_ascent_meters" in sc and ascent_m < sc["min_ascent_meters"]:
            errs.append(f"ascent={ascent_m:.1f}m < {sc['min_ascent_meters']:.1f}m")
    if "min_active_corridor_pct" in sc and isinstance(data.get("corridor_coverage"), dict):
        atc_pct = float(data["corridor_coverage"].get("active_corridor_pct") or 0.0)
        if atc_pct < sc["min_active_corridor_pct"]:
            errs.append(f"atc_pct={atc_pct:.1f}% < {sc['min_active_corridor_pct']}%")
    if "min_lat" in sc and s["min_lat"] is not None and s["min_lat"] < sc["min_lat"]:
        errs.append(f"detoured south: min_lat={s['min_lat']:.5f} < {sc['min_lat']:.5f}")
    if sc.get("require_initial_north"):
        dist_so_far = 0.0
        probe_lat = None
        start_lat = s["coords"][0][0] if s["coords"] else sc["start"][0]
        for seg in data.get("segments", []):
            dist_so_far += float(seg.get("length") or 0.0)
            seg_coords = seg.get("coords") or []
            if seg_coords and dist_so_far >= 350.0:
                probe_lat = seg_coords[-1][0]
                break
        if probe_lat is None or probe_lat <= start_lat:
            errs.append(f"did not head north initially: start_lat={start_lat:.5f}, probe_lat={probe_lat}")
    if "require_sheridan_crossing_north_of" in sc:
        min_cross_lat = sc["require_sheridan_crossing_north_of"]
        sheridan_lon = -105.0531
        sheridan_crossings = [
            seg for seg in data.get("segments", [])
            if (
                (
                    "sheridan" in (seg.get("name") or "").lower()
                    and seg.get("type") == "crossing_safe"
                    and (seg.get("coords") or [[0.0]])[0][0] >= min_cross_lat
                )
                or (
                    seg.get("type") == "separated_path"
                    and len(seg.get("coords") or []) >= 2
                    and min(seg["coords"][0][0], seg["coords"][-1][0]) >= min_cross_lat
                    and min(seg["coords"][0][1], seg["coords"][-1][1]) <= sheridan_lon <= max(seg["coords"][0][1], seg["coords"][-1][1])
                )
            )
        ]
        if not sheridan_crossings:
            errs.append(f"missing safe Sheridan crossing/underpass north of lat={min_cross_lat:.4f}")
    for forbidden in sc.get("forbid_street_substr", []):
        riding_forbidden = [
            seg for seg in data.get("segments", [])
            if forbidden.lower() in (seg.get("name") or "").lower()
            and seg.get("type") not in {"separated_path", "crossing_safe"}
        ]
        forbidden_m = sum(float(seg.get("length") or 0.0) for seg in riding_forbidden)
        if forbidden_m > 30.0:
            errs.append(f"rode {forbidden_m:.0f}m on forbidden arterial '{forbidden}'")
    return s, errs


def compress_segments_for_map(segments):
    """Merge consecutive segments with identical (type, name) and round coordinates to 5dp."""
    merged = []
    crossings = []
    for seg in segments or []:
        seg_type = seg.get("type", "unknown")
        name = (seg.get("name") or "Unnamed").strip()
        length = float(seg.get("length") or 0.0)
        raw_coords = seg.get("coords") or []
        pts = [[round(float(c[0]), 5), round(float(c[1]), 5)] for c in raw_coords if len(c) >= 2]
        if not pts:
            continue
        if seg_type in {"crossing_safe", "crossing_unsafe"}:
            mid = pts[len(pts) // 2]
            crossings.append({
                "lat": mid[0],
                "lon": mid[1],
                "type": seg_type,
                "name": name,
            })
        if (
            merged
            and merged[-1]["t"] == seg_type
            and merged[-1]["n"] == name
            and merged[-1]["c"][-1] == pts[0]
        ):
            merged[-1]["c"].extend(pts[1:])
            merged[-1]["l"] = round(merged[-1]["l"] + length, 1)
        else:
            merged.append({
                "t": seg_type,
                "n": name,
                "l": round(length, 1),
                "c": pts,
            })
    return merged, crossings


def _segment_intersects_bbox(a, b, south, west, north, east):
    """Return True if segment [a, b] (lon, lat) intersects the bounding box."""
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    if max(ax, bx) < west or min(ax, bx) > east or max(ay, by) < south or min(ay, by) > north:
        return False
    return True


def _extract_bbox_clipped_polylines(line, south, west, north, east, pad=0.0012):
    """Extract sub-polylines of `line` (lon, lat) near the inspection bbox as [lat, lon] lists."""
    s_pad, w_pad, n_pad, e_pad = south - pad, west - pad, north + pad, east + pad
    sub_lines = []
    cur = []
    for a, b in zip(line, line[1:]):
        if _segment_intersects_bbox(a, b, s_pad, w_pad, n_pad, e_pad):
            pa = [round(float(a[1]), 5), round(float(a[0]), 5)]
            pb = [round(float(b[1]), 5), round(float(b[0]), 5)]
            if not cur:
                cur = [pa, pb]
            else:
                if cur[-1] != pa:
                    sub_lines.append(cur)
                    cur = [pa, pb]
                else:
                    cur.append(pb)
        elif cur:
            sub_lines.append(cur)
            cur = []
    if cur:
        sub_lines.append(cur)
    return sub_lines


def evaluate_layer_inspection(spec, bike_routes_geojson):
    """Evaluate a golden official-bike-routes layer inspection viewport against `/api/bike-routes` GeoJSON."""
    import json

    if isinstance(bike_routes_geojson, str):
        try:
            bike_routes_geojson = json.loads(bike_routes_geojson)
        except Exception:
            bike_routes_geojson = None
    south, west, north, east = [float(v) for v in spec["bbox"]]
    counts = {
        "paths": 0,
        "protected": 0,
        "lanes": 0,
        "designated": 0,
        "connectors": 0,
        "featured": 0,
        "other": 0,
    }
    subtype_counts = {"paved": 0, "sidepath": 0, "soft": 0, "crosswalk": 0}
    featured_found = set()
    total_vertices_in_bbox = 0
    polylines_out = []
    errs = []

    features = (bike_routes_geojson or {}).get("features") if isinstance(bike_routes_geojson, dict) else None
    if not features:
        errs.append("official bike routes layer unavailable")
    else:
        for feat in features:
            props = feat.get("properties") or {}
            category = props.get("route_category") or "other"
            if category not in counts:
                category = "other"
            path_subtype = str(props.get("path_subtype") or "")
            featured_route = str(props.get("featured_route") or "")
            featured_tier = str(props.get("featured_tier") or "")
            featured_color = str(props.get("featured_color") or "")
            label_name = str(props.get("label_name") or "")
            facility_type = str(props.get("FACILITYTYPE") or "")
            geom = feat.get("geometry") or {}
            gtype = geom.get("type")
            coords = geom.get("coordinates") or []
            lines = [coords] if gtype == "LineString" else (coords if gtype == "MultiLineString" else [])
            for line in lines:
                if not isinstance(line, list) or len(line) < 2:
                    continue
                intersects = any(
                    _segment_intersects_bbox(a, b, south, west, north, east)
                    for a, b in zip(line, line[1:])
                )
                if not intersects:
                    continue
                counts[category] += 1
                if path_subtype in subtype_counts:
                    subtype_counts[path_subtype] += 1
                if featured_route:
                    featured_found.add(featured_route)
                verts_in = sum(
                    1
                    for pt in line
                    if len(pt) >= 2 and west <= float(pt[0]) <= east and south <= float(pt[1]) <= north
                )
                total_vertices_in_bbox += verts_in
                if spec.get("render_source") == "pmtiles":
                    continue
                for clipped in _extract_bbox_clipped_polylines(line, south, west, north, east):
                    if len(clipped) >= 2:
                        item = {
                            "cat": category,
                            "verts": verts_in,
                            "c": clipped,
                        }
                        if path_subtype:
                            item["sub"] = path_subtype
                        if featured_route:
                            item["feat"] = featured_route
                            item["ftier"] = featured_tier
                            item["fcol"] = featured_color
                        if label_name:
                            item["lbl"] = label_name
                        if facility_type:
                            item["fac"] = facility_type
                        polylines_out.append(item)

        if "min_paths_polylines" in spec and counts["paths"] < spec["min_paths_polylines"]:
            errs.append(f"paths={counts['paths']} < min {spec['min_paths_polylines']}")
        if "max_paths_polylines" in spec and counts["paths"] > spec["max_paths_polylines"]:
            errs.append(f"paths={counts['paths']} > max {spec['max_paths_polylines']} (duplicate trails/sidewalks)")
        if "min_sidepath_polylines" in spec and subtype_counts["sidepath"] < spec["min_sidepath_polylines"]:
            errs.append(f"sidepaths={subtype_counts['sidepath']} < min {spec['min_sidepath_polylines']}")
        if "min_soft_polylines" in spec and subtype_counts["soft"] < spec["min_soft_polylines"]:
            errs.append(f"soft_trails={subtype_counts['soft']} < min {spec['min_soft_polylines']}")
        if "min_connector_polylines" in spec and counts["connectors"] < spec["min_connector_polylines"]:
            errs.append(f"connectors={counts['connectors']} < min {spec['min_connector_polylines']}")
        if "min_lanes_polylines" in spec and counts["lanes"] < spec["min_lanes_polylines"]:
            errs.append(f"lanes={counts['lanes']} < min {spec['min_lanes_polylines']}")
        if "max_lanes_polylines" in spec and counts["lanes"] > spec["max_lanes_polylines"]:
            errs.append(f"lanes={counts['lanes']} > max {spec['max_lanes_polylines']} (duplicate bike lanes)")
        if "min_total_vertices" in spec and total_vertices_in_bbox < spec["min_total_vertices"]:
            errs.append(f"vertices={total_vertices_in_bbox} < min {spec['min_total_vertices']} (over-simplified)")
        for req_feat in spec.get("require_featured_routes", []):
            if req_feat not in featured_found:
                errs.append(f"missing featured route '{req_feat}'")

    raw_zoom = spec.get("zoom", 17)
    zoom_val = int(raw_zoom) if float(raw_zoom).is_integer() else float(raw_zoom)
    return {
        "id": spec["id"],
        "name": spec["name"],
        "group": spec.get("group", "broomfield"),
        "render_source": spec.get("render_source", "geojson"),
        "description": spec.get("description", ""),
        "center": list(spec["center"]),
        "zoom": zoom_val,
        "bbox": [south, west, north, east],
        "compare_variants": list(spec.get("compare_variants") or []),
        "status": "PASS" if not errs else "FAIL",
        "errors": errs,
        "counts": counts,
        "subtype_counts": subtype_counts,
        "featured_routes": sorted(featured_found),
        "total_polylines": sum(counts.values()),
        "vertices_in_bbox": total_vertices_in_bbox,
        "polylines": polylines_out,
    }
