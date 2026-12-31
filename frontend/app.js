// Colorado Bike Map
// Frontend logic using MapLibre GL JS + self-hosted PMTiles vector tiles

// Determine the API base URL dynamically based on dev vs prod environment
const API_BASE = (window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1")
    ? "http://localhost:3001"
    : "";

// Initial Map Settings
const BOULDER_CO = [40.015, -105.270];
const ZOOM_LEVEL = 13;

let map;
let activeRegionId = "boulder";
let regionsConfig = {};
let defaultRegionId = "boulder";
let unifiedRoutingEnabled = false;
let unifiedGraphId = "front_range";
let serviceBbox = [39.52, -105.30, 40.42, -104.70];
let unifiedResourcesLoaded = false;
let regionSwitchGeneration = 0;
const AUTO_REGION_OPTION_VALUE = "__auto__";
let regionSelectionMode = "auto"; // "auto" | "manual"
let autoRegionSource = "default"; // "route" | "location" | "map" | "default"
let lastKnownUserLocation = null; // { lat, lng }
let lastRouteRegionAnchor = "start"; // "start" | "end" | "waypoint"
let mapMoveRegionDebounceTimer = null;
let allPresets = [];
let startMarker = null;
let endMarker = null;
let routeSegments = [];
let activeRouteBoundsPoints = [];
const MAX_ROUTE_WAYPOINTS = 25;
let waypointMarkers = [];
let currentWaypoints = [];
let waypointIdSeq = 1;
let lastRouteLegs = [];
let routeDragHandleMarker = null;
let hoveredRouteDragContext = null;
let routeLineDragState = null;
let suppressNextMapClickUntil = 0;
let liveDragAbortController = null;
let liveDragThrottleTimer = null;
let lastLiveDragRequestAt = 0;
let mapContextMenuLatLng = null;
let plannerDragState = null;
let allCrossings = [];
let activeRouteCrossings = [];
let activeRouteCrossingSegments = null;
let activeCrossingMarkers = [];
let renderedCrossingClusterSignature = "";
let renderedCrossingQuantizedZoom = null;
let debugModeEnabled = false;
let inspectModeActive = false;
let inspectHighlightCoords = null;
let homeLocation = null;
let homeSelectionActive = false;
const HOME_PROXIMITY_METERS = 50;
let pendingHomeLatLng = null;
let pendingHomeMarker = null;
let homeRouteMarker = null;
let routeSelectionTarget = null;
let autocompleteTimers = {};
let autocompleteAbortControllers = {};
let activePlanMapSource = "planner";
let playgroundPlaces = [];
let playgroundPlacesRegion = null;
let playgroundLoadPromise = null;
let currentRouteTitle = "Custom Route";
const ANALYTICS_SESSION_KEY = "colorado_bike_map_analytics_session_id";
const GUEST_INSTALLATION_ID_KEY = "colorado_bike_map_guest_installation_id";
const GUEST_TOKEN_KEY = "colorado_bike_map_guest_token";
const OFFICIAL_ROUTES_LAYER_KEY = "show_official_bike_routes_layer";
const MAP_THEME_KEY = "colorado_bike_map_theme";
const VALID_MAP_THEMES = new Set(["dark", "daylight"]);
const OFFICIAL_BIKE_ROUTE_LAYER_IDS = [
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
    "bike-routes-labels"
];
let currentMapTheme = VALID_MAP_THEMES.has(localStorage.getItem(MAP_THEME_KEY))
    ? localStorage.getItem(MAP_THEME_KEY)
    : "dark";
let mapStyleOrigin = "";
let activeHoverPopup = null;
let activeInfoPopup = null;
let activeWaypointPopup = null;
let hoveredRouteFeatureId = null;
let activeAppSection = "plan";
let mapNonPlanMode = false;

const EMPTY_FEATURE_COLLECTION = { type: "FeatureCollection", features: [] };
const dynamicOverlayData = {
    routeCasing: EMPTY_FEATURE_COLLECTION,
    routeSegments: EMPTY_FEATURE_COLLECTION,
    routeCrossings: EMPTY_FEATURE_COLLECTION,
    routeHover: EMPTY_FEATURE_COLLECTION,
    routeDragPreview: EMPTY_FEATURE_COLLECTION,
    waypoints: EMPTY_FEATURE_COLLECTION,
    historyLine: EMPTY_FEATURE_COLLECTION,
    historyPoint: EMPTY_FEATURE_COLLECTION,
    inspectHighlight: EMPTY_FEATURE_COLLECTION
};
const PLAN_OVERLAY_LAYER_IDS = [
    "active-route-casing-layer",
    "active-route-segments-layer",
    "active-route-crossings-layer",
    "active-route-hover-layer",
    "route-drag-preview-layer",
    "waypoints-circle-layer",
    "history-route-line-layer",
    "history-route-point-layer",
    "inspect-highlight-layer"
];
let analyticsSessionId = localStorage.getItem(ANALYTICS_SESSION_KEY);
if (!analyticsSessionId) {
    analyticsSessionId = (window.crypto?.randomUUID && window.crypto.randomUUID()) || `web-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    localStorage.setItem(ANALYTICS_SESSION_KEY, analyticsSessionId);
}

function makeGuestToken() {
    if (window.crypto?.getRandomValues) {
        const bytes = new Uint8Array(32);
        window.crypto.getRandomValues(bytes);
        return btoa(String.fromCharCode(...bytes))
            .replace(/\+/g, "-")
            .replace(/\//g, "_")
            .replace(/=+$/g, "");
    }
    return `${Date.now()}-${Math.random()}-${Math.random()}`;
}

function getGuestHeaders() {
    let guestId = localStorage.getItem(GUEST_INSTALLATION_ID_KEY);
    let guestToken = localStorage.getItem(GUEST_TOKEN_KEY);
    if (!guestId) {
        guestId = (window.crypto?.randomUUID && window.crypto.randomUUID()) || `web-${Date.now()}-${Math.random().toString(36).slice(2)}`;
        localStorage.setItem(GUEST_INSTALLATION_ID_KEY, guestId);
    }
    if (!guestToken) {
        guestToken = makeGuestToken();
        localStorage.setItem(GUEST_TOKEN_KEY, guestToken);
    }
    return {
        "X-Guest-Id": guestId,
        "X-Guest-Token": guestToken
    };
}

function getNavigationHeaders(authData = null) {
    const headers = {
        "Content-Type": "application/json",
        ...getGuestHeaders()
    };
    const token = authData?.token || getAuthToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    return headers;
}

function getAnalyticsHeaders() {
    const headers = {
        "Content-Type": "application/json",
        ...getGuestHeaders(),
        "X-Client-Source": "web",
        "X-Client-Session-Id": analyticsSessionId,
        "X-Client-Event-Id": (window.crypto?.randomUUID && window.crypto.randomUUID()) || `evt-${Date.now()}-${Math.random().toString(36).slice(2)}`
    };
    const token = getAuthToken();
    if (token) {
        headers.Authorization = `Bearer ${token}`;
    }
    return headers;
}

function trackUmamiEvent(name, props = {}) {
    try {
        const umami = window.umami;
        if (!umami || typeof umami.track !== "function" || !name) return;
        const cleanProps = {};
        for (const [key, value] of Object.entries(props || {})) {
            if (value !== undefined && value !== null && value !== "") {
                cleanProps[key] = typeof value === "string" ? value.slice(0, 80) : value;
            }
        }
        if (Object.keys(cleanProps).length > 0) {
            umami.track(String(name).slice(0, 50), cleanProps);
        } else {
            umami.track(String(name).slice(0, 50));
        }
    } catch (_) {
        // Never block app interaction if analytics is unavailable.
    }
}

function sendAnalyticsEvent(path, payload) {
    if (path === "/api/analytics/place-search") {
        trackUmamiEvent("place_search", {
            target: payload?.target || "unknown",
            selected: Boolean(payload?.selected_place),
            result_count: typeof payload?.result_count === "number" ? payload.result_count : undefined
        });
    } else if (path === "/api/analytics/route-event" && payload?.event_type) {
        trackUmamiEvent(payload.event_type, {
            route_type: payload.route_type || "unknown",
            region: activeRegionId,
            segment_count: typeof payload.segment_count === "number" ? payload.segment_count : undefined
        });
    }

    fetch(`${API_BASE}${path}`, {
        method: "POST",
        headers: getAnalyticsHeaders(),
        body: JSON.stringify({
            ...payload,
            source: "web",
            client_session_id: analyticsSessionId
        })
    }).catch(err => console.warn("[Analytics] Failed to send event:", err));
}
window.analyticsSessionId = analyticsSessionId;
window.sendAnalyticsEvent = sendAnalyticsEvent;
window.trackUmamiEvent = trackUmamiEvent;
window.getGuestHeaders = getGuestHeaders;
window.getNavigationHeaders = getNavigationHeaders;

function summarizeRouteSegments(segments = []) {
    const typeCounts = {};
    segments.forEach(segment => {
        const type = segment?.type || "unknown";
        typeCounts[type] = (typeCounts[type] || 0) + 1;
    });
    return { segment_type_counts: typeCounts };
}

const OFFICIAL_ROUTE_PALETTE = {
    dark: {
        featured_spine: "#22d3ee",
        featured_loop: "#f59e0b",
        paths: "#2dd4bf",
        sidepath: "#7fa9a0",
        soft: "#e2b07e",
        protected: "#818cf8",
        lanes: "#38bdf8",
        sharrow: "#a78bfa",
        designated: "#c084fc",
        connectors: "#94a3b8",
        other: "#94a3b8",
    },
    daylight: {
        featured_spine: "#0369a1",
        featured_loop: "#d97706",
        paths: "#0d9488",
        sidepath: "#58938a",
        soft: "#b45309",
        protected: "#4f46e5",
        lanes: "#0284c7",
        sharrow: "#8b5cf6",
        designated: "#7c3aed",
        connectors: "#475569",
        other: "#475569",
    },
};

function resolveBikeRouteDesignationKey(props) {
    const featuredRoute = (props?.featured_route || "").trim();
    if (featuredRoute) {
        const tier = (props?.featured_tier || "").trim().toLowerCase();
        return tier === "loop" ? "featured_loop" : "featured_spine";
    }
    const onroadSubtype = (props?.onroad_subtype || "").trim().toLowerCase();
    if (onroadSubtype === "sharrow") return "sharrow";
    const rawCat = (props?.route_category || "").trim().toLowerCase();
    const pathSubtype = (props?.path_subtype || "").trim().toLowerCase();
    if (rawCat === "paths") {
        if (pathSubtype === "sidepath") return "sidepath";
        if (pathSubtype === "soft") return "soft";
        return "paths";
    }
    return rawCat || "other";
}

function getOfficialRouteColor(props, theme = currentMapTheme) {
    const palette = theme === "daylight" ? OFFICIAL_ROUTE_PALETTE.daylight : OFFICIAL_ROUTE_PALETTE.dark;
    const key = resolveBikeRouteDesignationKey(props);
    return palette[key] || palette.other;
}

// Objective 5-tier route & intersection comfort/quality palette (aligned with backend & iOS)
const ROUTE_QUALITY_COLORS = {
    great: "#00e676",   // Emerald green — dedicated path / protected lane
    good: "#84cc16",    // Lime green — quiet street / calm crossing
    fair: "#facc15",    // Yellow — moderate 30-35 mph road or calm sidewalk
    caution: "#ff7a00", // Orange — arterial sidewalk / 1x major road crossing
    poor: "#ff1744"     // Red — high-speed arterial lane / 2x major intersection / unsafe
};

const ROUTE_QUALITY_LABELS = {
    great: "Dedicated Path",
    good: "Quiet Street",
    fair: "Moderate",
    caution: "Caution",
    poor: "High-Stress"
};

function isLightQualityColor(hex) {
    return hex === "#00e676" || hex === "#84cc16" || hex === "#facc15";
}

function resolveSegmentQuality(segment) {
    const rawTier = String(segment?.quality || "").toLowerCase();
    if (ROUTE_QUALITY_COLORS[rawTier]) {
        return {
            tier: rawTier,
            color: segment.quality_color || ROUTE_QUALITY_COLORS[rawTier],
            label: ROUTE_QUALITY_LABELS[rawTier]
        };
    }
    const type = segment?.type || "residential";
    const speed = Number(segment?.speed_mph) || 0;
    const arterialAdj = Boolean(segment?.arterial_adjacent);
    const majorCross = Number(segment?.crossing_major_roads) || 0;
    let tier = "good";
    if (segment?.bicycles_allowed === "No" || type === "blocked" || type === "crossing_unsafe" || type === "busy_undesignated") {
        tier = "poor";
    } else if (type === "crossing_safe") {
        tier = majorCross >= 2 ? "poor" : (majorCross === 1 ? "caution" : (speed >= 30 ? "fair" : "good"));
    } else if (type === "separated_path") {
        tier = "great";
    } else if (type === "residential") {
        tier = "good";
    } else if (type === "sharrow_minor") {
        tier = speed >= 40 ? "caution" : "fair";
    } else if (type === "sidewalk") {
        tier = (arterialAdj || speed >= 40) ? "caution" : "fair";
    } else if (type === "sidewalk_forced") {
        tier = speed >= 45 ? "poor" : "caution";
    } else if (type === "busy_with_lane") {
        if (speed > 0 && speed <= 25) tier = "good";
        else if (speed > 0 && speed <= 35) tier = "fair";
        else if (speed >= 40 || segment?.bikestress === "High") tier = "poor";
        else tier = "caution";
    } else if (type === "busy_with_sharrow") {
        tier = (speed > 0 && speed <= 30) ? "caution" : "poor";
    }
    return {
        tier,
        color: ROUTE_QUALITY_COLORS[tier],
        label: ROUTE_QUALITY_LABELS[tier]
    };
}

// Infrastructure type to color mapping (legacy fallback & weight slider badges)
const INFRA_COLORS = {
    "separated_path": "#00e676",      // Emerald Green
    "residential": "#81c784",         // Muted Light Green
    "sharrow_minor": "#ffb300",       // Amber
    "sidewalk": "#00e5ff",            // Cyan
    "busy_with_lane": "#ff5722",      // Deep Orange
    "busy_with_sharrow": "#ff1744",   // Crimson/Red
    "busy_undesignated": "#9c27b0",   // Purple
    "sidewalk_forced": "#e91e63",     // Magenta
    "crossing_safe": "#00bfa5",       // Emerald Teal
    "crossing_unsafe": "#ff9100"      // Coral Orange
};

const OFFICIAL_CUES = {
    b180: [
        "Start at Valmont Bike Park (home base).",
        "Head west on Valmont Road path.",
        "Turn north on 30th St path, then west on Glenwood Drive.",
        "Turn north on Folsom St path to Iris Ave.",
        "Head west on Iris Ave path to Broadway.",
        "Turn south on Broadway path to Cedar Ave.",
        "Head west on Cedar Ave (residential street) to North Boulder Park.",
        "Turn south on 9th St to Mapleton Ave, then head west.",
        "Turn south on 4th St / 5th St to Pine St, then west to 3rd St.",
        "Head south on 3rd St to Canyon Blvd (Canyon path).",
        "Go west on Canyon path to Eben G. Fine Park.",
        "Route east along the scenic Boulder Creek Path back to 30th St.",
        "Turn north on 30th St path to Valmont Road.",
        "Head east on Valmont Road path to finish back at Valmont Bike Park."
    ],
    b360: [
        "Start at Valmont Bike Park.",
        "Head east on Valmont Road path to the Cottonwood Trail.",
        "Take Cottonwood Trail heading northeast under Foothills Parkway.",
        "Follow Cottonwood Trail west along the creek all the way to Jay Road.",
        "Head west on Jay Road bike lanes to Diagonal Highway Path.",
        "Turn southwest on Diagonal Highway Path to 47th St / Kalmia Ave.",
        "Go west on Kalmia Ave to 26th St, then north to Elks Club Rd.",
        "Take the Foothills Trail heading west/north around Wonderland Lake.",
        "Ride south from Wonderland Lake along the Foothills Trail to Linden Ave.",
        "Head south on 4th St (residential greenstreet corridor) to Cedar Ave.",
        "Go west on Cedar Ave to 3rd St, then south to Mapleton Ave.",
        "Turn west on Mapleton Ave to 1st St, then south to Canyon Blvd.",
        "Take Canyon path west to Eben G. Fine Park.",
        "Head south from Eben G. Fine Park on 9th St / 12th St to Chautauqua Park.",
        "Go east from Chautauqua on Baseline Rd path / 20th St to Moorhead Ave.",
        "Head south on Moorhead Ave to Martin Park / Bear Creek Path.",
        "Take Bear Creek Path heading east under US 36 to Foothills Parkway Path.",
        "Go south along Foothills Parkway Path to Bobolink Trailhead.",
        "Take South Boulder Creek Trail north through East Boulder Community Park.",
        "Continue north along South Boulder Creek Trail to Valmont Road.",
        "Head west on Valmont Road path to finish back at Valmont Bike Park."
    ]
};

let DEFAULT_WEIGHTS = {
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
    "ebike_restricted": 1.0,
    "hill_penalty": 1.0,
    "signed_bike_route": 0.9
};

let SYSTEM_DEFAULT_WEIGHTS = {};
const ROUTE_TUNING_PROFILES_KEY = "colorado_bike_map_route_tuning_profiles";
const ACTIVE_ROUTE_TUNING_PROFILE_KEY = "colorado_bike_map_active_route_tuning_profile_id";
const SAVED_ROUTES_KEY = "colorado_bike_map_saved_routes";
let routeTuningProfiles = [];
let activeRouteTuningProfileId = localStorage.getItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY) || "";
let weightsEditorProfileId = null;
let weightsEditorRestoreState = null;
let savedRoutes = [];
let activeSavedRouteId = null;
let activeOfficialRouteType = null;
let calculateRouteRequestSeq = 0;
let lastRouteLengthMeters = null;
let lastRouteElevationGainMeters = null;
let editingSavedRouteId = null;
let hasIncomingSharedRoute = false;
let isViewingSharedRoute = false;
let isSharedRouteViewerActive = false;
let activeSharedWeightsOverride = null;
let activeSharedOffsetsOverride = null;
let currentSharePayload = null;
let initialUrlMapView = null;
let isProgrammaticFitActive = false;

function parseInitialMapViewFromUrl() {
    try {
        const params = new URLSearchParams(window.location.search);
        const rawLat = params.get("lat");
        const rawLon = params.get("lon") ?? params.get("lng");
        const rawZoom = params.get("z") ?? params.get("zoom");
        if (rawLat !== null && rawLon !== null) {
            const lat = parseFloat(rawLat);
            const lon = parseFloat(rawLon);
            const zoom = rawZoom !== null ? parseFloat(rawZoom) : 14;
            if (Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180) {
                return {
                    lat,
                    lon,
                    zoom: Number.isFinite(zoom) ? Math.min(20, Math.max(8, zoom)) : 14
                };
            }
        }
        const hash = (window.location.hash || "").replace(/^#/, "");
        const m = hash.match(/^(\d+(?:\.\d+)?)\/(-?\d+(?:\.\d+)?)\/(-?\d+(?:\.\d+)?)$/);
        if (m) {
            const zoom = parseFloat(m[1]);
            const lat = parseFloat(m[2]);
            const lon = parseFloat(m[3]);
            if (Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180) {
                return {
                    lat,
                    lon,
                    zoom: Number.isFinite(zoom) ? Math.min(20, Math.max(8, zoom)) : 14
                };
            }
        }
    } catch (_) {
        // Ignore malformed URL parameters
    }
    return null;
}


// Initialize app when DOM loads
document.addEventListener("DOMContentLoaded", async () => {
    hasIncomingSharedRoute = hasSharedRouteQueryParams();
    if (hasIncomingSharedRoute) {
        enterSharedRouteViewerMode({ loading: true });
    }
    registerMapServiceWorker();
    await resolveMapStyleOrigin();
    initMap();
    initMapThemeControls();
    initAppNavigation();
    await loadBackendConfig();
    initDebugMode();
    if (hasIncomingSharedRoute) {
        await loadIncomingSharedRouteFromUrl();
    } else if (!initialUrlMapView) {
        initWelcomeModal();
    }
    initializeHistoryDetailControls();
    loadCrossings();
    loadPlaygrounds();
    await initAuth();
    updateLocateButtonVisuals();
    document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") {
            syncGeolocationPermissionState();
        }
    });
});

function registerMapServiceWorker() {
    if (!("serviceWorker" in navigator)) return;
    if (!window.isSecureContext) return;
    navigator.serviceWorker.register("/sw.js").catch((err) => {
        console.debug("[SW] Service Worker registration skipped:", err);
    });
}

async function resolveMapStyleOrigin() {
    mapStyleOrigin = "";
    if (!API_BASE) return;
    try {
        const resp = await fetch("/map-styles/dark.json", { method: "HEAD" });
        if (resp.ok) {
            mapStyleOrigin = "";
            return;
        }
    } catch (_) {
        // Fallback below when serving static frontend without nginx proxy (e.g. ./start.sh)
    }
    mapStyleOrigin = API_BASE;
}

function getMapStyleUrl(theme = currentMapTheme) {
    const safeTheme = VALID_MAP_THEMES.has(theme) ? theme : "dark";
    return `${mapStyleOrigin}/map-styles/${safeTheme}.json`;
}

function toLatLng(val) {
    if (!val) return null;
    if (Array.isArray(val) && val.length >= 2) {
        return { lat: Number(val[0]), lng: Number(val[1]) };
    }
    if (typeof val === "object") {
        const lat = Number(val.lat);
        const lng = Number(val.lng ?? val.lon);
        if (Number.isFinite(lat) && Number.isFinite(lng)) {
            return { lat, lng };
        }
    }
    return null;
}

function toLngLat(val) {
    const ll = toLatLng(val);
    return ll ? [ll.lng, ll.lat] : [BOULDER_CO[1], BOULDER_CO[0]];
}

function getMarkerLatLng(marker) {
    if (!marker) return null;
    const ll = marker.getLngLat();
    return { lat: ll.lat, lng: ll.lng };
}

function removeMapMarker(marker) {
    if (marker && typeof marker.remove === "function") {
        marker.remove();
    }
}

function latLngCoordsToGeoJson(coords) {
    return (coords || [])
        .filter((pt) => Array.isArray(pt) && pt.length >= 2 && Number.isFinite(Number(pt[0])) && Number.isFinite(Number(pt[1])))
        .map((pt) => [Number(pt[1]), Number(pt[0])]);
}

function createBoundsFromLatLngs(points) {
    const bounds = new maplibregl.LngLatBounds();
    let count = 0;
    for (const pt of points || []) {
        const ll = toLatLng(pt);
        if (ll && Number.isFinite(ll.lat) && Number.isFinite(ll.lng)) {
            bounds.extend([ll.lng, ll.lat]);
            count += 1;
        }
    }
    return count > 0 ? bounds : null;
}

function fitMapToLatLngs(targetMap, points, options = {}) {
    if (!targetMap) return;
    const bounds = createBoundsFromLatLngs(points);
    if (!bounds) return;
    const sw = bounds.getSouthWest();
    const ne = bounds.getNorthEast();
    const animated = options.animate !== false && (options.duration ?? 500) > 0;
    if (animated && targetMap === map) {
        isProgrammaticFitActive = true;
        targetMap.once("moveend", () => {
            isProgrammaticFitActive = false;
            renderActiveCrossingsForCurrentZoom();
        });
    }
    if (Math.abs(ne.lat - sw.lat) < 1e-6 && Math.abs(ne.lng - sw.lng) < 1e-6) {
        targetMap.easeTo({
            center: [sw.lng, sw.lat],
            zoom: options.maxZoom || 15,
            duration: animated ? (options.duration ?? 500) : 0,
            animate: animated
        });
        return;
    }
    targetMap.fitBounds(bounds, {
        ...options,
        duration: animated ? (options.duration ?? 500) : 0,
        animate: animated
    });
}

// Load dynamic presets and weight metadata from backend configuration API
async function loadBackendConfig() {
    try {
        const response = await fetch(`${API_BASE}/api/config`);
        const config = await response.json();
        
        // 1. Populate weights metadata and override defaults
        config.weights.forEach(w => {
            DEFAULT_WEIGHTS[w.key] = w.default;
            SYSTEM_DEFAULT_WEIGHTS[w.key] = w.default;
        });

        // 2. Render sliders dynamically
        const slidersContainer = document.getElementById("sliders-container");
        if (slidersContainer) {
            slidersContainer.innerHTML = "";
            config.weights.forEach(w => {
                const group = document.createElement("div");
                group.className = "weight-group";
                
                // Keep class colors aligned with INFRA_COLORS keys
                const colorClass = w.key.replace(/_/g, "-");
                
                group.innerHTML = `
                    <div class="weight-label">
                        <span><i class="fa-solid ${w.web_icon} text-${colorClass}"></i> ${w.name}</span>
                        <span id="val-${w.key}" class="weight-value">${w.default.toFixed(1)}x</span>
                    </div>
                    <input type="range" id="weight-${w.key}" min="${w.min}" max="${w.max}" step="${w.step}" value="${w.default}">
                    <span class="subtext">${w.description}</span>
                `;
                slidersContainer.appendChild(group);
            });
        }

        // 3. Populate and render regions selector dynamically
        unifiedRoutingEnabled = Boolean(config.unified_routing);
        unifiedGraphId = config.graph_id || "front_range";
        if (Array.isArray(config.service_bbox) && config.service_bbox.length === 4) {
            serviceBbox = config.service_bbox;
        }
        if (config.regions) {
            regionsConfig = config.regions;
            defaultRegionId = config.default_region || "boulder";
            populateRegionSelector();
        }

        // 4. Save presets and render active region presets
        allPresets = config.presets || [];
        const savedRegion = sessionStorage.getItem("active_routing_region");
        const deepLinkRegion = initialUrlMapView ? resolveNamedRegionForCoords(initialUrlMapView.lat, initialUrlMapView.lon) : null;
        const hasSavedManualRegion = Boolean(savedRegion && regionsConfig[savedRegion] && !deepLinkRegion);
        const initialRegion = (deepLinkRegion && regionsConfig[deepLinkRegion])
            ? deepLinkRegion
            : (hasSavedManualRegion ? savedRegion : defaultRegionId);
        regionSelectionMode = hasSavedManualRegion ? "manual" : "auto";
        autoRegionSource = deepLinkRegion ? "map" : "default";
        switchRegion(initialRegion, {
            manual: hasSavedManualRegion,
            preserveCamera: Boolean(initialUrlMapView || hasIncomingSharedRoute)
        });
        if (initialUrlMapView && map) {
            map.jumpTo({ center: [initialUrlMapView.lon, initialUrlMapView.lat], zoom: initialUrlMapView.zoom });
        }

        // Initialize sliders and listeners immediately so geolocation delays or stalls
        // on mobile browsers can never prevent UI controls from becoming interactive.
        initSliders();
        initEventListeners();
        if (!(savedRegion && regionsConfig[savedRegion]) && !hasSharedRouteQueryParams() && !initialUrlMapView) {
            initialRegionLookupPromise = selectInitialRegionFromLocation();
        }
        await loadRouteTuningProfiles();
        await loadSavedRoutes();
        console.log("Successfully loaded backend dynamic configurations.");
        
    } catch (err) {
        console.warn("Failed to load dynamic backend configurations. Using hardcoded web fallbacks:", err);
        // Fallback to local rendering of original layout if server is down
        fallbackLocalRendering();
    }
}

// Fallback in case python backend is offline on startup
function fallbackLocalRendering() {
    // 1. Render default sliders locally
    const slidersContainer = document.getElementById("sliders-container");
    if (slidersContainer) {
        const fallbacks = [
            { key: "separated_path", name: "Separated Paths", desc: "Multi-use paths, greenways, cycletracks", icon: "fa-leaf", min: 0.3, max: 2.0, step: 0.1, val: 0.5 },
            { key: "sharrow_minor", name: "Quiet Streets (Sharrows)", desc: "Quiet streets with shared lane markings", icon: "fa-shield", min: 0.5, max: 5.0, step: 0.1, val: 1.5 },
            { key: "residential", name: "Residential Streets", desc: "Quiet side streets without designations", icon: "fa-house", min: 0.5, max: 5.0, step: 0.1, val: 0.7 },
            { key: "sidewalk", name: "Sidewalk Routing", desc: "Separate sidewalks, pedestrian ways, slow speed", icon: "fa-walking", min: 1.0, max: 10.0, step: 0.5, val: 2.0 },
            { key: "busy_with_lane", name: "Busy Roads w/ Bike Lane", desc: "Secondary/tertiary roads with painted lanes", icon: "fa-road", min: 2.0, max: 15.0, step: 0.5, val: 5.0 },
            { key: "busy_with_sharrow", name: "Busy Roads w/ Sharrows", desc: "Busy arterials with sharrows", icon: "fa-triangle-exclamation", min: 3.0, max: 25.0, step: 1.0, val: 8.0 },
            { key: "busy_undesignated", name: "Busy Roads (Undesignated)", desc: "Arterials without bike infrastructure (feeder-only)", icon: "fa-skull-crossbones", min: 5.0, max: 50.0, step: 1.0, val: 15.0 },
            { key: "sidewalk_forced", name: "Sidewalk on 4+ Lanes", desc: "Forced sidewalk walk on 4+ lane roads", icon: "fa-ban", min: 2.0, max: 20.0, step: 1.0, val: 6.0 },
            { key: "crossing_safe", name: "Safe Crossings", desc: "Signalized, beacon-flashing, or bike crossings", icon: "fa-traffic-light", min: 0.5, max: 3.0, step: 0.1, val: 1.0 },
            { key: "crossing_unsafe", name: "Unsignalized Crossings", desc: "Unmarked or non-signalized busy street crossings", icon: "fa-triangle-exclamation", min: 1.0, max: 10.0, step: 0.5, val: 6.0 },
            { key: "stress_low", name: "Low Stress Modifier", desc: "Additional multiplier applied to low stress roads", icon: "fa-heart-circle-check", min: 0.5, max: 1.5, step: 0.1, val: 0.7 },
            { key: "stress_high", name: "High Stress Modifier", desc: "Additional penalty applied to high stress roads", icon: "fa-circle-exclamation", min: 1.0, max: 10.0, step: 0.5, val: 2.0 },
            { key: "offstreet_multiuse", name: "Multi-Use Path Modifier", desc: "Additional multiplier applied to off-street paths", icon: "fa-tree-city", min: 0.5, max: 1.5, step: 0.1, val: 0.8 },
            { key: "ebike_restricted", name: "E-Bike Prohibited Penalty", desc: "Additional penalty applied if e-bikes are prohibited", icon: "fa-bolt-lightning", min: 1.0, max: 10.0, step: 0.5, val: 1.0 },
            { key: "hill_penalty", name: "Hill Avoidance", desc: "Uphill penalty strength for steep grades (>3% and >6%); 0 ignores hills", icon: "fa-mountain", min: 0.0, max: 3.0, step: 0.25, val: 1.0 },
            { key: "signed_bike_route", name: "Signed Bike Routes", desc: "Modest preference bonus for OSM signed bicycle routes (LCN / RCN / NCN)", icon: "fa-signs-post", min: 0.7, max: 1.2, step: 0.05, val: 0.9 }
        ];
        slidersContainer.innerHTML = "";
        fallbacks.forEach(w => {
            DEFAULT_WEIGHTS[w.key] = w.val;
            SYSTEM_DEFAULT_WEIGHTS[w.key] = w.val;
            const group = document.createElement("div");
            group.className = "weight-group";
            const colorClass = w.key.replace(/_/g, "-");
            group.innerHTML = `
                <div class="weight-label">
                    <span><i class="fa-solid ${w.icon} text-${colorClass}"></i> ${w.name}</span>
                    <span id="val-${w.key}" class="weight-value">${w.val.toFixed(1)}x</span>
                </div>
                <input type="range" id="weight-${w.key}" min="${w.min}" max="${w.max}" step="${w.step}" value="${w.val}">
                <span class="subtext">${w.desc}</span>
            `;
            slidersContainer.appendChild(group);
        });
    }

    // 2. Initialize default regions and presets locally
    regionsConfig = {
        boulder: {
            name: "Boulder",
            display_order: 0,
            bbox: [39.96, -105.30, 40.09, -105.18]
        },
        broomfield: {
            name: "Broomfield",
            display_order: 1,
            bbox: [39.88, -105.17, 40.03, -104.98]
        },
        louisville_lafayette: {
            name: "Louisville & Lafayette",
            display_order: 2,
            bbox: [39.96, -105.17, 40.02, -105.07]
        },
        superior: {
            name: "Superior",
            display_order: 3,
            bbox: [39.915, -105.195, 39.962, -105.125]
        },
        erie: {
            name: "Erie",
            display_order: 4,
            bbox: [40.02, -105.095, 40.085, -104.995]
        },
        westminster: {
            name: "Westminster",
            display_order: 5,
            bbox: [39.85, -105.12, 39.91, -104.99]
        },
        arvada: {
            name: "Arvada",
            display_order: 6,
            bbox: [39.77, -105.19, 39.86, -105.03]
        },
        golden: {
            name: "Golden",
            display_order: 7,
            bbox: [39.71, -105.26, 39.79, -105.15]
        },
        lakewood: {
            name: "Lakewood & Wheat Ridge",
            display_order: 8,
            bbox: [39.66, -105.17, 39.79, -105.04]
        },
        denver: {
            name: "Denver",
            display_order: 9,
            bbox: [39.65, -105.06, 39.80, -104.88]
        },
        englewood: {
            name: "Englewood & Sheridan",
            display_order: 10,
            bbox: [39.62, -105.05, 39.675, -104.96]
        },
        littleton: {
            name: "Littleton",
            display_order: 11,
            bbox: [39.565, -105.08, 39.635, -104.96]
        },
        greenwood_village: {
            name: "Greenwood Village & Cherry Creek",
            display_order: 12,
            bbox: [39.595, -104.97, 39.665, -104.80]
        },
        centennial: {
            name: "Centennial",
            display_order: 13,
            bbox: [39.555, -105.00, 39.605, -104.80]
        },
        highlands_ranch: {
            name: "Highlands Ranch",
            display_order: 14,
            bbox: [39.52, -105.06, 39.575, -104.88]
        },
        aurora: {
            name: "Aurora",
            display_order: 15,
            bbox: [39.595, -104.88, 39.775, -104.70]
        },
        thornton_northglenn: {
            name: "Thornton & Northglenn",
            display_order: 16,
            bbox: [39.85, -105.01, 39.99, -104.87]
        },
        brighton_commerce_city: {
            name: "Brighton & Commerce City",
            display_order: 17,
            bbox: [39.775, -104.96, 40.04, -104.70]
        },
        longmont: {
            name: "Longmont & Lyons",
            display_order: 18,
            bbox: [40.10, -105.30, 40.25, -104.96]
        },
        loveland_berthoud: {
            name: "Loveland & Berthoud",
            display_order: 19,
            bbox: [40.27, -105.26, 40.42, -104.93]
        }
    };
    defaultRegionId = "boulder";
    allPresets = [
        { name: "Boulder Loops B-180", desc: "12 mi scenic loop (Valmont Park)", start: [40.030, -105.234], end: [40.030, -105.234], waypoints: [[40.033,-105.253],[40.038,-105.263],[40.028,-105.281],[40.028,-105.283],[40.021,-105.291],[40.015,-105.292],[40.014,-105.275],[40.015,-105.253]], route_type: "b180" },
        { name: "Boulder Loops B-360", desc: "24 mi grand loop (Valmont Park)", start: [40.030, -105.234], end: [40.030, -105.234], waypoints: [[40.034,-105.225],[40.052,-105.207],[40.054,-105.228],[40.040,-105.249],[40.046,-105.265],[40.060,-105.275],[40.039,-105.289],[40.028,-105.289],[40.015,-105.292],[39.998,-105.283],[39.991,-105.263],[39.986,-105.238],[39.981,-105.233],[39.998,-105.228],[40.030,-105.210]], route_type: "b360" }
    ];
    populateRegionSelector();
    switchRegion(defaultRegionId, { manual: false });

    initSliders();
    initEventListeners();
    loadRouteTuningProfiles();
    loadSavedRoutes();
}

function escapeHtml(value) {
    return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function getThemeCasingColor() {
    return currentMapTheme === "daylight" ? "#ffffff" : "#070b12";
}

function ensureDynamicOverlayLayers() {
    if (!map || !map.getStyle()) return;

    const addOrUpdateSource = (id, data) => {
        const existing = map.getSource(id);
        if (existing) {
            existing.setData(data);
        } else {
            map.addSource(id, { type: "geojson", data });
        }
    };

    addOrUpdateSource("active-route-casing", dynamicOverlayData.routeCasing);
    addOrUpdateSource("active-route-segments", dynamicOverlayData.routeSegments);
    addOrUpdateSource("active-route-crossings", dynamicOverlayData.routeCrossings);
    addOrUpdateSource("active-route-hover", dynamicOverlayData.routeHover);
    addOrUpdateSource("route-drag-preview", dynamicOverlayData.routeDragPreview);
    addOrUpdateSource("waypoints-source", dynamicOverlayData.waypoints);
    addOrUpdateSource("history-route-line", dynamicOverlayData.historyLine);
    addOrUpdateSource("history-route-point", dynamicOverlayData.historyPoint);
    addOrUpdateSource("inspect-highlight", dynamicOverlayData.inspectHighlight);

    const planVisibility = mapNonPlanMode ? "none" : "visible";

    if (!map.getLayer("active-route-casing-layer")) {
        map.addLayer({
            id: "active-route-casing-layer",
            type: "line",
            source: "active-route-casing",
            layout: { "line-cap": "round", "line-join": "round", visibility: planVisibility },
            paint: {
                "line-color": getThemeCasingColor(),
                "line-width": 10.5,
                "line-opacity": 0.85
            }
        });
    } else {
        map.setPaintProperty("active-route-casing-layer", "line-color", getThemeCasingColor());
    }

    if (!map.getLayer("active-route-segments-layer")) {
        map.addLayer({
            id: "active-route-segments-layer",
            type: "line",
            source: "active-route-segments",
            layout: { "line-cap": "round", "line-join": "round", visibility: planVisibility },
            paint: {
                "line-color": ["coalesce", ["get", "color"], "#64ffda"],
                "line-width": 6.5,
                "line-opacity": 0.96
            }
        });
    }

    if (!map.getLayer("active-route-crossings-layer")) {
        map.addLayer({
            id: "active-route-crossings-layer",
            type: "line",
            source: "active-route-crossings",
            layout: { "line-cap": "round", "line-join": "round", visibility: planVisibility },
            paint: {
                "line-color": ["coalesce", ["get", "color"], "#ff9100"],
                "line-width": 6.5,
                "line-opacity": 0.96,
                "line-dasharray": [1.5, 1.5]
            }
        });
    }

    if (!map.getLayer("active-route-hover-layer")) {
        map.addLayer({
            id: "active-route-hover-layer",
            type: "line",
            source: "active-route-hover",
            layout: { "line-cap": "round", "line-join": "round", visibility: planVisibility },
            paint: {
                "line-color": ["coalesce", ["get", "color"], "#64ffda"],
                "line-width": 9.0,
                "line-opacity": 1.0
            }
        });
    }

    if (!map.getLayer("route-drag-preview-layer")) {
        map.addLayer({
            id: "route-drag-preview-layer",
            type: "line",
            source: "route-drag-preview",
            layout: { "line-cap": "round", "line-join": "round", visibility: planVisibility },
            paint: {
                "line-color": "#64ffda",
                "line-width": 4.0,
                "line-opacity": 0.85,
                "line-dasharray": [2.0, 2.0]
            }
        });
    }

    if (!map.getLayer("history-route-line-layer")) {
        map.addLayer({
            id: "history-route-line-layer",
            type: "line",
            source: "history-route-line",
            layout: { "line-cap": "round", "line-join": "round", visibility: planVisibility },
            paint: {
                "line-color": "#f97316",
                "line-width": 5,
                "line-opacity": 0.92
            }
        });
    }

    if (!map.getLayer("history-route-point-layer")) {
        map.addLayer({
            id: "history-route-point-layer",
            type: "circle",
            source: "history-route-point",
            layout: { visibility: planVisibility },
            paint: {
                "circle-radius": 6,
                "circle-color": "#f97316",
                "circle-stroke-color": "#ffffff",
                "circle-stroke-width": 2
            }
        });
    }

    if (!map.getLayer("waypoints-circle-layer")) {
        map.addLayer({
            id: "waypoints-circle-layer",
            type: "circle",
            source: "waypoints-source",
            layout: { visibility: planVisibility },
            paint: {
                "circle-radius": 6,
                "circle-color": "#ffb300",
                "circle-opacity": 0.75,
                "circle-stroke-color": "#ffffff",
                "circle-stroke-width": 2
            }
        });
    }

    if (!map.getLayer("inspect-highlight-layer")) {
        map.addLayer({
            id: "inspect-highlight-layer",
            type: "line",
            source: "inspect-highlight",
            layout: { "line-cap": "round", "line-join": "round", visibility: planVisibility },
            paint: {
                "line-color": "#ff9100",
                "line-width": 8,
                "line-opacity": 0.92,
                "line-dasharray": [1.5, 1.5]
            }
        });
    }
}

function updateDynamicOverlaySource(key, sourceId, featureCollection) {
    dynamicOverlayData[key] = featureCollection || EMPTY_FEATURE_COLLECTION;
    if (!map || !map.getStyle()) return;
    const src = map.getSource(sourceId);
    if (src) {
        src.setData(dynamicOverlayData[key]);
    } else if (map.isStyleLoaded()) {
        ensureDynamicOverlayLayers();
    }
}

function syncOfficialBikeRoutesVisibility() {
    if (!map || !map.getStyle()) return;
    const visible = getOfficialRoutesPreference();
    const visibility = visible ? "visible" : "none";
    for (const layerId of OFFICIAL_BIKE_ROUTE_LAYER_IDS) {
        if (map.getLayer(layerId)) {
            map.setLayoutProperty(layerId, "visibility", visibility);
        }
    }
}

function syncPlanOverlayLayerVisibility() {
    if (!map || !map.getStyle()) return;
    const visibility = mapNonPlanMode ? "none" : "visible";
    for (const layerId of PLAN_OVERLAY_LAYER_IDS) {
        if (map.getLayer(layerId)) {
            map.setLayoutProperty(layerId, "visibility", visibility);
        }
    }
    const markerDisplay = mapNonPlanMode ? "none" : "";
    waypointMarkers.forEach(marker => {
        const el = marker?.getElement?.();
        if (el) el.style.display = markerDisplay;
    });
    activeCrossingMarkers.forEach(marker => {
        const el = marker?.getElement?.();
        if (el) el.style.display = markerDisplay;
        if (mapNonPlanMode && marker?.getPopup?.()?.isOpen?.()) {
            marker.getPopup().remove();
        }
    });
    if (mapNonPlanMode) {
        hideRouteDragHandle();
        hideMapContextMenu();
    }
}

function syncMapThemeUI() {
    const isDaylight = currentMapTheme === "daylight";
    if (document.body) {
        document.body.classList.toggle("map-theme-daylight", isDaylight);
    }
    const mapContainer = map?.getContainer?.() || document.getElementById("map");
    if (mapContainer) {
        mapContainer.classList.toggle("map-theme-daylight", isDaylight);
    }
    document.querySelectorAll(".map-theme-btn[data-map-theme]").forEach((btn) => {
        const active = btn.dataset.mapTheme === currentMapTheme;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
    });
    const floatingBtn = document.getElementById("btn-toggle-map-theme");
    if (floatingBtn) {
        const isDark = currentMapTheme === "dark";
        floatingBtn.innerHTML = isDark
            ? '<i class="fa-solid fa-sun"></i>'
            : '<i class="fa-solid fa-moon"></i>';
        floatingBtn.title = isDark ? "Switch to Daylight map" : "Switch to Dark map";
    }
}

function setMapTheme(themeId) {
    const nextTheme = VALID_MAP_THEMES.has(themeId) ? themeId : "dark";
    const changed = nextTheme !== currentMapTheme;
    currentMapTheme = nextTheme;
    localStorage.setItem(MAP_THEME_KEY, currentMapTheme);
    syncMapThemeUI();
    if (changed && map) {
        map.setStyle(getMapStyleUrl(currentMapTheme));
    }
}

function initMapThemeControls() {
    syncMapThemeUI();
    document.querySelectorAll(".map-theme-btn[data-map-theme]").forEach((btn) => {
        btn.addEventListener("click", () => {
            setMapTheme(btn.dataset.mapTheme);
        });
    });
    const floatingBtn = document.getElementById("btn-toggle-map-theme");
    if (floatingBtn) {
        floatingBtn.addEventListener("click", () => {
            setMapTheme(currentMapTheme === "dark" ? "daylight" : "dark");
        });
    }
}

function formatBikeRouteTooltipHtml(props) {
    const rawName = (props?.name || "Official Bike Route").trim();
    const designationKey = resolveBikeRouteDesignationKey(props);
    const dotColor = getOfficialRouteColor(props, currentMapTheme);
    const baseFacility = (props?.FACILITYTYPE || props?.route_category || "Bike Route")
        .replace(/_/g, " ")
        .replace(/\b\w/g, (c) => c.toUpperCase());
    let rawType = baseFacility;
    if (designationKey === "sharrow") {
        rawType = "Shared Lane (Sharrow)";
    } else if (designationKey === "featured_spine") {
        rawType = baseFacility && !baseFacility.toLowerCase().includes("regional spine")
            ? `Regional Spine · ${baseFacility}`
            : "Regional Spine Trail";
    } else if (designationKey === "featured_loop") {
        rawType = baseFacility && !baseFacility.toLowerCase().includes("loop")
            ? `Official Loop · ${baseFacility}`
            : "Official Bike Loop";
    } else if (designationKey === "connectors" && !props?.FACILITYTYPE) {
        rawType = "Trail / Crosswalk Connector";
    }
    const dotStyle = `display:inline-block;width:8px;height:8px;border-radius:50%;background:${dotColor};margin-right:6px;vertical-align:middle`;
    return `<span style="${dotStyle}"></span><strong>${escapeHtml(rawName)}</strong><br>Designation: ${escapeHtml(rawType)}`;
}

function getInteractiveQueryLayers(candidates) {
    if (!map || !map.getStyle()) return [];
    return candidates.filter((id) => {
        if (!map.getLayer(id)) return false;
        const vis = map.getLayoutProperty(id, "visibility");
        return vis !== "none";
    });
}

function clearHoverFeedback() {
    if (activeHoverPopup) {
        activeHoverPopup.remove();
        activeHoverPopup = null;
    }
    if (hoveredRouteFeatureId !== null) {
        hoveredRouteFeatureId = null;
        updateDynamicOverlaySource("routeHover", "active-route-hover", EMPTY_FEATURE_COLLECTION);
    }
    if (!routeLineDragState) {
        hideRouteDragHandle();
        if (map?.getCanvas?.()) {
            map.getCanvas().style.cursor = "";
        }
    }
}

function projectLngLatOntoLineCoords(lngLat, geometryOrCoords) {
    const lineGroups = [];
    if (geometryOrCoords && !Array.isArray(geometryOrCoords) && Array.isArray(geometryOrCoords.coordinates)) {
        if (geometryOrCoords.type === "MultiLineString") {
            geometryOrCoords.coordinates.forEach((line) => {
                if (Array.isArray(line) && line.length >= 2) lineGroups.push(line);
            });
        } else if (geometryOrCoords.coordinates.length >= 2) {
            lineGroups.push(geometryOrCoords.coordinates);
        }
    } else if (Array.isArray(geometryOrCoords) && geometryOrCoords.length >= 2) {
        if (Array.isArray(geometryOrCoords[0]) && Array.isArray(geometryOrCoords[0][0])) {
            geometryOrCoords.forEach((line) => {
                if (Array.isArray(line) && line.length >= 2) lineGroups.push(line);
            });
        } else {
            lineGroups.push(geometryOrCoords);
        }
    }
    if (lineGroups.length === 0) {
        return { lng: lngLat.lng, lat: lngLat.lat };
    }
    let bestPt = { lng: lngLat.lng, lat: lngLat.lat };
    let bestDistSq = Infinity;
    for (const geoCoords of lineGroups) {
        for (let i = 0; i < geoCoords.length - 1; i++) {
            const ax = Number(geoCoords[i][0]), ay = Number(geoCoords[i][1]);
            const bx = Number(geoCoords[i + 1][0]), by = Number(geoCoords[i + 1][1]);
            if (!Number.isFinite(ax) || !Number.isFinite(ay) || !Number.isFinite(bx) || !Number.isFinite(by)) continue;
            const dx = bx - ax, dy = by - ay;
            const lenSq = dx * dx + dy * dy;
            let t = lenSq > 0 ? ((lngLat.lng - ax) * dx + (lngLat.lat - ay) * dy) / lenSq : 0;
            t = Math.max(0, Math.min(1, t));
            const px = ax + t * dx;
            const py = ay + t * dy;
            const dSq = (lngLat.lng - px) ** 2 + (lngLat.lat - py) ** 2;
            if (dSq < bestDistSq) {
                bestDistSq = dSq;
                bestPt = { lng: px, lat: py };
            }
        }
    }
    return bestPt;
}

function queryHoveredRouteDragTarget(point, lngLat, hitRadiusPx = 8) {
    if (!map || !map.isStyleLoaded() || mapNonPlanMode || !point) return null;
    const routeLayers = getInteractiveQueryLayers([
        "active-route-segments-layer",
        "active-route-crossings-layer"
    ]);
    if (routeLayers.length === 0) return null;
    const queryBox = [
        [point.x - hitRadiusPx, point.y - hitRadiusPx],
        [point.x + hitRadiusPx, point.y + hitRadiusPx]
    ];
    const routeHits = map.queryRenderedFeatures(queryBox, { layers: routeLayers });
    if (routeHits.length === 0) return null;
    const hit = routeHits[0];
    const props = hit.properties || {};
    const legIndex = Number.isFinite(Number(props.leg_index)) ? Number(props.leg_index) : 0;
    const snapped = projectLngLatOntoLineCoords(lngLat, hit.geometry);
    return { hit, props, legIndex, snapped };
}

function hideRouteDragHandle() {
    hoveredRouteDragContext = null;
    if (routeDragHandleMarker) {
        routeDragHandleMarker.remove();
        routeDragHandleMarker = null;
    }
}

function canShapeCurrentRouteOnMap() {
    if (isSharedRouteViewerActive) return false;
    if (!startMarker || !endMarker) return false;
    if (activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360") return false;
    if (inspectModeActive || homeSelectionActive || routeSelectionTarget) return false;
    if (getActiveWaypointObjects().length >= MAX_ROUTE_WAYPOINTS) return false;
    if (document.getElementById("nav-overlay")?.classList.contains("visible")) return false;
    return true;
}

function showRouteDragHandle(lngLat, legIndex) {
    if (!canShapeCurrentRouteOnMap()) {
        hideRouteDragHandle();
        return;
    }
    hoveredRouteDragContext = { legIndex, lngLat: { lat: lngLat.lat, lng: lngLat.lng } };
    if (!routeDragHandleMarker) {
        const el = document.createElement("div");
        el.className = "route-drag-handle-marker";
        el.setAttribute("aria-hidden", "true");
        const dot = document.createElement("span");
        dot.className = "route-drag-handle-dot";
        el.appendChild(dot);
        routeDragHandleMarker = new maplibregl.Marker({
            element: el,
            anchor: "center",
            draggable: false
        }).setLngLat([lngLat.lng, lngLat.lat]).addTo(map);
    } else {
        routeDragHandleMarker.setLngLat([lngLat.lng, lngLat.lat]);
    }
}

function handleMapMouseMove(e) {
    if (!map || !map.isStyleLoaded() || mapNonPlanMode) return;
    if (routeLineDragState) return;
    if (typeof Navigation !== "undefined" && document.getElementById("nav-overlay")?.classList.contains("visible")) {
        clearHoverFeedback();
        return;
    }
    const canvas = map.getCanvas?.();
    if (e.originalEvent && canvas && e.originalEvent.target !== canvas) {
        clearHoverFeedback();
        return;
    }

    const queryBox = [
        [e.point.x - 6, e.point.y - 6],
        [e.point.x + 6, e.point.y + 6]
    ];

    // 1. Check active route segments / crossings first
    const routeTarget = queryHoveredRouteDragTarget(e.point, e.lngLat, 8);
    if (routeTarget) {
        const { hit, props, legIndex, snapped } = routeTarget;
        const canDrag = canShapeCurrentRouteOnMap();
        map.getCanvas().style.cursor = canDrag ? "grab" : "pointer";
        if (canDrag) {
            showRouteDragHandle(snapped, legIndex);
        } else {
            hideRouteDragHandle();
        }
        if (props.featureId !== hoveredRouteFeatureId) {
            hoveredRouteFeatureId = props.featureId;
            updateDynamicOverlaySource("routeHover", "active-route-hover", {
                type: "FeatureCollection",
                features: [{
                    type: "Feature",
                    geometry: hit.geometry,
                    properties: { color: props.color || "#64ffda" }
                }]
            });
        }
        if (!activeHoverPopup) {
            activeHoverPopup = new maplibregl.Popup({
                closeButton: false,
                closeOnClick: false,
                offset: 14,
                className: "map-hover-tooltip-popup"
            });
        }
        const dragHint = canDrag
            ? `<div style="margin-top:4px;font-size:11px;color:#64ffda;"><i class="fa-solid fa-hand"></i> Drag route to reshape</div>`
            : "";
        activeHoverPopup
            .setLngLat(e.lngLat)
            .setHTML((props.tooltipHtml || `<strong>${escapeHtml(props.name || "Route Segment")}</strong>`) + dragHint)
            .addTo(map);
        return;
    }

    hideRouteDragHandle();

    // 2. Check official bike-routes vector tile layers
    const bikeLayers = getInteractiveQueryLayers(OFFICIAL_BIKE_ROUTE_LAYER_IDS);
    if (bikeLayers.length > 0) {
        const bikeHits = map.queryRenderedFeatures(queryBox, { layers: bikeLayers });
        if (bikeHits.length > 0) {
            const hit = bikeHits[0];
            map.getCanvas().style.cursor = "pointer";
            if (hoveredRouteFeatureId !== null) {
                hoveredRouteFeatureId = null;
                updateDynamicOverlaySource("routeHover", "active-route-hover", EMPTY_FEATURE_COLLECTION);
            }
            if (!activeHoverPopup) {
                activeHoverPopup = new maplibregl.Popup({
                    closeButton: false,
                    closeOnClick: false,
                    offset: 12,
                    className: "map-hover-tooltip-popup"
                });
            }
            activeHoverPopup
                .setLngLat(e.lngLat)
                .setHTML(formatBikeRouteTooltipHtml(hit.properties))
                .addTo(map);
            return;
        }
    }

    clearHoverFeedback();
}

function showBikeRouteInspectPopup(lngLat, props) {
    if (activeInfoPopup) {
        activeInfoPopup.remove();
        activeInfoPopup = null;
    }
    const latlng = { lat: lngLat.lat, lng: lngLat.lng };
    const popupEl = document.createElement("div");
    popupEl.innerHTML = `
        <div>${formatBikeRouteTooltipHtml(props)}</div>
        <div class="bike-route-popup-actions">
            <button type="button" class="bike-route-popup-btn" data-action="start">Set Start</button>
            <button type="button" class="bike-route-popup-btn" data-action="end">Set Destination</button>
        </div>
    `;
    popupEl.querySelector('[data-action="start"]')?.addEventListener("click", () => {
        activeInfoPopup?.remove();
        setRoutePoint("start", latlng, { popup: "Start Point" });
    });
    popupEl.querySelector('[data-action="end"]')?.addEventListener("click", () => {
        activeInfoPopup?.remove();
        setRoutePoint("end", latlng, { popup: "Destination" });
    });

    activeInfoPopup = new maplibregl.Popup({ closeOnClick: true, offset: 12 })
        .setLngLat(lngLat)
        .setDOMContent(popupEl)
        .addTo(map);
}

// Initialize MapLibre GL JS Map
function initMap() {
    initialUrlMapView = parseInitialMapViewFromUrl();
    const initialCenter = initialUrlMapView
        ? [initialUrlMapView.lon, initialUrlMapView.lat]
        : [BOULDER_CO[1], BOULDER_CO[0]];
    const initialZoom = initialUrlMapView ? initialUrlMapView.zoom : ZOOM_LEVEL;
    map = new maplibregl.Map({
        container: "map",
        style: getMapStyleUrl(currentMapTheme),
        center: initialCenter,
        zoom: initialZoom,
        maxZoom: 20,
        attributionControl: { compact: true }
    });

    map.addControl(new maplibregl.NavigationControl({ visualizePitch: false }), "top-right");

    const applyStyleLayers = () => {
        ensureDynamicOverlayLayers();
        syncOfficialBikeRoutesVisibility();
        syncPlanOverlayLayerVisibility();
    };

    map.on("style.load", applyStyleLayers);
    map.on("styledata", () => {
        if (map.isStyleLoaded()) {
            applyStyleLayers();
        }
    });

    // Map Click, Right-Click, Long-Press & Hover Listeners
    map.on("click", onMapClick);
    map.on("contextmenu", onMapContextMenu);
    map.on("mousedown", onRouteLineMapMouseDown);
    map.on("mousemove", handleMapMouseMove);
    map.on("mouseout", (e) => {
        const related = e?.originalEvent?.relatedTarget;
        const canvasContainer = map?.getCanvasContainer?.();
        if (related && canvasContainer && canvasContainer.contains(related)) {
            return;
        }
        clearHoverFeedback();
    });
    map.on("movestart", hideMapContextMenu);
    map.on("moveend", () => {
        clearTimeout(mapMoveRegionDebounceTimer);
        mapMoveRegionDebounceTimer = setTimeout(() => {
            if (regionSelectionMode !== "auto") return;
            if (document.getElementById("nav-overlay")?.classList.contains("visible")) return;
            if (startMarker || endMarker || getActiveWaypointObjects().length > 0 || activePlanMapSource === "history") return;
            if (lastKnownUserLocation && resolveNamedRegionForCoords(lastKnownUserLocation.lat, lastKnownUserLocation.lng)) return;
            syncAutoRegion({ preserveCamera: true });
        }, 250);
    });
    map.on("zoom", () => renderActiveCrossingsForCurrentZoom());
    map.on("zoomend", () => renderActiveCrossingsForCurrentZoom());

    // Touch long-press support for map context menu
    const mapCanvas = map.getCanvas();
    let longPressTimer = null;
    let longPressOrigin = null;
    mapCanvas.addEventListener("touchstart", (ev) => {
        if (ev.touches.length !== 1) {
            clearTimeout(longPressTimer);
            return;
        }
        const touch = ev.touches[0];
        longPressOrigin = { x: touch.clientX, y: touch.clientY };
        clearTimeout(longPressTimer);
        longPressTimer = setTimeout(() => {
            if (!longPressOrigin || isSharedRouteViewerActive || document.getElementById("nav-overlay")?.classList.contains("visible")) return;
            const rect = mapCanvas.getBoundingClientRect();
            const pt = [longPressOrigin.x - rect.left, longPressOrigin.y - rect.top];
            const lngLat = map.unproject(pt);
            showMapContextMenu(longPressOrigin.x, longPressOrigin.y, { lat: lngLat.lat, lng: lngLat.lng });
            longPressOrigin = null;
        }, 480);
    }, { passive: true });
    mapCanvas.addEventListener("touchmove", (ev) => {
        if (!longPressOrigin || ev.touches.length !== 1) {
            clearTimeout(longPressTimer);
            return;
        }
        const touch = ev.touches[0];
        if (Math.hypot(touch.clientX - longPressOrigin.x, touch.clientY - longPressOrigin.y) > 10) {
            clearTimeout(longPressTimer);
            longPressOrigin = null;
        }
    }, { passive: true });
    mapCanvas.addEventListener("touchend", () => {
        clearTimeout(longPressTimer);
        longPressOrigin = null;
    }, { passive: true });
    syncMapThemeUI();
}

function hideMapContextMenu() {
    const menu = document.getElementById("map-context-menu");
    if (menu) menu.classList.add("hidden");
    mapContextMenuLatLng = null;
}

function showMapContextMenu(clientX, clientY, latlng) {
    const menu = document.getElementById("map-context-menu");
    if (!menu) return;
    mapContextMenuLatLng = { lat: latlng.lat, lng: latlng.lng };
    const viaBtn = document.getElementById("map-context-via-btn");
    if (viaBtn) {
        const showVia = Boolean(startMarker && endMarker && getActiveWaypointObjects().length < MAX_ROUTE_WAYPOINTS && activeOfficialRouteType !== "b180" && activeOfficialRouteType !== "b360");
        viaBtn.classList.toggle("hidden", !showVia);
    }
    menu.classList.remove("hidden");
    const rect = menu.getBoundingClientRect();
    const x = Math.max(8, Math.min(window.innerWidth - rect.width - 8, clientX));
    const y = Math.max(8, Math.min(window.innerHeight - rect.height - 8, clientY));
    menu.style.left = `${x}px`;
    menu.style.top = `${y}px`;
}

function onMapContextMenu(e) {
    if (e.originalEvent) e.originalEvent.preventDefault();
    if (mapNonPlanMode || homeSelectionActive || isSharedRouteViewerActive) return;
    if (document.getElementById("nav-overlay")?.classList.contains("visible")) return;
    const orig = e.originalEvent;
    const clientX = orig ? orig.clientX : e.point.x;
    const clientY = orig ? orig.clientY : e.point.y;
    showMapContextMenu(clientX, clientY, { lat: e.lngLat.lat, lng: e.lngLat.lng });
}

// Map Click Handler: Set Start / Stop / Destination or Inspect
function onMapClick(e) {
    if (Date.now() < suppressNextMapClickUntil) {
        return;
    }
    hideMapContextMenu();
    const latlng = { lat: e.lngLat.lat, lng: e.lngLat.lng };

    // Active navigation map-pick mode (add next stop by tapping map)
    if (typeof Navigation !== "undefined" && typeof Navigation.handleMapClick === "function" && Navigation.handleMapClick(latlng)) {
        return;
    }

    // Inspector is only available in the isolated debug surface.
    if (debugModeEnabled && (inspectModeActive || (e.originalEvent && e.originalEvent.shiftKey))) {
        inspectEdge(latlng);
        return;
    }

    if (homeSelectionActive) {
        setPendingHomePin(latlng);
        return;
    }

    if (routeSelectionTarget) {
        if (routeSelectionTarget === "start" || routeSelectionTarget === "end") {
            setRoutePoint(routeSelectionTarget, latlng, {
                popup: routeSelectionTarget === "start" ? "Start Point" : "Destination",
                preserveWaypoints: true
            });
            showToast(`${routeSelectionTarget === "start" ? "Start" : "Destination"} set from map.`);
        } else {
            setWaypointCoordinate(routeSelectionTarget, latlng);
            showToast("Stop set from map.");
        }
        routeSelectionTarget = null;
        return;
    }

    // Touch tap or Alt+click on a visible official bike-route vector feature opens inspection popup
    const isTouchTap = e.originalEvent && e.originalEvent.pointerType === "touch";
    const isAltInspect = e.originalEvent && e.originalEvent.altKey;
    if ((isTouchTap || isAltInspect) && map.isStyleLoaded()) {
        const bikeLayers = getInteractiveQueryLayers(OFFICIAL_BIKE_ROUTE_LAYER_IDS);
        if (bikeLayers.length > 0) {
            const box = [
                [e.point.x - 8, e.point.y - 8],
                [e.point.x + 8, e.point.y + 8]
            ];
            const hits = map.queryRenderedFeatures(box, { layers: bikeLayers });
            if (hits.length > 0) {
                showBikeRouteInspectPopup(e.lngLat, hits[0].properties);
                return;
            }
        }
    }

    if (isSharedRouteViewerActive) {
        return;
    }

    // Do not place route pins or open route-planning menus on map taps during active navigation
    if (typeof Navigation !== "undefined" && Navigation.state?.active) {
        return;
    }

    if (!startMarker) {
        setRoutePoint("start", latlng, { popup: "Start Point", preserveWaypoints: true });
        updatePlaygroundStartText("Custom Start");
    } else if (!endMarker) {
        setRoutePoint("end", latlng, { popup: "Destination", preserveWaypoints: true });
    } else {
        // Both Start & Destination are already set — show action menu instead of wiping stops!
        const orig = e.originalEvent;
        const clientX = orig ? orig.clientX : e.point.x;
        const clientY = orig ? orig.clientY : e.point.y;
        showMapContextMenu(clientX, clientY, latlng);
    }
}

function initAppNavigation() {
    const tabButtons = document.querySelectorAll(".app-tab-btn[data-app-tab]");
    tabButtons.forEach(button => {
        button.addEventListener("click", () => {
            const tab = button.dataset.appTab;
            switchAppSection(tab);
            trackUmamiEvent("tab_switch", { tab });
        });
    });
    switchAppSection("plan");
}

function switchAppSection(sectionName) {
    const target = sectionName || "plan";
    activeAppSection = target;
    document.querySelectorAll(".app-tab-btn[data-app-tab]").forEach(button => {
        button.classList.toggle("active", button.dataset.appTab === target);
    });

    document.querySelectorAll(".app-section[data-app-section]").forEach(section => {
        const shouldShow = section.dataset.appSection === target;
        section.classList.toggle("app-section-hidden", !shouldShow);
    });

    if (target === "settings" && typeof setWeightsManagerMode === "function") {
        setWeightsManagerMode("root");
    }

    if (target !== "debug" && inspectModeActive) {
        inspectModeActive = false;
        const toggleStreetInspector = document.getElementById("toggle-street-inspector");
        if (toggleStreetInspector) toggleStreetInspector.checked = false;
        clearInspectHighlight();
    }

    syncMapPresentationForSection(target);
    setTimeout(() => map?.resize(), 50);
}

function ensurePlanSurfaceVisible() {
    if (activeAppSection !== "plan" && activeAppSection !== "debug") {
        switchAppSection("plan");
        return;
    }
    if (mapNonPlanMode) {
        syncMapPresentationForSection(activeAppSection);
    }
}

function syncMapPresentationForSection(sectionName = activeAppSection) {
    const target = sectionName || activeAppSection || "plan";
    const isPlanSurface = target === "plan" || target === "debug";
    const isRouteVisibleSection = isPlanSurface || target === "routes";
    const controlPanel = document.getElementById("control-panel");
    const isPanelCollapsed = Boolean(controlPanel && controlPanel.classList.contains("collapsed"));
    const shouldHidePlanOverlays = !isRouteVisibleSection && !isPanelCollapsed && !homeSelectionActive;
    mapNonPlanMode = shouldHidePlanOverlays;
    const mapContainer = map?.getContainer?.();
    if (mapContainer) {
        mapContainer.classList.toggle("map-non-plan", shouldHidePlanOverlays);
    }
    syncPlanOverlayLayerVisibility();

    if (!isPlanSurface && activePlanMapSource === "history") {
        clearHistoryMapLayers();
        const routeInfo = document.getElementById("route-info");
        if (routeInfo) routeInfo.classList.add("hidden");
        const costContainer = document.getElementById("info-cost-container");
        if (costContainer) costContainer.style.display = "";
        const startNavBtn = document.getElementById("btn-start-nav");
        if (startNavBtn) startNavBtn.style.display = "";
        activePlanMapSource = "planner";
        updateSaveRouteButtonState();
    }
}

function formatCoordinateInput(latlng) {
    return `${latlng.lat.toFixed(6)}, ${latlng.lng.toFixed(6)}`;
}

function labelForLocation(latlng) {
    if (homeLocation) {
        const dist = getLatLngDistance(latlng.lat, latlng.lng, homeLocation.lat, homeLocation.lng);
        if (dist <= HOME_PROXIMITY_METERS) return "Home";
    }
    return formatCoordinateInput(latlng);
}

function getRouteTargetInput(target) {
    if (target === "start") return document.getElementById("route-start-input");
    if (target === "end") return document.getElementById("route-end-input");
    return document.getElementById(`route-wp-input-${target}`);
}

function getRouteTargetSuggestionsEl(target) {
    if (target === "start") return document.getElementById("route-start-suggestions");
    if (target === "end") return document.getElementById("route-end-suggestions");
    return document.getElementById(`route-wp-suggestions-${target}`);
}

function updateClearButton(target, hasValue) {
    const btn = target === "start"
        ? document.getElementById("btn-clear-start")
        : target === "end"
            ? document.getElementById("btn-clear-end")
            : document.getElementById(`btn-clear-wp-${target}`);
    if (!btn) return;
    btn.classList.toggle("hidden", !hasValue);
}

function parseCoordinateInput(value) {
    const parts = String(value || "").split(",").map(part => part.trim());
    if (parts.length !== 2) return null;
    const lat = Number(parts[0]);
    const lng = Number(parts[1]);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return null;
    return { lat, lng };
}

function updateRouteInput(target, latlng) {
    const label = labelForLocation(latlng);
    updateRouteInputValue(target, label);
}

function updateRouteInputValue(target, value) {
    const input = getRouteTargetInput(target);
    if (target !== "start" && target !== "end") {
        const wp = findWaypointById(target);
        if (wp) wp.name = value;
    }
    if (!input) return;
    input.value = value;
    updateClearButton(target, Boolean(value));
    if (isSharedRouteViewerActive) {
        renderSharedRouteStopsCard();
    }
}

function setCurrentRouteTitle(title) {
    currentRouteTitle = (title || "").trim() || "Custom Route";
    window.currentRouteTitle = currentRouteTitle;
    const titleEl = document.getElementById("route-summary-title");
    if (titleEl) titleEl.textContent = currentRouteTitle;
}

function hideAutocompleteSuggestions(target) {
    const suggestions = getRouteTargetSuggestionsEl(target);
    if (!suggestions) return;
    suggestions.innerHTML = "";
    suggestions.classList.add("hidden");
}

function setNavBtnHiddenForSearch(hidden) {
    const actionsRow = document.getElementById("route-info-actions");
    if (actionsRow) {
        actionsRow.classList.toggle("nav-btn-search-hidden", hidden);
    }
    const navBtn = document.getElementById("btn-start-nav");
    if (!navBtn) return;
    navBtn.classList.toggle("nav-btn-search-hidden", hidden);
}

function renderAutocompleteSuggestions(target, places, query = "") {
    const suggestions = getRouteTargetSuggestionsEl(target);
    if (!suggestions) return;

    setNavBtnHiddenForSearch(true);
    suggestions.innerHTML = "";
    if (!places.length) {
        const empty = document.createElement("div");
        empty.className = "route-place-empty";
        empty.setAttribute("role", "status");
        empty.textContent = query ? `0 results found for "${query}"` : "0 results found";
        suggestions.appendChild(empty);
        suggestions.classList.remove("hidden");
        return;
    }

    const analyticsTarget = (target === "start" || target === "end") ? target : "waypoint";
    places.forEach(place => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "route-place-suggestion";
        button.setAttribute("role", "option");
        const name = document.createElement("span");
        name.className = "route-place-name";
        name.textContent = place.name;
        const meta = document.createElement("span");
        meta.className = "route-place-meta";
        const rawType = String(place.type || "place")
            .replace(/_/g, " ")
            .replace(/\b\w/g, c => c.toUpperCase());
        meta.textContent = place.subtitle || (place.city ? `${rawType} · ${place.city}` : rawType);
        button.append(name, meta);
        button.addEventListener("mousedown", (event) => {
            event.preventDefault();
            sendAnalyticsEvent("/api/analytics/place-search", {
                query,
                target: analyticsTarget,
                selected_place: {
                    id: place.id,
                    name: place.name
                },
                metadata: {
                    event: "place_selected",
                    place_type: place.type,
                    source: place.source
                }
            });
            if (target === "start" || target === "end") {
                setRoutePoint(target, [Number(place.lat), Number(place.lng)], {
                    popup: place.name,
                    label: place.name,
                    routeTitle: target === "end" ? place.name : undefined,
                    preserveWaypoints: true
                });
            } else {
                setWaypointCoordinate(target, { lat: Number(place.lat), lng: Number(place.lng) }, {
                    label: place.name
                });
            }
            hideAutocompleteSuggestions(target);
            setNavBtnHiddenForSearch(false);
        });
        suggestions.appendChild(button);
    });

    suggestions.classList.remove("hidden");
}

async function fetchAutocompleteSuggestions(target, query) {
    if (autocompleteAbortControllers[target]) {
        autocompleteAbortControllers[target].abort();
    }
    const controller = new AbortController();
    autocompleteAbortControllers[target] = controller;

    try {
        const analyticsTarget = (target === "start" || target === "end") ? target : "waypoint";
        const params = new URLSearchParams({
            q: query,
            limit: "8",
            target: analyticsTarget,
            source: "web",
        });
        if (typeof map !== "undefined" && map && typeof map.getCenter === "function") {
            const center = map.getCenter();
            if (center && Number.isFinite(center.lat) && Number.isFinite(center.lng)) {
                params.set("lat", center.lat.toFixed(5));
                params.set("lng", center.lng.toFixed(5));
            }
        }
        if (activeRegionId) {
            params.set("region", activeRegionId);
        }
        const response = await fetch(`${API_BASE}/api/autocomplete?${params.toString()}`, {
            signal: controller.signal,
            headers: {
                "X-Client-Source": "web",
                "X-Client-Session-Id": analyticsSessionId
            }
        });
        if (!response.ok) {
            hideAutocompleteSuggestions(target);
            return;
        }
        const places = await response.json();
        renderAutocompleteSuggestions(target, Array.isArray(places) ? places : [], query);
    } catch (error) {
        if (error.name !== "AbortError") {
            console.warn("[Autocomplete] Failed to fetch suggestions:", error);
        }
    }
}

function handleAutocompleteInput(target, value) {
    clearTimeout(autocompleteTimers[target]);

    const query = String(value || "").trim();
    if (query.length < 2 || parseCoordinateInput(query)) {
        hideAutocompleteSuggestions(target);
        return;
    }

    autocompleteTimers[target] = setTimeout(() => {
        fetchAutocompleteSuggestions(target, query);
    }, 220);
}

let nearestPlaceDebounceTimers = {};
let nearestPlaceAbortControllers = {};

async function fetchNearestPlaceImmediately(target, latlng) {
    clearTimeout(nearestPlaceDebounceTimers[target]);
    if (nearestPlaceAbortControllers[target]) {
        nearestPlaceAbortControllers[target].abort();
    }
    const controller = new AbortController();
    nearestPlaceAbortControllers[target] = controller;

    try {
        const response = await fetch(`${API_BASE}/api/nearest-place?lat=${latlng.lat}&lng=${latlng.lng}`, {
            signal: controller.signal,
            headers: {
                "X-Client-Source": "web",
                "X-Client-Session-Id": analyticsSessionId
            }
        });
        if (!response.ok) return;
        const data = await response.json();
        if (data.display_name) {
            updateRouteInputValue(target, data.display_name);
            if (target === "start") {
                updatePlaygroundStartText(data.place ? data.place.name : "Custom Start");
            } else if (target === "end") {
                setCurrentRouteTitle(data.place ? data.place.name : "Custom Route");
            } else {
                renderWaypointRows();
                syncWaypointMarkers();
            }
        }
    } catch (error) {
        if (error.name !== "AbortError") {
            console.warn("[Geocode] Failed to fetch nearest place:", error);
        }
    }
}

function fetchNearestPlaceDebounced(target, latlng) {
    clearTimeout(nearestPlaceDebounceTimers[target]);
    
    // While dragging/moving, temporarily show the coordinate representation
    updateRouteInputValue(target, labelForLocation(latlng));
    
    nearestPlaceDebounceTimers[target] = setTimeout(() => {
        fetchNearestPlaceImmediately(target, latlng);
    }, 300);
}

function setupMarkerEvents(target, marker) {
    marker.on("drag", () => {
        const ll = getMarkerLatLng(marker);
        fetchNearestPlaceDebounced(target, ll);
        if (startMarker && endMarker) {
            triggerLiveDragRoutePreview(
                target === "start" ? ll : getMarkerLatLng(startMarker),
                target === "end" ? ll : getMarkerLatLng(endMarker),
                getActiveCanonicalWaypoints()
            );
        }
    });
    
    marker.on("dragend", () => {
        cancelLiveDragPreview();
        document.querySelectorAll(".preset-item.active").forEach(preset => preset.classList.remove("active"));
        if (activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360") {
            clearWaypoints();
        }
        lockWeights(false);
        activeSavedRouteId = null;
        activeOfficialRouteType = null;
        clearSharedRouteViewState();
        if (target === "end") {
            setCurrentRouteTitle();
        }
        fetchNearestPlaceImmediately(target, getMarkerLatLng(marker));
        syncAutoRegion({ force: true, preferTarget: target, explicitCoords: getMarkerLatLng(marker), preserveCamera: true });
        updateSaveRouteButtonState();
        calculateRoute({ skipFitBounds: true });
    });
}

function createPinMarker(latlngLike, options = {}) {
    const ll = toLatLng(latlngLike);
    const element = options.icon || createCustomIcon(options.color || "red");
    const marker = new maplibregl.Marker({
        element,
        anchor: "bottom",
        draggable: Boolean(options.draggable)
    }).setLngLat([ll.lng, ll.lat]);

    if (options.popupHtml) {
        const popup = new maplibregl.Popup({ offset: 36 }).setHTML(options.popupHtml);
        marker.setPopup(popup);
    }
    marker.addTo(map);
    if (options.openPopup && marker.getPopup()) {
        marker.togglePopup();
    }
    return marker;
}

function setRoutePoint(target, latlngLike, options = {}) {
    if (!options.preserveSection) {
        ensurePlanSurfaceVisible();
    }
    if (activePlanMapSource === "history") {
        clearHistoryMapLayers();
    }
    activePlanMapSource = "planner";
    document.querySelectorAll(".preset-item.active").forEach(preset => preset.classList.remove("active"));
    const shouldClearWaypoints = options.preserveWaypoints === false
        || (options.preserveWaypoints === undefined && (activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360"));
    if (shouldClearWaypoints) {
        clearWaypoints();
    }
    lockWeights(false);

    const latlng = toLatLng(latlngLike);
    const isStart = target === "start";
    const popupTitle = options.popup || (isStart ? "Start Point" : "Destination");
    const marker = createPinMarker(latlng, {
        draggable: true,
        icon: options.icon || createCustomIcon(isStart ? "green" : "red"),
        popupHtml: `<strong>${escapeHtml(popupTitle)}</strong><br>Drag to move`,
        openPopup: options.openPopup !== false
    });
    setupMarkerEvents(target, marker);

    if (isStart) {
        removeMapMarker(startMarker);
        startMarker = marker;
        updatePlaygroundStartText(options.startLabel || "Custom Start");
    } else {
        removeMapMarker(endMarker);
        endMarker = marker;
        setCurrentRouteTitle(options.routeTitle || options.label);
    }

    if (options.label) {
        updateRouteInputValue(target, options.label);
    } else {
        updateRouteInputValue(target, labelForLocation(latlng));
        fetchNearestPlaceImmediately(target, latlng);
    }
    activeSavedRouteId = null;
    activeOfficialRouteType = null;
    clearSharedRouteViewState();
    if (!options.skipAutoRegion) {
        syncAutoRegion({ force: true, preferTarget: target, explicitCoords: latlng, preserveCamera: true });
    }
    updateRoutePlannerToolbarState();
    updateSaveRouteButtonState();
    if (startMarker && endMarker && !options.skipCalculate) {
        calculateRoute();
    }
}

// --- Canonical Waypoints Management (Google Maps-style Stops & Via Shaping) ---

function createCanonicalWaypoint(raw) {
    if (!raw || typeof raw !== "object") return null;
    const lat = raw.lat === null || raw.lat === undefined ? null : Number(raw.lat);
    const lon = raw.lon === null || raw.lon === undefined ? null : Number(raw.lon);
    const hasCoords = lat !== null && lon !== null && Number.isFinite(lat) && Number.isFinite(lon);
    const kind = raw.kind === "via" ? "via" : "stop";
    const name = typeof raw.name === "string" ? raw.name.trim().slice(0, 200) : "";
    return {
        id: raw.id || `wp_${waypointIdSeq++}`,
        lat: hasCoords ? lat : null,
        lon: hasCoords ? lon : null,
        name,
        kind,
        marker: null
    };
}

function findWaypointById(id) {
    return currentWaypoints.find(wp => wp.id === id) || null;
}

function getActiveWaypointObjects() {
    return currentWaypoints.filter(wp => Number.isFinite(wp.lat) && Number.isFinite(wp.lon));
}

function getActiveCanonicalWaypoints() {
    return getActiveWaypointObjects().map(wp => ({
        lat: Number(wp.lat),
        lon: Number(wp.lon),
        name: String(wp.name || "").trim(),
        kind: wp.kind === "via" ? "via" : "stop"
    }));
}

function detachOfficialAndSavedState() {
    document.querySelectorAll(".preset-item.active").forEach(preset => preset.classList.remove("active"));
    lockWeights(false);
    activeSavedRouteId = null;
    activeOfficialRouteType = null;
    clearSharedRouteViewState();
}

function clearViaWaypoints() {
    let removed = false;
    currentWaypoints = currentWaypoints.filter(wp => {
        if (wp.kind === "via") {
            removed = true;
            return false;
        }
        return true;
    });
    if (removed) {
        syncWaypointMarkers();
        renderWaypointRows();
    }
    return removed;
}

function updateRoutePlannerToolbarState() {
    const addBtn = document.getElementById("btn-add-stop");
    const badge = document.getElementById("waypoint-count-badge");
    const reverseBtn = document.getElementById("btn-reverse-route");
    const loopBtn = document.getElementById("btn-loop-route");

    const totalCount = currentWaypoints.length;
    if (addBtn) {
        addBtn.disabled = totalCount >= MAX_ROUTE_WAYPOINTS;
    }
    if (badge) {
        if (totalCount > 0) {
            badge.textContent = `${totalCount}/${MAX_ROUTE_WAYPOINTS}`;
            badge.classList.remove("hidden");
        } else {
            badge.classList.add("hidden");
        }
    }
    if (reverseBtn) {
        reverseBtn.disabled = !(startMarker && endMarker);
    }
    if (loopBtn) {
        let canLoop = false;
        if (startMarker && endMarker && totalCount < MAX_ROUTE_WAYPOINTS) {
            const s = getMarkerLatLng(startMarker);
            const e = getMarkerLatLng(endMarker);
            canLoop = getLatLngDistance(s.lat, s.lng, e.lat, e.lng) > 50;
        }
        loopBtn.disabled = !canLoop;
    }
}

function addEmptyStopBeforeDestination() {
    if (currentWaypoints.length >= MAX_ROUTE_WAYPOINTS) {
        showToast(`Maximum of ${MAX_ROUTE_WAYPOINTS} waypoints reached.`);
        return null;
    }
    if (activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360") {
        detachOfficialAndSavedState();
    }
    const wp = createCanonicalWaypoint({ lat: null, lon: null, name: "", kind: "stop" });
    currentWaypoints.push(wp);
    renderWaypointRows();
    updateRoutePlannerToolbarState();
    const input = getRouteTargetInput(wp.id);
    if (input) input.focus();
    return wp;
}

function addStopAtCoordinate(latlngLike, options = {}) {
    if (currentWaypoints.length >= MAX_ROUTE_WAYPOINTS) {
        showToast(`Maximum of ${MAX_ROUTE_WAYPOINTS} waypoints reached.`);
        return null;
    }
    const ll = toLatLng(latlngLike);
    detachOfficialAndSavedState();
    const wp = createCanonicalWaypoint({
        lat: ll.lat,
        lon: ll.lng,
        name: options.label || labelForLocation(ll),
        kind: options.kind === "via" ? "via" : "stop"
    });
    if (typeof options.insertIndex === "number" && options.insertIndex >= 0 && options.insertIndex <= currentWaypoints.length) {
        currentWaypoints.splice(options.insertIndex, 0, wp);
    } else {
        // Default: insert before final destination, after all previous waypoints
        currentWaypoints.push(wp);
    }
    renderWaypointRows();
    syncWaypointMarkers();
    syncAutoRegion({ force: true, preferTarget: "waypoint", explicitCoords: ll, preserveCamera: true });
    updateRoutePlannerToolbarState();
    updateSaveRouteButtonState();
    if (!options.label && wp.kind === "stop") {
        fetchNearestPlaceImmediately(wp.id, ll);
    }
    if (startMarker && endMarker && !options.skipCalculate) {
        calculateRoute({ skipFitBounds: Boolean(options.skipFitBounds) });
    }
    return wp;
}

function setWaypointCoordinate(waypointId, latlngLike, options = {}) {
    const wp = findWaypointById(waypointId);
    if (!wp) return;
    const ll = toLatLng(latlngLike);
    detachOfficialAndSavedState();
    wp.lat = ll.lat;
    wp.lon = ll.lng;
    if (options.label) {
        wp.name = options.label;
    } else {
        wp.name = labelForLocation(ll);
        if (wp.kind === "stop") {
            fetchNearestPlaceImmediately(wp.id, ll);
        }
    }
    renderWaypointRows();
    syncWaypointMarkers();
    syncAutoRegion({ force: true, preferTarget: "waypoint", explicitCoords: ll, preserveCamera: true });
    updateRoutePlannerToolbarState();
    updateSaveRouteButtonState();
    if (startMarker && endMarker && !options.skipCalculate) {
        calculateRoute({ skipFitBounds: Boolean(options.skipFitBounds) });
    }
}

function removeWaypointById(waypointId, options = {}) {
    const idx = currentWaypoints.findIndex(wp => wp.id === waypointId);
    if (idx === -1) return;
    detachOfficialAndSavedState();
    currentWaypoints.splice(idx, 1);
    renderWaypointRows();
    syncWaypointMarkers();
    syncAutoRegion({ preserveCamera: true });
    updateRoutePlannerToolbarState();
    updateSaveRouteButtonState();
    if (startMarker && endMarker && !options.skipCalculate) {
        calculateRoute({ skipFitBounds: Boolean(options.skipFitBounds) });
    }
}

function toggleWaypointKind(waypointId) {
    const wp = findWaypointById(waypointId);
    if (!wp) return;
    detachOfficialAndSavedState();
    wp.kind = wp.kind === "via" ? "stop" : "via";
    if (wp.kind === "stop" && !wp.name && Number.isFinite(wp.lat) && Number.isFinite(wp.lon)) {
        wp.name = labelForLocation({ lat: wp.lat, lng: wp.lon });
        fetchNearestPlaceImmediately(wp.id, { lat: wp.lat, lng: wp.lon });
    }
    renderWaypointRows();
    syncWaypointMarkers();
    updateSaveRouteButtonState();
    if (window.lastRouteSegments && window.lastRouteSegments.length > 0) {
        renderLegsSummary(lastRouteLegs, getActiveWaypointObjects());
        renderTurnByTurn(null, window.lastRouteSegments, lastRouteLegs, getActiveWaypointObjects());
    }
}

function activeLegIndexToWaypointInsertIndex(legIndex) {
    // Map a leg index (between resolved points: Start -> active[0] -> ... -> active[k-1] -> End)
    // into the insertion position inside currentWaypoints.
    const active = getActiveWaypointObjects();
    if (legIndex <= 0) return 0;
    if (legIndex >= active.length) return currentWaypoints.length;
    const targetActive = active[legIndex];
    const realIdx = currentWaypoints.findIndex(wp => wp.id === targetActive.id);
    return realIdx === -1 ? currentWaypoints.length : realIdx;
}

function findClosestLegIndexForLatLng(latlng) {
    const segs = window.lastRouteSegments;
    if (!Array.isArray(segs) || segs.length === 0) return getActiveWaypointObjects().length;
    let bestLeg = 0;
    let bestDistSq = Infinity;
    for (const seg of segs) {
        if (!Array.isArray(seg.coords) || seg.coords.length < 2) continue;
        const legIdx = Number.isFinite(Number(seg.leg_index)) ? Number(seg.leg_index) : 0;
        for (const pt of seg.coords) {
            const dSq = (pt[0] - latlng.lat) ** 2 + (pt[1] - latlng.lng) ** 2;
            if (dSq < bestDistSq) {
                bestDistSq = dSq;
                bestLeg = legIdx;
            }
        }
    }
    return bestLeg;
}

function reverseCurrentRoute() {
    if (!startMarker || !endMarker) return;
    detachOfficialAndSavedState();
    const startLL = getMarkerLatLng(startMarker);
    const endLL = getMarkerLatLng(endMarker);
    const startLabel = (document.getElementById("route-start-input")?.value || "").trim();
    const endLabel = (document.getElementById("route-end-input")?.value || "").trim();

    // Clear via shaping points on route reversal/reordering like Google Maps
    currentWaypoints = currentWaypoints.filter(wp => wp.kind !== "via").reverse();

    setRoutePoint("start", endLL, {
        label: endLabel || labelForLocation(endLL),
        popup: endLabel || "Start Point",
        openPopup: false,
        preserveWaypoints: true,
        skipCalculate: true
    });
    setRoutePoint("end", startLL, {
        label: startLabel || labelForLocation(startLL),
        popup: startLabel || "Destination",
        openPopup: false,
        preserveWaypoints: true,
        skipCalculate: true
    });
    renderWaypointRows();
    syncWaypointMarkers();
    updateRoutePlannerToolbarState();
    calculateRoute();
}

function makeLoopFromCurrentRoute() {
    if (!startMarker || !endMarker) return;
    if (currentWaypoints.length >= MAX_ROUTE_WAYPOINTS) {
        showToast(`Maximum of ${MAX_ROUTE_WAYPOINTS} waypoints reached.`);
        return;
    }
    const startLL = getMarkerLatLng(startMarker);
    const endLL = getMarkerLatLng(endMarker);
    if (getLatLngDistance(startLL.lat, startLL.lng, endLL.lat, endLL.lng) <= 50) {
        showToast("Route already loops back to start.");
        return;
    }
    const startLabel = (document.getElementById("route-start-input")?.value || "").trim() || labelForLocation(startLL);
    const endLabel = (document.getElementById("route-end-input")?.value || "").trim() || labelForLocation(endLL);

    detachOfficialAndSavedState();
    currentWaypoints.push(createCanonicalWaypoint({
        lat: endLL.lat,
        lon: endLL.lng,
        name: endLabel,
        kind: "stop"
    }));
    setRoutePoint("end", startLL, {
        label: startLabel,
        popup: startLabel,
        routeTitle: `${endLabel} Loop`,
        openPopup: false,
        preserveWaypoints: true,
        skipCalculate: true
    });
    renderWaypointRows();
    syncWaypointMarkers();
    updateRoutePlannerToolbarState();
    calculateRoute();
}

function createWaypointMarkerElement(stopNumber, wp) {
    const el = document.createElement("div");
    if (wp.kind === "via") {
        el.className = "waypoint-via-marker";
        el.title = wp.name ? `Via ${wp.name} (drag to adjust)` : "Route shaping point (drag to adjust)";
    } else {
        el.className = "waypoint-stop-marker";
        el.textContent = String(stopNumber);
        el.title = wp.name ? `Stop ${stopNumber}: ${wp.name}` : `Stop ${stopNumber}`;
    }
    return el;
}

function buildWaypointPopupContent(wp, stopNumber) {
    const wrap = document.createElement("div");
    const title = wp.kind === "via"
        ? (wp.name ? `Via ${wp.name}` : "Route shaping point")
        : `Stop ${stopNumber}${wp.name ? `: ${wp.name}` : ""}`;
    wrap.innerHTML = `
        <div><strong>${escapeHtml(title)}</strong></div>
        <div style="font-size:11px;color:#94a3b8;margin-top:2px;">Drag marker to move</div>
        <div class="waypoint-popup-actions">
            <button type="button" class="waypoint-popup-btn" data-wp-action="toggle-kind">
                ${wp.kind === "via" ? "Make named stop" : "Make via point"}
            </button>
            <button type="button" class="waypoint-popup-btn danger" data-wp-action="remove">Remove</button>
        </div>
    `;
    wrap.querySelector('[data-wp-action="toggle-kind"]')?.addEventListener("click", (ev) => {
        ev.stopPropagation();
        activeWaypointPopup?.remove();
        toggleWaypointKind(wp.id);
    });
    wrap.querySelector('[data-wp-action="remove"]')?.addEventListener("click", (ev) => {
        ev.stopPropagation();
        activeWaypointPopup?.remove();
        removeWaypointById(wp.id, { skipFitBounds: true });
    });
    return wrap;
}

function syncWaypointMarkers() {
    waypointMarkers.forEach(marker => removeMapMarker(marker));
    waypointMarkers = [];
    if (activeWaypointPopup) {
        activeWaypointPopup.remove();
        activeWaypointPopup = null;
    }
    updateDynamicOverlaySource("waypoints", "waypoints-source", EMPTY_FEATURE_COLLECTION);

    if (!map) return;
    let stopCounter = 0;
    const isLockedOfficial = activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360";
    const isWaypointEditable = !isLockedOfficial && !isSharedRouteViewerActive;

    currentWaypoints.forEach(wp => {
        wp.marker = null;
        if (!Number.isFinite(wp.lat) || !Number.isFinite(wp.lon)) return;
        const stopNumber = wp.kind === "stop" ? ++stopCounter : null;
        const el = createWaypointMarkerElement(stopNumber, wp);
        const marker = new maplibregl.Marker({
            element: el,
            anchor: "center",
            draggable: isWaypointEditable
        }).setLngLat([wp.lon, wp.lat]).addTo(map);

        if (mapNonPlanMode) {
            el.style.display = "none";
        }

        let dragged = false;
        marker.on("dragstart", () => {
            dragged = true;
            if (activeWaypointPopup) {
                activeWaypointPopup.remove();
                activeWaypointPopup = null;
            }
        });
        marker.on("drag", () => {
            const ll = getMarkerLatLng(marker);
            wp.lat = ll.lat;
            wp.lon = ll.lng;
            if (wp.kind === "stop") {
                fetchNearestPlaceDebounced(wp.id, ll);
            }
            if (startMarker && endMarker) {
                triggerLiveDragRoutePreview(
                    getMarkerLatLng(startMarker),
                    getMarkerLatLng(endMarker),
                    getActiveCanonicalWaypoints()
                );
            }
        });
        marker.on("dragend", () => {
            cancelLiveDragPreview();
            const ll = getMarkerLatLng(marker);
            wp.lat = ll.lat;
            wp.lon = ll.lng;
            detachOfficialAndSavedState();
            syncAutoRegion({ force: true, preferTarget: "waypoint", explicitCoords: ll, preserveCamera: true });
            if (wp.kind === "stop") {
                fetchNearestPlaceImmediately(wp.id, ll);
            }
            updateSaveRouteButtonState();
            calculateRoute({ skipFitBounds: true });
            setTimeout(() => { dragged = false; }, 50);
        });

        el.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (dragged || isLockedOfficial || isSharedRouteViewerActive) return;
            if (activeWaypointPopup) {
                activeWaypointPopup.remove();
                activeWaypointPopup = null;
            }
            activeWaypointPopup = new maplibregl.Popup({ offset: 14, closeOnClick: true })
                .setLngLat([wp.lon, wp.lat])
                .setDOMContent(buildWaypointPopupContent(wp, stopNumber))
                .addTo(map);
        });

        wp.marker = marker;
        waypointMarkers.push(marker);
    });
}

function renderWaypointRows() {
    const container = document.getElementById("route-waypoints-container");
    if (!container) return;

    const activeEl = document.activeElement;
    const focusedWpId = activeEl?.dataset?.waypointInputId || null;
    const selStart = activeEl?.selectionStart ?? null;
    const selEnd = activeEl?.selectionEnd ?? null;

    container.innerHTML = "";
    let stopNumber = 0;

    currentWaypoints.forEach(wp => {
        if (wp.kind === "via") {
            const chipRow = document.createElement("div");
            chipRow.className = "route-via-chip-row";
            chipRow.dataset.waypointId = wp.id;

            const label = document.createElement("span");
            label.className = "route-via-chip-label";
            const viaText = wp.name
                ? `Via ${wp.name}`
                : (Number.isFinite(wp.lat) && Number.isFinite(wp.lon)
                    ? `Route tweak (${wp.lat.toFixed(4)}, ${wp.lon.toFixed(4)})`
                    : "Route tweak");
            label.innerHTML = `<i class="fa-regular fa-circle-dot"></i> ${escapeHtml(viaText)}`;

            const actions = document.createElement("div");
            actions.className = "route-via-chip-actions";

            const promoteBtn = document.createElement("button");
            promoteBtn.type = "button";
            promoteBtn.className = "route-via-chip-btn";
            promoteBtn.textContent = "Make stop";
            promoteBtn.addEventListener("click", () => toggleWaypointKind(wp.id));

            const delBtn = document.createElement("button");
            delBtn.type = "button";
            delBtn.className = "route-via-chip-btn danger";
            delBtn.title = "Remove route shaping point";
            delBtn.innerHTML = '<i class="fa-solid fa-xmark"></i>';
            delBtn.addEventListener("click", () => removeWaypointById(wp.id, { skipFitBounds: true }));

            actions.append(promoteBtn, delBtn);
            chipRow.append(label, actions);
            container.appendChild(chipRow);
            return;
        }

        stopNumber += 1;
        const row = document.createElement("div");
        row.className = "route-planner-row route-waypoint-row";
        row.dataset.stopRole = "waypoint";
        row.dataset.waypointId = wp.id;

        const handle = document.createElement("button");
        handle.type = "button";
        handle.className = "route-drag-handle";
        handle.dataset.dragRole = "waypoint";
        handle.dataset.waypointId = wp.id;
        handle.title = "Drag to reorder";
        handle.setAttribute("aria-label", `Reorder stop ${stopNumber}`);
        handle.innerHTML = '<i class="fa-solid fa-grip-vertical"></i>';

        const badge = document.createElement("span");
        badge.className = "route-stop-badge";
        badge.textContent = String(stopNumber);

        const input = document.createElement("input");
        input.type = "text";
        input.id = `route-wp-input-${wp.id}`;
        input.className = "route-coordinate-input";
        input.dataset.waypointInputId = wp.id;
        input.placeholder = `Stop ${stopNumber}`;
        input.value = wp.name || "";

        const clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.id = `btn-clear-wp-${wp.id}`;
        clearBtn.className = `route-input-clear${wp.name ? "" : " hidden"}`;
        clearBtn.title = "Clear stop text";
        clearBtn.innerHTML = '<i class="fa-solid fa-xmark"></i>';

        const actions = document.createElement("div");
        actions.className = "route-waypoint-actions";

        const pgBtn = document.createElement("button");
        pgBtn.type = "button";
        pgBtn.className = "route-planner-action";
        pgBtn.title = "Choose a playground stop";
        pgBtn.innerHTML = '<i class="fa-solid fa-child-reaching"></i>';

        const pinBtn = document.createElement("button");
        pinBtn.type = "button";
        pinBtn.className = "route-planner-action";
        pinBtn.title = "Drop stop pin on map";
        pinBtn.innerHTML = '<i class="fa-solid fa-map-pin"></i>';

        const removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "route-planner-action danger";
        removeBtn.title = `Remove stop ${stopNumber}`;
        removeBtn.innerHTML = '<i class="fa-solid fa-trash-can"></i>';

        const suggestions = document.createElement("div");
        suggestions.id = `route-wp-suggestions-${wp.id}`;
        suggestions.className = "route-place-suggestions hidden";
        suggestions.setAttribute("role", "listbox");
        suggestions.setAttribute("aria-label", `Stop ${stopNumber} suggestions`);

        input.addEventListener("focus", () => setNavBtnHiddenForSearch(true));
        input.addEventListener("input", () => {
            wp.name = input.value;
            updateClearButton(wp.id, Boolean(input.value));
            handleAutocompleteInput(wp.id, input.value);
        });
        input.addEventListener("blur", () => {
            setTimeout(() => {
                hideAutocompleteSuggestions(wp.id);
                setNavBtnHiddenForSearch(false);
            }, 140);
        });
        input.addEventListener("change", () => {
            const parsed = parseCoordinateInput(input.value);
            if (parsed) {
                setWaypointCoordinate(wp.id, parsed);
            }
        });

        clearBtn.addEventListener("click", () => {
            wp.lat = null;
            wp.lon = null;
            wp.name = "";
            input.value = "";
            updateClearButton(wp.id, false);
            hideAutocompleteSuggestions(wp.id);
            syncWaypointMarkers();
            if (startMarker && endMarker) {
                calculateRoute({ skipFitBounds: true });
            }
            input.focus();
        });

        pgBtn.addEventListener("click", async () => {
            await loadPlaygrounds();
            input.focus();
            renderAutocompleteSuggestions(wp.id, playgroundPlaces, "playgrounds");
        });

        pinBtn.addEventListener("click", () => {
            routeSelectionTarget = wp.id;
            stopHomeSelectionMode(false);
            showToast(`Click the map to place Stop ${stopNumber}.`);
        });

        removeBtn.addEventListener("click", () => {
            removeWaypointById(wp.id, { skipFitBounds: true });
        });

        actions.append(pgBtn, pinBtn, removeBtn);
        row.append(handle, badge, input, clearBtn, actions, suggestions);
        container.appendChild(row);
    });

    if (focusedWpId) {
        const restored = getRouteTargetInput(focusedWpId);
        if (restored) {
            restored.focus();
            if (selStart !== null && selEnd !== null) {
                try { restored.setSelectionRange(selStart, selEnd); } catch (_) {}
            }
        }
    }
    updateRoutePlannerToolbarState();
}

// --- Live Throttled Drag Rerouting (Pins & Route-Line Drag-to-Shape) ---

function cancelLiveDragPreview() {
    clearTimeout(liveDragThrottleTimer);
    liveDragThrottleTimer = null;
    if (liveDragAbortController) {
        liveDragAbortController.abort();
        liveDragAbortController = null;
    }
    updateDynamicOverlaySource("routeDragPreview", "route-drag-preview", EMPTY_FEATURE_COLLECTION);
}

function triggerLiveDragRoutePreview(startLL, endLL, waypointsPayload) {
    if (!startLL || !endLL) return;
    const now = Date.now();
    const waitMs = Math.max(0, 240 - (now - lastLiveDragRequestAt));
    clearTimeout(liveDragThrottleTimer);
    liveDragThrottleTimer = setTimeout(async () => {
        lastLiveDragRequestAt = Date.now();
        if (liveDragAbortController) {
            liveDragAbortController.abort();
        }
        const controller = new AbortController();
        liveDragAbortController = controller;
        const weights = activeSharedWeightsOverride || getWeightsFromSliders();
        try {
            const resp = await fetch(`${API_BASE}/api/route`, {
                method: "POST",
                signal: controller.signal,
                headers: {
                    "Content-Type": "application/json",
                    "X-Client-Source": "web",
                    "X-Client-Session-Id": analyticsSessionId
                },
                body: JSON.stringify({
                    start_lat: startLL.lat,
                    start_lon: startLL.lng,
                    end_lat: endLL.lat,
                    end_lon: endLL.lng,
                    waypoints: waypointsPayload,
                    weights,
                    offsets: activeSharedOffsetsOverride || getRouteOffsetsFromEditor(),
                    region: activeRegionId
                })
            });
            if (!resp.ok || controller.signal.aborted) return;
            const data = await resp.json();
            if (controller.signal.aborted || data.error || !Array.isArray(data.segments) || data.segments.length === 0) return;
            drawRoute(data.segments, { skipFitBounds: true });
            updateDynamicOverlaySource("routeDragPreview", "route-drag-preview", EMPTY_FEATURE_COLLECTION);
        } catch (err) {
            if (err?.name !== "AbortError") {
                console.warn("[LiveDragRoute] Preview failed:", err);
            }
        }
    }, waitMs);
}

function getLegAnchorLatLngs(legIndex) {
    const activeWps = getActiveWaypointObjects();
    const startLL = startMarker ? getMarkerLatLng(startMarker) : null;
    const endLL = endMarker ? getMarkerLatLng(endMarker) : null;
    if (!startLL || !endLL) return null;
    const points = [
        startLL,
        ...activeWps.map(wp => ({ lat: wp.lat, lng: wp.lon })),
        endLL
    ];
    const fromIdx = Math.max(0, Math.min(points.length - 2, legIndex));
    return {
        from: points[fromIdx],
        to: points[fromIdx + 1]
    };
}

function onRouteLineMapMouseDown(e) {
    const orig = e?.originalEvent;
    if (!orig || orig.button !== 0) return;
    if (orig.shiftKey || orig.ctrlKey || orig.metaKey || orig.altKey) return;
    if (routeLineDragState || mapNonPlanMode || !canShapeCurrentRouteOnMap()) return;
    const canvas = map?.getCanvas?.();
    if (canvas && orig.target !== canvas) return;

    let dragTarget = null;
    const directHit = queryHoveredRouteDragTarget(e.point, e.lngLat, 8);
    if (directHit) {
        dragTarget = { legIndex: directHit.legIndex, lngLat: directHit.snapped };
    } else if (hoveredRouteDragContext && e.point && map?.project) {
        const handlePx = map.project([hoveredRouteDragContext.lngLat.lng, hoveredRouteDragContext.lngLat.lat]);
        if (Math.hypot(e.point.x - handlePx.x, e.point.y - handlePx.y) <= 14) {
            dragTarget = hoveredRouteDragContext;
        }
    }
    if (!dragTarget) return;

    const legIndex = dragTarget.legIndex;
    const anchors = getLegAnchorLatLngs(legIndex);
    if (!anchors) return;

    // Prevent MapLibre's DragPanHandler from claiming this mousedown
    e.preventDefault();
    orig.preventDefault();
    showRouteDragHandle(dragTarget.lngLat, legIndex);

    map.dragPan.disable();
    if (canvas) {
        canvas.style.cursor = "grabbing";
    }
    if (activeHoverPopup) {
        activeHoverPopup.remove();
        activeHoverPopup = null;
    }

    const handleEl = routeDragHandleMarker?.getElement?.();
    if (handleEl) handleEl.classList.add("dragging");

    routeLineDragState = {
        legIndex,
        anchors,
        startScreenX: orig.clientX,
        startScreenY: orig.clientY,
        currentLatLng: { ...dragTarget.lngLat },
        hasMoved: false,
        originalSegments: Array.isArray(window.lastRouteSegments) ? [...window.lastRouteSegments] : []
    };

    const onWindowMouseMove = (moveEv) => {
        if (!routeLineDragState) return;
        if (moveEv.isTrusted && typeof moveEv.buttons === "number" && (moveEv.buttons & 1) === 0) {
            cleanupDrag(true);
            return;
        }
        const distPx = Math.hypot(
            moveEv.clientX - routeLineDragState.startScreenX,
            moveEv.clientY - routeLineDragState.startScreenY
        );
        if (distPx > 5) {
            routeLineDragState.hasMoved = true;
        }
        if (!routeLineDragState.hasMoved) return;

        const rect = map.getCanvas().getBoundingClientRect();
        const lngLat = map.unproject([moveEv.clientX - rect.left, moveEv.clientY - rect.top]);
        routeLineDragState.currentLatLng = { lat: lngLat.lat, lng: lngLat.lng };
        routeDragHandleMarker?.setLngLat([lngLat.lng, lngLat.lat]);

        // Instant dashed fallback line while throttled Rust route computes
        const { from, to } = routeLineDragState.anchors;
        updateDynamicOverlaySource("routeDragPreview", "route-drag-preview", {
            type: "FeatureCollection",
            features: [{
                type: "Feature",
                geometry: {
                    type: "LineString",
                    coordinates: [
                        [from.lng, from.lat],
                        [lngLat.lng, lngLat.lat],
                        [to.lng, to.lat]
                    ]
                },
                properties: {}
            }]
        });

        // Live throttled reroute with temporary via point inserted at legIndex
        const previewWps = getActiveCanonicalWaypoints();
        previewWps.splice(routeLineDragState.legIndex, 0, {
            lat: lngLat.lat,
            lon: lngLat.lng,
            name: "",
            kind: "via"
        });
        triggerLiveDragRoutePreview(getMarkerLatLng(startMarker), getMarkerLatLng(endMarker), previewWps);
    };

    const cleanupDrag = (commit) => {
        window.removeEventListener("mousemove", onWindowMouseMove);
        window.removeEventListener("mouseup", onWindowMouseUp);
        window.removeEventListener("keydown", onKeyDown);
        window.removeEventListener("blur", onWindowBlur);
        cancelLiveDragPreview();
        map.dragPan.enable();
        if (map?.getCanvas?.()) {
            map.getCanvas().style.cursor = "";
        }

        const finished = routeLineDragState;
        routeLineDragState = null;
        hideRouteDragHandle();

        if (!finished) return;
        if (commit && finished.hasMoved) {
            suppressNextMapClickUntil = Date.now() + 300;
            const insertIdx = activeLegIndexToWaypointInsertIndex(finished.legIndex);
            addStopAtCoordinate(finished.currentLatLng, {
                kind: "via",
                label: "",
                insertIndex: insertIdx,
                skipFitBounds: true
            });
        } else if (!commit && finished.originalSegments.length > 0) {
            drawRoute(finished.originalSegments, { skipFitBounds: true });
        }
    };

    const onWindowMouseUp = () => cleanupDrag(true);
    const onWindowBlur = () => cleanupDrag(false);
    const onKeyDown = (keyEv) => {
        if (keyEv.key === "Escape") {
            cleanupDrag(false);
        }
    };

    window.addEventListener("mousemove", onWindowMouseMove);
    window.addEventListener("mouseup", onWindowMouseUp);
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("blur", onWindowBlur);
}

// --- Pointer Drag-to-Reorder Across Start, Stops, and Destination ---

function getReorderablePlannerRows() {
    const root = document.getElementById("route-planner-inputs");
    if (!root) return [];
    return Array.from(root.querySelectorAll(".route-planner-row[data-stop-role]"));
}

function initPlannerDragReorder() {
    const root = document.getElementById("route-planner-inputs");
    if (!root || root.dataset.dragInit === "1") return;
    root.dataset.dragInit = "1";

    root.addEventListener("pointerdown", (ev) => {
        const handle = ev.target.closest(".route-drag-handle");
        if (!handle || ev.button !== 0) return;
        const sourceRow = handle.closest(".route-planner-row[data-stop-role]");
        if (!sourceRow) return;

        const rows = getReorderablePlannerRows();
        const fromIndex = rows.indexOf(sourceRow);
        if (fromIndex === -1 || rows.length < 2) return;

        ev.preventDefault();
        sourceRow.classList.add("is-dragging");
        plannerDragState = {
            fromIndex,
            targetIndex: fromIndex,
            rows
        };

        const clearDropClasses = () => {
            plannerDragState?.rows.forEach(r => r.classList.remove("drag-over-above", "drag-over-below"));
        };

        const onPointerMove = (moveEv) => {
            if (!plannerDragState) return;
            clearDropClasses();
            let chosenIdx = plannerDragState.rows.length - 1;
            for (let i = 0; i < plannerDragState.rows.length; i++) {
                const rect = plannerDragState.rows[i].getBoundingClientRect();
                const midY = rect.top + rect.height / 2;
                if (moveEv.clientY < midY) {
                    chosenIdx = i;
                    plannerDragState.rows[i].classList.add("drag-over-above");
                    break;
                }
                if (i === plannerDragState.rows.length - 1) {
                    plannerDragState.rows[i].classList.add("drag-over-below");
                }
            }
            plannerDragState.targetIndex = chosenIdx;
        };

        const onPointerUp = () => {
            window.removeEventListener("pointermove", onPointerMove);
            window.removeEventListener("pointerup", onPointerUp);
            window.removeEventListener("pointercancel", onPointerUp);
            if (!plannerDragState) return;
            clearDropClasses();
            sourceRow.classList.remove("is-dragging");
            const { fromIndex: srcIdx, targetIndex: dstIdx } = plannerDragState;
            plannerDragState = null;
            if (srcIdx !== dstIdx) {
                reorderAllPlannerStops(srcIdx, dstIdx);
            }
        };

        window.addEventListener("pointermove", onPointerMove);
        window.addEventListener("pointerup", onPointerUp);
        window.addEventListener("pointercancel", onPointerUp);
    });
}

function reorderAllPlannerStops(fromIndex, toIndex) {
    const startInput = document.getElementById("route-start-input");
    const endInput = document.getElementById("route-end-input");
    const startLL = startMarker ? getMarkerLatLng(startMarker) : null;
    const endLL = endMarker ? getMarkerLatLng(endMarker) : null;

    // Build unified slot list: [Start, ...namedStops, Destination]
    // Clearing via shaping points on reorder matches Google Maps behavior.
    const namedStops = currentWaypoints.filter(wp => wp.kind !== "via");
    const slots = [
        {
            lat: startLL ? startLL.lat : null,
            lon: startLL ? startLL.lng : null,
            name: (startInput?.value || "").trim()
        },
        ...namedStops.map(wp => ({
            id: wp.id,
            lat: wp.lat,
            lon: wp.lon,
            name: wp.name
        })),
        {
            lat: endLL ? endLL.lat : null,
            lon: endLL ? endLL.lng : null,
            name: (endInput?.value || "").trim()
        }
    ];

    if (fromIndex < 0 || fromIndex >= slots.length || toIndex < 0 || toIndex >= slots.length) return;
    const [moved] = slots.splice(fromIndex, 1);
    slots.splice(toIndex, 0, moved);

    detachOfficialAndSavedState();
    const hadViaPoints = currentWaypoints.some(wp => wp.kind === "via");

    const newStart = slots[0];
    const newEnd = slots[slots.length - 1];
    const newMid = slots.slice(1, -1);

    currentWaypoints = newMid.map(item => createCanonicalWaypoint({
        id: item.id,
        lat: item.lat,
        lon: item.lon,
        name: item.name,
        kind: "stop"
    }));

    if (Number.isFinite(newStart.lat) && Number.isFinite(newStart.lon)) {
        setRoutePoint("start", [newStart.lat, newStart.lon], {
            label: newStart.name || labelForLocation({ lat: newStart.lat, lng: newStart.lon }),
            popup: newStart.name || "Start Point",
            openPopup: false,
            preserveWaypoints: true,
            skipCalculate: true
        });
    } else {
        if (startMarker) { removeMapMarker(startMarker); startMarker = null; }
        updateRouteInputValue("start", newStart.name || "");
    }

    if (Number.isFinite(newEnd.lat) && Number.isFinite(newEnd.lon)) {
        setRoutePoint("end", [newEnd.lat, newEnd.lon], {
            label: newEnd.name || labelForLocation({ lat: newEnd.lat, lng: newEnd.lon }),
            popup: newEnd.name || "Destination",
            openPopup: false,
            preserveWaypoints: true,
            skipCalculate: true
        });
    } else {
        if (endMarker) { removeMapMarker(endMarker); endMarker = null; }
        updateRouteInputValue("end", newEnd.name || "");
    }

    renderWaypointRows();
    syncWaypointMarkers();
    updateRoutePlannerToolbarState();
    updateSaveRouteButtonState();
    if (hadViaPoints) {
        showToast("Stops reordered (route shaping tweaks cleared).");
    }
    if (startMarker && endMarker) {
        calculateRoute();
    } else {
        clearPolylines();
        document.getElementById("route-info")?.classList.add("hidden");
    }
}

function initMapContextMenu() {
    const menu = document.getElementById("map-context-menu");
    if (!menu || menu.dataset.init === "1") return;
    menu.dataset.init = "1";

    menu.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-context-action]");
        if (!btn || !mapContextMenuLatLng) return;
        const action = btn.dataset.contextAction;
        const ll = { ...mapContextMenuLatLng };
        hideMapContextMenu();

        if (action === "start") {
            setRoutePoint("start", ll, { popup: "Start Point", preserveWaypoints: true });
            updatePlaygroundStartText("Custom Start");
        } else if (action === "end") {
            setRoutePoint("end", ll, { popup: "Destination", preserveWaypoints: true });
        } else if (action === "add-stop") {
            addStopAtCoordinate(ll, { kind: "stop" });
            showToast("Stop added before destination.");
        } else if (action === "add-via") {
            const closestLeg = findClosestLegIndexForLatLng(ll);
            const insertIdx = activeLegIndexToWaypointInsertIndex(closestLeg);
            addStopAtCoordinate(ll, { kind: "via", label: "", insertIndex: insertIdx, skipFitBounds: true });
            showToast("Route shaped through selected point.");
        }
    });

    document.addEventListener("click", (ev) => {
        if (!menu.classList.contains("hidden") && !menu.contains(ev.target)) {
            hideMapContextMenu();
        }
    });
    document.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") hideMapContextMenu();
    });
}

function renderLegsSummary(legs, activeWaypoints) {
    const container = document.getElementById("route-legs-summary");
    if (!container) return;
    if (!Array.isArray(legs) || legs.length <= 1) {
        container.classList.add("hidden");
        container.innerHTML = "";
        return;
    }

    // Group legs separated by `via` points into visible Stop-to-Stop legs
    const startName = (document.getElementById("route-start-input")?.value || "").trim() || "Start";
    const endName = (document.getElementById("route-end-input")?.value || "").trim() || "Destination";
    const groupedLegs = [];
    let currentLabelFrom = startName;
    let accumMeters = 0;
    let accumAscentM = 0;
    let stopNum = 0;

    legs.forEach((leg, i) => {
        accumMeters += Number(leg.distance_meters) || 0;
        accumAscentM += Number(leg.elevation_summary?.total_ascent_meters) || 0;
        const targetWp = activeWaypoints[i];
        const isLastLeg = i === legs.length - 1;
        if (isLastLeg || !targetWp || targetWp.kind !== "via") {
            let toLabel = endName;
            if (!isLastLeg && targetWp) {
                stopNum += 1;
                toLabel = `Stop ${stopNum}${targetWp.name ? `: ${targetWp.name}` : ""}`;
            }
            groupedLegs.push({
                from: currentLabelFrom,
                to: toLabel,
                distanceMeters: accumMeters,
                ascentMeters: accumAscentM
            });
            currentLabelFrom = toLabel;
            accumMeters = 0;
            accumAscentM = 0;
        }
    });

    if (groupedLegs.length <= 1) {
        container.classList.add("hidden");
        container.innerHTML = "";
        return;
    }

    const totalStops = activeWaypoints.filter(wp => wp.kind !== "via").length;
    container.innerHTML = `
        <div class="route-legs-summary-header">
            <span><i class="fa-solid fa-flag"></i> ${totalStops} ${totalStops === 1 ? "Stop" : "Stops"}</span>
            <span>${groupedLegs.length} Legs</span>
        </div>
    `;
    groupedLegs.forEach((g) => {
        const row = document.createElement("div");
        row.className = "route-leg-item";
        const mins = Math.max(1, Math.round(g.distanceMeters / (4.47 * 60)));
        const elevTxt = g.ascentMeters >= 3 ? ` · ↑${Math.round(g.ascentMeters * 3.28084)} ft` : "";
        row.innerHTML = `
            <span class="route-leg-label" title="${escapeHtml(`${g.from} → ${g.to}`)}">${escapeHtml(g.to)}</span>
            <span class="route-leg-meta">${formatDistance(g.distanceMeters)} · ${mins} min${elevTxt}</span>
        `;
        container.appendChild(row);
    });
    container.classList.remove("hidden");
}

// Callback used by active Navigation when stops are added/removed/reordered mid-ride
window.applyNavigationRouteUpdate = function(updated) {
    if (!updated) return;
    if (Array.isArray(updated.waypoints)) {
        currentWaypoints = updated.waypoints
            .map(wp => createCanonicalWaypoint(wp))
            .filter(Boolean);
        renderWaypointRows();
        syncWaypointMarkers();
        updateRoutePlannerToolbarState();
    }
    if (updated.destination && Number.isFinite(updated.destination.lat) && Number.isFinite(updated.destination.lng)) {
        setRoutePoint("end", [updated.destination.lat, updated.destination.lng], {
            label: updated.destination.name || undefined,
            openPopup: false,
            preserveWaypoints: true,
            skipCalculate: true
        });
    }
    if (Array.isArray(updated.segments)) {
        window.lastRouteSegments = updated.segments;
        lastRouteLegs = Array.isArray(updated.legs) ? updated.legs : [];
        drawRoute(updated.segments, { skipFitBounds: true });
    }
};

window.getNavigationHelperContext = function() {
    return {
        apiBase: API_BASE,
        region: activeRegionId,
        analyticsSessionId,
        homeLocation,
        loadPlaygrounds: async () => {
            await loadPlaygrounds();
            return playgroundPlaces;
        }
    };
};

// Create customized SVG marker element for MapLibre markers
function createCustomIcon(color) {
    const colorMap = {
        green: "#00e676",
        red: "#ff1744",
        blue: "#2979ff",
        home: "#64ffda"
    };
    const hexColor = colorMap[color] || colorMap.red;
    const el = document.createElement("div");
    el.className = "custom-marker-icon";
    el.innerHTML = `
        <svg width="30" height="42" viewBox="0 0 30 42" fill="none" xmlns="http://www.w3.org/2000/svg">
            <path d="M15 0C6.71573 0 0 6.71573 0 15C0 26.25 15 42 15 42C15 42 30 26.25 30 15C30 6.71573 23.2843 0 15 0ZM15 22C11.134 22 8 18.866 8 15C8 11.134 11.134 8 15 8C18.866 8 22 11.134 22 15C22 18.866 18.866 22 15 22Z" 
                  fill="${hexColor}" 
                  stroke="#ffffff" 
                  stroke-width="1.5"
                  filter="drop-shadow(0px 2px 5px rgba(0,0,0,0.5))"/>
            <circle cx="15" cy="15" r="5" fill="#ffffff" />
        </svg>
    `;
    return el;
}

// Initialize sliders to show values and trigger live routing recalculation
function initSliders() {
    Object.keys(DEFAULT_WEIGHTS).forEach(key => {
        const slider = document.getElementById(`weight-${key}`);
        const valueSpan = document.getElementById(`val-${key}`);
        
        if (slider && valueSpan) {
            slider.addEventListener("input", (e) => {
                const val = parseFloat(e.target.value).toFixed(1);
                valueSpan.textContent = `${val}x`;
                activeSharedWeightsOverride = null;
                activeSharedOffsetsOverride = null;
                
                // Recalculate route on the fly when sliders are adjusted
                if (startMarker && endMarker) {
                    debouncedCalculateRoute();
                }
            });
        }
    });

}

// Event Listeners for action buttons, presets, and toggle panels
function initEventListeners() {
    // Reset weights
    const resetButton = document.getElementById("btn-reset");
    if (resetButton) {
        resetButton.addEventListener("click", () => {
            applyWeightsToSliders(SYSTEM_DEFAULT_WEIGHTS);
        });
    }

    // Save to Profile
    const saveProfileBtn = document.getElementById("btn-save-profile");
    if (saveProfileBtn) {
        saveProfileBtn.addEventListener("click", saveWeightsEditorProfile);
    }

    const newProfileBtn = document.getElementById("btn-new-route-profile");
    if (newProfileBtn) {
        newProfileBtn.addEventListener("click", openWeightsEditorForNew);
    }

    const deleteProfileBtn = document.getElementById("btn-delete-route-profile");
    if (deleteProfileBtn) {
        deleteProfileBtn.addEventListener("click", deleteWeightsEditorProfile);
    }

    const manageWeightsBtn = document.getElementById("btn-manage-weights");
    if (manageWeightsBtn) manageWeightsBtn.addEventListener("click", openWeightsManagerView);

    const weightsBackBtn = document.getElementById("btn-weights-back");
    if (weightsBackBtn) weightsBackBtn.addEventListener("click", closeWeightsManagerView);

    const accountSettingsBtn = document.getElementById("btn-account-settings");
    if (accountSettingsBtn) accountSettingsBtn.addEventListener("click", openAccountSettingsView);

    const accountBackBtn = document.getElementById("btn-account-back");
    if (accountBackBtn) accountBackBtn.addEventListener("click", closeAccountSettingsView);

    const cancelProfileBtn = document.getElementById("btn-cancel-route-profile");
    if (cancelProfileBtn) cancelProfileBtn.addEventListener("click", cancelWeightsEditor);

    // Panel toggle button floating
    const panelToggle = document.getElementById("panel-toggle");
    const controlPanel = document.getElementById("control-panel");
    const closeBtn = document.getElementById("btn-close-panel");
    const grabBar = document.getElementById("grab-bar");
    const panelHeader = document.querySelector(".panel-header");

    // Set initial toggle button visibility based on panel state
    if (controlPanel.classList.contains("collapsed")) {
        panelToggle.classList.remove("hidden");
    } else {
        panelToggle.classList.add("hidden");
    }

    function togglePanel() {
        controlPanel.classList.toggle("collapsed");
        if (controlPanel.classList.contains("collapsed")) {
            panelToggle.classList.remove("hidden");
        } else {
            panelToggle.classList.add("hidden");
        }
        syncMapPresentationForSection(activeAppSection);
        // Force MapLibre map resize layout update
        setTimeout(() => {
            map?.resize();
            if (activeRouteBoundsPoints.length > 0) {
                fitMapToLatLngs(map, activeRouteBoundsPoints, getFitBoundsOptions());
            }
        }, 300);
    }

    panelToggle.addEventListener("click", togglePanel);
    closeBtn.addEventListener("click", togglePanel);

    // Grab bar & header tap to expand on mobile
    const expandPanel = () => {
        if (isSharedRouteViewerActive) {
            setSharedViewerExpanded(!document.body.classList.contains("shared-viewer-expanded"));
            return;
        }
        if (controlPanel.classList.contains("collapsed")) {
            togglePanel();
        }
    };
    grabBar.addEventListener("click", expandPanel);
    let sharedGrabTouchStartY = null;
    grabBar.addEventListener("touchstart", (e) => {
        if (!isSharedRouteViewerActive || !e.touches || !e.touches.length) return;
        sharedGrabTouchStartY = e.touches[0].clientY;
    }, { passive: true });
    grabBar.addEventListener("touchend", (e) => {
        if (!isSharedRouteViewerActive || sharedGrabTouchStartY === null) return;
        const endY = e.changedTouches && e.changedTouches.length ? e.changedTouches[0].clientY : sharedGrabTouchStartY;
        const deltaY = endY - sharedGrabTouchStartY;
        sharedGrabTouchStartY = null;
        if (deltaY < -24) {
            setSharedViewerExpanded(true);
        } else if (deltaY > 24) {
            setSharedViewerExpanded(false);
        }
    }, { passive: true });
    panelHeader.addEventListener("click", (e) => {
        // Only trigger if we click the header itself, not the close button inside it
        if (!e.target.closest(".close-panel-btn")) {
            expandPanel();
        }
    });

    // Preset route selections
    const presets = document.querySelectorAll(".preset-item");
    const startInput = document.getElementById("route-start-input");
    const endInput = document.getElementById("route-end-input");
    const startCurrentBtn = document.getElementById("btn-start-current");
    const startHomeBtn = document.getElementById("btn-start-home");
    const startPinBtn = document.getElementById("btn-start-pin");
    const endPlaygroundBtn = document.getElementById("btn-end-playground");
    const endHomeBtn = document.getElementById("btn-end-home");
    const endPinBtn = document.getElementById("btn-end-pin");
    const setHomeBtn = document.getElementById("btn-set-home");
    const deleteHomeBtn = document.getElementById("btn-delete-home");
    const cancelHomePinBtn = document.getElementById("btn-cancel-home-pin");
    const saveHomePinBtn = document.getElementById("btn-save-home-pin");

    if (startInput) {
        startInput.addEventListener("focus", () => setNavBtnHiddenForSearch(true));
        startInput.addEventListener("input", () => {
            updateClearButton("start", Boolean(startInput.value));
            handleAutocompleteInput("start", startInput.value);
        });
        startInput.addEventListener("blur", () => {
            setTimeout(() => {
                hideAutocompleteSuggestions("start");
                if (document.activeElement !== endInput) setNavBtnHiddenForSearch(false);
            }, 120);
        });
        startInput.addEventListener("change", () => {
            const latlng = parseCoordinateInput(startInput.value);
            if (latlng) setRoutePoint("start", latlng, { popup: "Start Point" });
        });
    }

    if (endInput) {
        endInput.addEventListener("focus", () => setNavBtnHiddenForSearch(true));
        endInput.addEventListener("input", () => {
            updateClearButton("end", Boolean(endInput.value));
            handleAutocompleteInput("end", endInput.value);
        });
        endInput.addEventListener("blur", () => {
            setTimeout(() => {
                hideAutocompleteSuggestions("end");
                if (document.activeElement !== startInput) setNavBtnHiddenForSearch(false);
            }, 120);
        });
        endInput.addEventListener("change", () => {
            const latlng = parseCoordinateInput(endInput.value);
            if (latlng) setRoutePoint("end", latlng, { popup: "Destination" });
        });
    }

    const clearStartBtn = document.getElementById("btn-clear-start");
    if (clearStartBtn) {
        clearStartBtn.addEventListener("click", () => {
            clearTimeout(debounceTimeout);
            ++calculateRouteRequestSeq;
            if (startMarker) { removeMapMarker(startMarker); startMarker = null; }
            if (startInput) startInput.value = "";
            updateClearButton("start", false);
            hideAutocompleteSuggestions("start");
            document.querySelectorAll(".preset-item.active").forEach(preset => preset.classList.remove("active"));
            if (activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360") {
                clearWaypoints();
            }
            lockWeights(false);
            activeSavedRouteId = null;
            activeOfficialRouteType = null;
            clearSharedRouteViewState();
            lastRouteLengthMeters = null;
            lastRouteElevationGainMeters = null;
            lastRouteLegs = [];
            clearPolylines();
            document.getElementById("route-info").classList.add("hidden");
            syncAutoRegion({ preserveCamera: true });
            updateRoutePlannerToolbarState();
            updateSaveRouteButtonState();
        });
    }

    const clearEndBtn = document.getElementById("btn-clear-end");
    if (clearEndBtn) {
        clearEndBtn.addEventListener("click", () => {
            clearTimeout(debounceTimeout);
            ++calculateRouteRequestSeq;
            if (endMarker) { removeMapMarker(endMarker); endMarker = null; }
            if (endInput) endInput.value = "";
            updateClearButton("end", false);
            hideAutocompleteSuggestions("end");
            document.querySelectorAll(".preset-item.active").forEach(preset => preset.classList.remove("active"));
            if (activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360") {
                clearWaypoints();
            }
            lockWeights(false);
            activeSavedRouteId = null;
            activeOfficialRouteType = null;
            clearSharedRouteViewState();
            lastRouteLengthMeters = null;
            lastRouteElevationGainMeters = null;
            lastRouteLegs = [];
            setCurrentRouteTitle();
            clearPolylines();
            document.getElementById("route-info").classList.add("hidden");
            syncAutoRegion({ preserveCamera: true });
            updateRoutePlannerToolbarState();
            updateSaveRouteButtonState();
        });
    }

    const addStopBtn = document.getElementById("btn-add-stop");
    if (addStopBtn) {
        addStopBtn.addEventListener("click", () => addEmptyStopBeforeDestination());
    }

    const reverseRouteBtn = document.getElementById("btn-reverse-route");
    if (reverseRouteBtn) {
        reverseRouteBtn.addEventListener("click", () => reverseCurrentRoute());
    }

    const loopRouteBtn = document.getElementById("btn-loop-route");
    if (loopRouteBtn) {
        loopRouteBtn.addEventListener("click", () => makeLoopFromCurrentRoute());
    }

    initPlannerDragReorder();
    initMapContextMenu();
    updateRoutePlannerToolbarState();

    if (startCurrentBtn) {
        startCurrentBtn.addEventListener("click", async () => {
            const initialSection = activeAppSection;
            const coords = await getCurrentStartCoords();
            if (!coords) return;
            setRoutePoint("start", coords, {
                popup: "Start Point (Your Location)",
                startLabel: "Current Location",
                preserveSection: activeAppSection !== initialSection
            });
        });
    }

    if (startHomeBtn) {
        startHomeBtn.addEventListener("click", () => setHomeAsRoutePoint("start"));
    }

    if (startPinBtn) {
        startPinBtn.addEventListener("click", () => {
            routeSelectionTarget = "start";
            stopHomeSelectionMode(false);
            showToast("Click the map to set the start location.");
        });
    }

    if (endPlaygroundBtn) {
        endPlaygroundBtn.addEventListener("click", async () => {
            await loadPlaygrounds();
            if (endInput) {
                endInput.focus();
            }
            renderAutocompleteSuggestions("end", playgroundPlaces, "playgrounds");
        });
    }

    if (endHomeBtn) {
        endHomeBtn.addEventListener("click", () => setHomeAsRoutePoint("end"));
    }

    if (endPinBtn) {
        endPinBtn.addEventListener("click", () => {
            routeSelectionTarget = "end";
            stopHomeSelectionMode(false);
            showToast("Click the map to set the destination.");
        });
    }

    if (setHomeBtn) {
        setHomeBtn.addEventListener("click", startHomeSelectionMode);
    }

    if (deleteHomeBtn) {
        deleteHomeBtn.addEventListener("click", deleteHomeLocation);
    }

    if (cancelHomePinBtn) {
        cancelHomePinBtn.addEventListener("click", () => stopHomeSelectionMode(true, true));
    }

    if (saveHomePinBtn) {
        saveHomePinBtn.addEventListener("click", savePendingHomeLocation);
    }



    // Start Navigation button
    const navBtn = document.getElementById("btn-start-nav");
    if (navBtn) {
        navBtn.addEventListener("click", () => {
            if (window.lastRouteSegments && window.lastRouteSegments.length > 0) {
                const startNameVal = (document.getElementById("route-start-input")?.value || "").trim() || "Start Point";
                const endNameVal = (document.getElementById("route-end-input")?.value || "").trim() || currentRouteTitle || "Destination";
                const endLL = endMarker ? getMarkerLatLng(endMarker) : null;
                Navigation.start(window.lastRouteSegments, map, {
                    weights: activeSharedWeightsOverride || getWeightsFromSliders(),
                    offsets: activeSharedOffsetsOverride || getRouteOffsetsFromEditor(),
                    region: activeRegionId,
                    waypoints: getActiveCanonicalWaypoints(),
                    legs: lastRouteLegs,
                    startName: startNameVal,
                    destinationName: endNameVal,
                    destination: endLL ? { lat: endLL.lat, lng: endLL.lng, name: endNameVal } : null,
                    onRouteModified: (updated) => {
                        if (typeof window.applyNavigationRouteUpdate === "function") {
                            window.applyNavigationRouteUpdate(updated);
                        }
                    }
                });
            } else {
                alert("No route to navigate. Compute a route first.");
            }
        });
    }

    initSavedRouteControls();

    // Layer toggles
    const officialRoutesToggle = document.getElementById("toggle-official-routes");
    if (officialRoutesToggle) {
        officialRoutesToggle.addEventListener("change", handleOfficialRoutesToggle);
    }

    // Floating Locate Me Button
    const locateBtn = document.getElementById("btn-locate-map");
    if (locateBtn) {
        locateBtn.addEventListener("click", () => {
            onDemandLocate();
        });
    }

    // Location Settings Help Modal Tabs
    const tabBtns = document.querySelectorAll("#location-settings-modal .tab-btn");
    tabBtns.forEach(btn => {
        btn.addEventListener("click", () => {
            tabBtns.forEach(b => b.classList.remove("active"));
            document.querySelectorAll("#location-settings-modal .tab-content").forEach(c => c.classList.remove("active"));
            
            btn.classList.add("active");
            const targetTab = btn.getAttribute("data-tab");
            const content = document.getElementById(`tab-content-${targetTab}`);
            if (content) content.classList.add("active");
        });
    });

    // Location Settings Help Modal Actions
    const retryBtn = document.getElementById("btn-settings-retry");
    if (retryBtn) {
        retryBtn.addEventListener("click", () => {
            onDemandLocate(true);
        });
    }

    const settingsCloseBtn = document.getElementById("btn-settings-close");
    if (settingsCloseBtn) {
        settingsCloseBtn.addEventListener("click", () => {
            document.getElementById("location-settings-modal").classList.add("hidden");
        });
    }
}

// Get current weights from sliders
function getWeightsFromSliders() {
    const weights = {};
    Object.keys(DEFAULT_WEIGHTS).forEach(key => {
        const slider = document.getElementById(`weight-${key}`);
        if (slider) {
            weights[key] = parseFloat(slider.value);
        } else {
            weights[key] = DEFAULT_WEIGHTS[key];
        }
    });
    return weights;
}

function getRouteOffsetsFromEditor() {
    const profile = routeTuningProfiles.find(item => item.local_id === activeRouteTuningProfileId && !item.deleted);
    return profile?.offsets || {};
}

function setRouteOffsetsEditor(offsets = {}) {
    void offsets;
}

function getAuthSession() {
    const storedAuth = localStorage.getItem("pocketbase_auth");
    if (!storedAuth) return null;
    try {
        const authData = JSON.parse(storedAuth);
        if (authData && authData.token && authData.record) return authData;
    } catch (e) {}
    return null;
}

function getCurrentUserId() {
    const authData = getAuthSession();
    return authData?.record?.id || null;
}

function isCloudSyncActiveForProfiles() {
    const authData = getAuthSession();
    const syncSetting = localStorage.getItem("cloud_sync_enabled");
    return Boolean(authData && (syncSetting === null || syncSetting === "true"));
}

function getLocalRouteTuningProfiles(includeDeleted = false) {
    try {
        const profiles = JSON.parse(localStorage.getItem(ROUTE_TUNING_PROFILES_KEY) || "[]");
        return Array.isArray(profiles)
            ? profiles.filter(profile => includeDeleted || !profile.deleted)
            : [];
    } catch (e) {
        return [];
    }
}

function saveLocalRouteTuningProfiles(profiles) {
    localStorage.setItem(ROUTE_TUNING_PROFILES_KEY, JSON.stringify(profiles));
}

function normalizeRouteTuningProfile(profile, userId = getCurrentUserId()) {
    const id = profile.local_id || profile.localId || profile.id || `local-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    return {
        local_id: id,
        id,
        server_id: profile.server_id || (profile.id && !String(profile.id).startsWith("local-") ? profile.id : null),
        name: profile.name || "Routing Profile",
        weights: profile.weights || {},
        offsets: profile.offsets || {},
        is_default: Boolean(profile.is_default ?? profile.isDefault),
        userId: profile.userId ?? profile.user ?? userId ?? null,
        synced: Boolean(profile.synced),
        deleted: Boolean(profile.deleted),
        updated_at: profile.updated_at || profile.updated || new Date().toISOString()
    };
}

function getVisibleRouteTuningProfiles() {
    const userId = getCurrentUserId();
    return routeTuningProfiles.filter(profile => {
        if (profile.deleted) return false;
        if (userId) return profile.userId === userId || profile.userId === null;
        return profile.userId === null;
    });
}

function applyWeightsToSliders(weights = {}) {
    Object.keys(DEFAULT_WEIGHTS).forEach(key => {
        const value = weights[key] ?? SYSTEM_DEFAULT_WEIGHTS[key] ?? DEFAULT_WEIGHTS[key];
        const slider = document.getElementById(`weight-${key}`);
        const valueSpan = document.getElementById(`val-${key}`);
        if (slider) slider.value = value;
        if (valueSpan) valueSpan.textContent = `${Number(value).toFixed(1)}x`;
    });
}

function applyRouteTuningProfile(profile) {
    if (!profile) {
        applyWeightsToSliders(SYSTEM_DEFAULT_WEIGHTS);
        setRouteOffsetsEditor({});
        return;
    }
    applyWeightsToSliders(profile.weights || {});
    setRouteOffsetsEditor(profile.offsets || {});
}

function renderRouteTuningProfiles() {
    const visibleProfiles = getVisibleRouteTuningProfiles();
    const hasActive = visibleProfiles.some(profile => profile.local_id === activeRouteTuningProfileId);
    if (!hasActive) {
        const defaultProfile = visibleProfiles.find(profile => profile.is_default);
        activeRouteTuningProfileId = defaultProfile?.local_id || "";
        localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, activeRouteTuningProfileId);
    }

    const list = document.getElementById("route-profile-list");
    if (!list) return;
    list.innerHTML = "";

    if (visibleProfiles.length === 0) {
        const empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = "No custom weight settings yet.";
        list.appendChild(empty);
        return;
    }

    visibleProfiles.forEach(profile => {
        const row = document.createElement("div");
        row.className = "route-profile-row";

        const button = document.createElement("button");
        button.type = "button";
        button.className = "route-profile-open";
        button.innerHTML = `
            <span class="route-profile-name">${profile.is_default ? '<i class="fa-solid fa-star"></i> ' : ""}${escapeHtml(profile.name)}</span>
            <span class="route-profile-meta">${profile.synced ? "Synced" : "Local changes"}</span>
        `;
        button.addEventListener("click", () => openWeightsEditorForProfile(profile.local_id));

        const deleteBtn = document.createElement("button");
        deleteBtn.type = "button";
        deleteBtn.className = "icon-btn danger";
        deleteBtn.setAttribute("aria-label", `Delete ${profile.name}`);
        deleteBtn.innerHTML = '<i class="fa-solid fa-trash"></i>';
        deleteBtn.addEventListener("click", () => deleteRouteTuningProfileById(profile.local_id));

        row.appendChild(button);
        row.appendChild(deleteBtn);
        list.appendChild(row);
    });
}

function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, char => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;"
    }[char]));
}

function captureWeightsEditorRestoreState() {
    return {
        activeId: activeRouteTuningProfileId,
        weights: getWeightsFromSliders(),
        offsets: {}
    };
}

function restoreWeightsEditorState() {
    if (!weightsEditorRestoreState) return;
    activeRouteTuningProfileId = weightsEditorRestoreState.activeId || "";
    localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, activeRouteTuningProfileId);
    applyWeightsToSliders(weightsEditorRestoreState.weights || SYSTEM_DEFAULT_WEIGHTS);
    weightsEditorRestoreState = null;
}

function setWeightsManagerMode(mode) {
    const rootSections = ["sec-account", "sec-home", "sec-weights", "sec-layers"];
    const manager = document.getElementById("sec-weights-manager");
    const accountManager = document.getElementById("sec-account-settings");
    rootSections.forEach(id => {
        const section = document.getElementById(id);
        if (section) section.classList.toggle("app-section-hidden", mode !== "root");
    });
    if (manager) manager.classList.toggle("app-section-hidden", mode === "root");
    if (accountManager) accountManager.classList.add("app-section-hidden");
    const listView = document.getElementById("weights-list-view");
    const editorView = document.getElementById("weights-editor-view");
    if (listView) listView.classList.toggle("hidden", mode === "editor");
    if (editorView) editorView.classList.toggle("hidden", mode !== "editor");
}

function setAccountSettingsMode(isOpen) {
    const rootSections = ["sec-account", "sec-home", "sec-weights", "sec-layers"];
    const accountManager = document.getElementById("sec-account-settings");
    const weightsManager = document.getElementById("sec-weights-manager");
    rootSections.forEach(id => {
        const section = document.getElementById(id);
        if (section) section.classList.toggle("app-section-hidden", isOpen);
    });
    if (accountManager) accountManager.classList.toggle("app-section-hidden", !isOpen);
    if (weightsManager) weightsManager.classList.add("app-section-hidden");
}

function openWeightsManagerView() {
    setWeightsManagerMode("list");
    renderRouteTuningProfiles();
}

function closeWeightsManagerView() {
    setWeightsManagerMode("root");
}

function openAccountSettingsView() {
    setAccountSettingsMode(true);
    updateAuthUI();
}

function closeAccountSettingsView() {
    setAccountSettingsMode(false);
}

function openWeightsEditorForNew() {
    weightsEditorRestoreState = captureWeightsEditorRestoreState();
    weightsEditorProfileId = null;
    const nameInput = document.getElementById("route-profile-name");
    const title = document.getElementById("weights-editor-title");
    const deleteBtn = document.getElementById("btn-delete-route-profile");
    if (nameInput) nameInput.value = "Custom Routing Profile";
    if (title) title.textContent = "New Weight Setting";
    if (deleteBtn) deleteBtn.classList.add("hidden");
    applyWeightsToSliders(SYSTEM_DEFAULT_WEIGHTS);
    setWeightsManagerMode("editor");
}

function openWeightsEditorForProfile(profileId) {
    const profile = routeTuningProfiles.find(item => item.local_id === profileId && !item.deleted);
    if (!profile) return;
    weightsEditorRestoreState = captureWeightsEditorRestoreState();
    weightsEditorProfileId = profile.local_id;
    const nameInput = document.getElementById("route-profile-name");
    const title = document.getElementById("weights-editor-title");
    const deleteBtn = document.getElementById("btn-delete-route-profile");
    if (nameInput) nameInput.value = profile.name;
    if (title) title.textContent = "Edit Weight Setting";
    if (deleteBtn) deleteBtn.classList.remove("hidden");
    activeRouteTuningProfileId = profile.local_id;
    localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, activeRouteTuningProfileId);
    applyRouteTuningProfile(profile);
    setWeightsManagerMode("editor");
}

function cancelWeightsEditor() {
    restoreWeightsEditorState();
    setWeightsManagerMode("list");
}

async function loadRouteTuningProfiles() {
    const userId = getCurrentUserId();
    const localProfiles = getLocalRouteTuningProfiles(true).map(profile => normalizeRouteTuningProfile(profile, profile.userId ?? userId));
    let merged = localProfiles;

    if (isCloudSyncActiveForProfiles()) {
        await syncPendingRouteTuningProfiles();
        const authData = getAuthSession();
        try {
            const resp = await fetch(`${API_BASE}/api/route-tuning-profiles`, {
                headers: { "Authorization": `Bearer ${authData.token}` }
            });
            if (resp.ok) {
                const serverProfiles = await resp.json();
                const byKey = new Map(localProfiles.map(profile => [profile.server_id || profile.local_id, profile]));
                serverProfiles.forEach(serverProfile => {
                    const localMatch = byKey.get(serverProfile.id);
                    const normalized = normalizeRouteTuningProfile({
                        ...serverProfile,
                        local_id: localMatch?.local_id || serverProfile.id,
                        server_id: serverProfile.id,
                        userId,
                        synced: true
                    }, userId);
                    byKey.set(serverProfile.id, normalized);
                });
                merged = Array.from(byKey.values());
                saveLocalRouteTuningProfiles(merged);
            }
        } catch (err) {
            console.error("[RouteProfiles] Failed to load profiles from server:", err);
        }
    }

    routeTuningProfiles = merged;
    renderRouteTuningProfiles();
    const active = routeTuningProfiles.find(profile => profile.local_id === activeRouteTuningProfileId && !profile.deleted);
    applyRouteTuningProfile(active);
}

async function persistRouteTuningProfile(profile) {
    const profiles = getLocalRouteTuningProfiles(true);
    const idx = profiles.findIndex(item => (item.local_id || item.id) === profile.local_id);
    if (idx >= 0) profiles[idx] = profile;
    else profiles.unshift(profile);
    saveLocalRouteTuningProfiles(profiles);
    routeTuningProfiles = profiles;

    if (isCloudSyncActiveForProfiles()) {
        await syncPendingRouteTuningProfiles();
    }
    renderRouteTuningProfiles();
}

async function createRouteTuningProfile(name = "Custom Routing Profile", showCreatedToast = true) {
    if (!name || !name.trim()) return;
    const userId = getCurrentUserId();
    const profile = normalizeRouteTuningProfile({
        local_id: `local-${Date.now()}-${Math.random().toString(16).slice(2)}`,
        name: name.trim(),
        weights: getWeightsFromSliders(),
        offsets: {},
        is_default: getVisibleRouteTuningProfiles().length === 0,
        userId,
        synced: false
    }, userId);
    activeRouteTuningProfileId = profile.local_id;
    localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, activeRouteTuningProfileId);
    await persistRouteTuningProfile(profile);
    if (showCreatedToast) showToast("Routing profile created.");
}

async function saveActiveRouteTuningProfile() {
    let profile = routeTuningProfiles.find(item => item.local_id === activeRouteTuningProfileId && !item.deleted);
    if (!profile) {
        await createRouteTuningProfile();
        return;
    }
    profile = {
        ...profile,
        weights: getWeightsFromSliders(),
        offsets: profile.offsets || {},
        synced: false,
        updated_at: new Date().toISOString()
    };
    await persistRouteTuningProfile(profile);
    showToast(isCloudSyncActiveForProfiles() ? "Routing profile saved and synced." : "Routing profile saved locally.");
}

async function deleteActiveRouteTuningProfile() {
    const profile = routeTuningProfiles.find(item => item.local_id === activeRouteTuningProfileId && !item.deleted);
    if (!profile) return;
    if (!confirm(`Delete routing profile "${profile.name}"?`)) return;

    const profiles = getLocalRouteTuningProfiles(true);
    const idx = profiles.findIndex(item => (item.local_id || item.id) === profile.local_id);
    if (idx >= 0) {
        if (profile.server_id && !isCloudSyncActiveForProfiles()) {
            profiles[idx] = { ...profile, deleted: true, synced: false, operation: "delete" };
        } else {
            profiles.splice(idx, 1);
        }
    }
    saveLocalRouteTuningProfiles(profiles);
    routeTuningProfiles = profiles;

    if (isCloudSyncActiveForProfiles() && profile.server_id) {
        await fetch(`${API_BASE}/api/route-tuning-profiles/${profile.server_id}`, {
            method: "DELETE",
            headers: { "Authorization": `Bearer ${getAuthSession().token}` }
        });
    }

    activeRouteTuningProfileId = "";
    localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, "");
    renderRouteTuningProfiles();
    applyRouteTuningProfile(null);
    showToast("Routing profile deleted.");
}

async function saveWeightsEditorProfile() {
    const nameInput = document.getElementById("route-profile-name");
    const name = (nameInput?.value || "Custom Routing Profile").trim() || "Custom Routing Profile";
    if (weightsEditorProfileId) {
        activeRouteTuningProfileId = weightsEditorProfileId;
        localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, activeRouteTuningProfileId);
        let profile = routeTuningProfiles.find(item => item.local_id === weightsEditorProfileId && !item.deleted);
        if (!profile) return;
        profile = {
            ...profile,
            name,
            weights: getWeightsFromSliders(),
            offsets: profile.offsets || {},
            synced: false,
            updated_at: new Date().toISOString()
        };
        await persistRouteTuningProfile(profile);
        showToast(isCloudSyncActiveForProfiles() ? "Weight setting saved and synced." : "Weight setting saved locally.");
    } else {
        await createRouteTuningProfile(name, false);
        showToast("Weight setting created.");
    }
    weightsEditorRestoreState = null;
    renderRouteTuningProfiles();
    setWeightsManagerMode("list");
    if (startMarker && endMarker) calculateRoute();
}

async function deleteRouteTuningProfileById(profileId) {
    const previousActiveId = activeRouteTuningProfileId;
    activeRouteTuningProfileId = profileId;
    localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, activeRouteTuningProfileId);
    await deleteActiveRouteTuningProfile();
    if (previousActiveId !== profileId && activeRouteTuningProfileId === "") {
        activeRouteTuningProfileId = previousActiveId;
        localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, activeRouteTuningProfileId);
        const previousProfile = routeTuningProfiles.find(item => item.local_id === previousActiveId && !item.deleted);
        applyRouteTuningProfile(previousProfile);
    }
    renderRouteTuningProfiles();
}

async function deleteWeightsEditorProfile() {
    if (!weightsEditorProfileId) return;
    await deleteRouteTuningProfileById(weightsEditorProfileId);
    weightsEditorRestoreState = null;
    setWeightsManagerMode("list");
}

async function setActiveRouteTuningProfileDefault() {
    const active = routeTuningProfiles.find(item => item.local_id === activeRouteTuningProfileId && !item.deleted);
    if (!active) return;
    routeTuningProfiles = routeTuningProfiles.map(profile => ({
        ...profile,
        is_default: profile.local_id === active.local_id,
        synced: profile.local_id === active.local_id ? false : profile.synced
    }));
    saveLocalRouteTuningProfiles(routeTuningProfiles);
    if (isCloudSyncActiveForProfiles()) await syncPendingRouteTuningProfiles();
    renderRouteTuningProfiles();
    showToast("Default routing profile updated.");
}

async function syncPendingRouteTuningProfiles() {
    if (!isCloudSyncActiveForProfiles()) return;
    const authData = getAuthSession();
    const userId = authData.record.id;
    const profiles = getLocalRouteTuningProfiles(true).map(profile => normalizeRouteTuningProfile(profile, profile.userId ?? userId));
    const pending = profiles.filter(profile => profile.userId === userId || profile.userId === null).filter(profile => !profile.synced || profile.deleted);
    if (pending.length === 0) return;

    const payload = {
        profiles: pending.map(profile => ({
            local_id: profile.local_id,
            server_id: profile.server_id,
            name: profile.name,
            weights: profile.weights || {},
            offsets: profile.offsets || {},
            is_default: profile.is_default,
            operation: profile.deleted ? "delete" : "upsert"
        }))
    };

    try {
        const resp = await fetch(`${API_BASE}/api/route-tuning-profiles/sync`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Authorization": `Bearer ${authData.token}`
            },
            body: JSON.stringify(payload)
        });
        if (!resp.ok) {
            console.error("[RouteProfiles] Sync failed with status:", resp.status);
            return;
        }
        const data = await resp.json();
        const syncedMap = {};
        (data.synced_profiles || []).forEach(item => {
            syncedMap[item.local_id] = item.server_id;
        });
        const deletedIds = new Set((data.deleted_profiles || []).map(item => item.local_id));
        const updatedProfiles = profiles
            .filter(profile => !deletedIds.has(profile.local_id))
            .map(profile => {
                if (syncedMap[profile.local_id]) {
                    return {
                        ...profile,
                        server_id: syncedMap[profile.local_id],
                        userId,
                        synced: true,
                        deleted: false
                    };
                }
                return profile;
            });
        saveLocalRouteTuningProfiles(updatedProfiles);
        routeTuningProfiles = updatedProfiles;
    } catch (err) {
        console.error("[RouteProfiles] Sync error:", err);
    }
}

// --- Saved Routes (Local + PocketBase Sync) ---

function isCloudSyncActiveForSavedRoutes() {
    return isCloudSyncActiveForProfiles();
}

function getLocalSavedRoutes(includeDeleted = false) {
    try {
        const items = JSON.parse(localStorage.getItem(SAVED_ROUTES_KEY) || "[]");
        return Array.isArray(items)
            ? items.filter(item => includeDeleted || !item.deleted)
            : [];
    } catch (_) {
        return [];
    }
}

function saveLocalSavedRoutes(items) {
    localStorage.setItem(SAVED_ROUTES_KEY, JSON.stringify(items));
}

function normalizeSavedRoute(route, fallbackUserId = null) {
    const rawWaypoints = Array.isArray(route?.waypoints)
        ? route.waypoints
            .filter(wp => wp && typeof wp === "object" && Number.isFinite(Number(wp.lat)) && Number.isFinite(Number(wp.lon)))
            .map(wp => ({
                lat: Number(wp.lat),
                lon: Number(wp.lon),
                name: String(wp.name || "").trim().slice(0, 200),
                kind: wp.kind === "via" ? "via" : "stop"
            }))
        : [];
    const totalLengthMeters = Number.isFinite(Number(route?.total_length_meters)) && Number(route?.total_length_meters) > 0
        ? Number(route.total_length_meters)
        : null;
    return {
        local_id: route?.local_id || route?.id || `saved-${Date.now()}-${Math.random().toString(16).slice(2)}`,
        server_id: route?.server_id || (route?.id && !String(route.id).startsWith("saved-") ? route.id : null),
        name: String(route?.name || "Saved Route").trim() || "Saved Route",
        start_lat: Number(route?.start_lat),
        start_lon: Number(route?.start_lon),
        end_lat: Number(route?.end_lat),
        end_lon: Number(route?.end_lon),
        start_point_name: String(route?.start_point_name || "").trim(),
        end_point_name: String(route?.end_point_name || "").trim(),
        waypoints: rawWaypoints,
        region: String(route?.region || "").trim(),
        total_length_meters: totalLengthMeters,
        notes: String(route?.notes || "").trim(),
        userId: route?.userId !== undefined ? route.userId : (route?.user || fallbackUserId),
        synced: Boolean(route?.synced),
        deleted: Boolean(route?.deleted),
        updated_at: route?.updated_at || route?.updated || route?.created || new Date().toISOString()
    };
}

function getVisibleSavedRoutes() {
    const userId = getCurrentUserId();
    return savedRoutes
        .filter(item => !item.deleted)
        .filter(item => userId ? (item.userId === userId || item.userId === null) : item.userId === null)
        .sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
}

function findMatchingSavedRoute(startLatLng, endLatLng) {
    if (!startLatLng || !endLatLng) return null;
    const visible = getVisibleSavedRoutes();
    if (activeSavedRouteId) {
        const direct = visible.find(item => item.local_id === activeSavedRouteId || item.server_id === activeSavedRouteId);
        if (direct) {
            const startDist = getLatLngDistance(startLatLng.lat, startLatLng.lng, direct.start_lat, direct.start_lon);
            const endDist = getLatLngDistance(endLatLng.lat, endLatLng.lng, direct.end_lat, direct.end_lon);
            if (startDist <= 35 && endDist <= 35) return direct;
        }
    }
    return visible.find(item => {
        const startDist = getLatLngDistance(startLatLng.lat, startLatLng.lng, item.start_lat, item.start_lon);
        const endDist = getLatLngDistance(endLatLng.lat, endLatLng.lng, item.end_lat, item.end_lon);
        return startDist <= 35 && endDist <= 35;
    }) || null;
}

function suggestSavedRouteName() {
    const startInput = (document.getElementById("route-start-input")?.value || "").trim();
    const endInput = (document.getElementById("route-end-input")?.value || "").trim();
    if (currentRouteTitle && currentRouteTitle !== "Custom Route") {
        return currentRouteTitle;
    }
    const cleanStart = startInput && !parseCoordinateInput(startInput) ? startInput : "";
    const cleanEnd = endInput && !parseCoordinateInput(endInput) ? endInput : "";
    if (cleanStart && cleanEnd) {
        return `${cleanStart} to ${cleanEnd}`.slice(0, 160);
    }
    if (cleanEnd) return cleanEnd.slice(0, 160);
    if (cleanStart) return `From ${cleanStart}`.slice(0, 160);
    return "Saved Route";
}

function updateSaveRouteButtonState() {
    const hasEndpoints = Boolean(startMarker && endMarker);
    const isHistoryMode = activePlanMapSource === "history";
    const isOfficialLocked = activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360";
    const routeInfoEl = document.getElementById("route-info");
    const routeInfoVisible = Boolean(routeInfoEl && !routeInfoEl.classList.contains("hidden"));

    const saveBtn = document.getElementById("btn-save-route");
    const saveLabel = document.getElementById("btn-save-route-label");
    const shareBtn = document.getElementById("btn-share-route");
    const planBar = document.getElementById("plan-save-route-bar");

    if (planBar) {
        const showPlanBar = hasEndpoints && !isHistoryMode && !isOfficialLocked && !routeInfoVisible;
        planBar.classList.toggle("hidden", !showPlanBar);
    }

    if (shareBtn) {
        shareBtn.style.display = (!hasEndpoints || isHistoryMode || isOfficialLocked) ? "none" : "";
    }

    if (!saveBtn) return;
    if (!hasEndpoints || isHistoryMode || isOfficialLocked) {
        saveBtn.style.display = "none";
        return;
    }
    saveBtn.style.display = "";

    const startLatLng = getMarkerLatLng(startMarker);
    const endLatLng = getMarkerLatLng(endMarker);
    const matched = findMatchingSavedRoute(startLatLng, endLatLng);
    const iconEl = saveBtn.querySelector("i");

    if (matched) {
        saveBtn.classList.add("is-saved");
        if (iconEl) iconEl.className = "fa-solid fa-bookmark";
        if (saveLabel) saveLabel.textContent = "Saved";
        saveBtn.title = `Saved as "${matched.name}" (click to save a copy)`;
    } else {
        saveBtn.classList.remove("is-saved");
        if (iconEl) iconEl.className = "fa-regular fa-bookmark";
        if (saveLabel) saveLabel.textContent = "Save";
        saveBtn.title = "Save this route for quick reuse";
    }
}

function formatSavedRouteEndpoints(startName, endName, lengthMeters) {
    const left = startName || "Start";
    const right = endName || "Destination";
    const base = `${left} → ${right}`;
    if (typeof lengthMeters === "number" && Number.isFinite(lengthMeters) && lengthMeters > 0) {
        return `${base} · ${(lengthMeters / 1609.34).toFixed(1)} mi`;
    }
    return base;
}

function openSaveRouteModal(existingRoute = null) {
    const modal = document.getElementById("save-route-modal");
    const titleEl = document.getElementById("save-route-modal-title");
    const endpointsEl = document.getElementById("save-route-modal-endpoints");
    const nameInput = document.getElementById("save-route-name-input");
    const submitBtn = document.getElementById("btn-confirm-save-route");
    if (!modal || !nameInput) return;

    if (existingRoute) {
        editingSavedRouteId = existingRoute.local_id;
        if (titleEl) titleEl.textContent = "Rename Saved Route";
        if (endpointsEl) {
            endpointsEl.textContent = formatSavedRouteEndpoints(
                existingRoute.start_point_name,
                existingRoute.end_point_name,
                existingRoute.total_length_meters
            );
        }
        nameInput.value = existingRoute.name || "";
        if (submitBtn) submitBtn.innerHTML = '<i class="fa-solid fa-check"></i> Update Name';
    } else {
        if (!startMarker || !endMarker) {
            showToast("Set both a start and destination first.");
            return;
        }
        editingSavedRouteId = null;
        const startLabel = (document.getElementById("route-start-input")?.value || "").trim() || formatCoordinateInput(getMarkerLatLng(startMarker));
        const endLabel = (document.getElementById("route-end-input")?.value || "").trim() || formatCoordinateInput(getMarkerLatLng(endMarker));
        if (titleEl) titleEl.textContent = "Save Route";
        if (endpointsEl) {
            endpointsEl.textContent = formatSavedRouteEndpoints(startLabel, endLabel, lastRouteLengthMeters);
        }
        nameInput.value = suggestSavedRouteName();
        if (submitBtn) submitBtn.innerHTML = '<i class="fa-solid fa-bookmark"></i> Save Route';
    }

    modal.classList.remove("hidden");
    setTimeout(() => {
        nameInput.focus();
        nameInput.select();
    }, 30);
}

function closeSaveRouteModal() {
    const modal = document.getElementById("save-route-modal");
    if (modal) modal.classList.add("hidden");
    editingSavedRouteId = null;
}

function initSavedRouteControls() {
    const saveBtn = document.getElementById("btn-save-route");
    const planSaveBtn = document.getElementById("btn-plan-save-route");
    const cancelBtn = document.getElementById("btn-cancel-save-route");
    const modal = document.getElementById("save-route-modal");
    const form = document.getElementById("save-route-form");

    if (saveBtn) {
        saveBtn.addEventListener("click", () => openSaveRouteModal(null));
    }
    if (planSaveBtn) {
        planSaveBtn.addEventListener("click", () => openSaveRouteModal(null));
    }
    if (cancelBtn) {
        cancelBtn.addEventListener("click", closeSaveRouteModal);
    }
    if (modal) {
        modal.addEventListener("click", (event) => {
            if (event.target === modal) closeSaveRouteModal();
        });
    }
    if (form) {
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            const nameInput = document.getElementById("save-route-name-input");
            const name = (nameInput?.value || "").trim();
            if (!name) return;
            if (editingSavedRouteId) {
                await renameSavedRoute(editingSavedRouteId, name);
            } else {
                await saveCurrentRoute(name);
            }
            closeSaveRouteModal();
        });
    }
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
            const modalEl = document.getElementById("save-route-modal");
            if (modalEl && !modalEl.classList.contains("hidden")) {
                closeSaveRouteModal();
            }
            const shareModalEl = document.getElementById("share-route-modal");
            if (shareModalEl && !shareModalEl.classList.contains("hidden")) {
                closeShareRouteModal();
            }
        }
    });

    initShareRouteControls();
}

// --- Public Route Sharing (Works Without an Account) ---

function clearSharedRouteViewState() {
    isViewingSharedRoute = false;
    activeSharedWeightsOverride = null;
    activeSharedOffsetsOverride = null;
    const banner = document.getElementById("shared-route-banner");
    if (banner) banner.classList.add("hidden");
    if (isSharedRouteViewerActive) {
        exitSharedRouteViewerMode({ openPlanner: false });
    }
}

function setSharedRouteBannerVisible(visible) {
    const banner = document.getElementById("shared-route-banner");
    if (banner) banner.classList.toggle("hidden", !visible);
}

function setRouteMarkersDraggable(draggable) {
    const canDrag = Boolean(draggable);
    if (startMarker && typeof startMarker.setDraggable === "function") {
        startMarker.setDraggable(canDrag);
    }
    if (endMarker && typeof endMarker.setDraggable === "function") {
        endMarker.setDraggable(canDrag);
    }
    if (Array.isArray(waypointMarkers)) {
        waypointMarkers.forEach(marker => {
            if (marker && typeof marker.setDraggable === "function") {
                marker.setDraggable(canDrag);
            }
        });
    }
}

function setSharedViewerExpanded(expanded, options = {}) {
    const isExpanded = Boolean(expanded);
    document.body.classList.toggle("shared-viewer-expanded", isExpanded);
    const toggleBtn = document.getElementById("btn-shared-toggle-details");
    if (toggleBtn) {
        toggleBtn.setAttribute("aria-expanded", String(isExpanded));
        const label = toggleBtn.querySelector("span");
        if (label) label.textContent = isExpanded ? "Less" : "Details";
    }
    if (options.refit !== false && map && activeRouteBoundsPoints.length > 0 && window.innerWidth < 768) {
        setTimeout(() => {
            map?.resize();
            if (activeRouteBoundsPoints.length > 0) {
                fitMapToLatLngs(map, activeRouteBoundsPoints, getFitBoundsOptions());
            }
        }, 300);
    }
}

function renderSharedRouteQuickStats(lengthMeters, elevationGainMeters) {
    const statsEl = document.getElementById("shared-route-quick-stats");
    const timeEl = document.getElementById("shared-info-time");
    const distEl = document.getElementById("shared-info-distance");
    const elevSepEl = document.getElementById("shared-info-elev-sep");
    const elevEl = document.getElementById("shared-info-ascent");
    if (!statsEl) return;

    const hasLength = Number.isFinite(Number(lengthMeters)) && Number(lengthMeters) > 0;
    if (!isSharedRouteViewerActive || !hasLength) {
        statsEl.classList.add("hidden");
        return;
    }

    const meters = Number(lengthMeters);
    const miles = meters / 1609.34;
    const estMinutes = Math.max(1, Math.round(meters / 4.47 / 60));
    if (timeEl) timeEl.textContent = `${estMinutes} min`;
    if (distEl) distEl.textContent = `${miles.toFixed(1)} mi`;

    const hasElev = Number.isFinite(Number(elevationGainMeters)) && Number(elevationGainMeters) > 0;
    if (elevSepEl) elevSepEl.classList.toggle("hidden", !hasElev);
    if (elevEl) {
        elevEl.classList.toggle("hidden", !hasElev);
        if (hasElev) {
            const gainFeet = Math.round(Number(elevationGainMeters) * 3.28084);
            elevEl.textContent = `\u2191 ${gainFeet.toLocaleString()} ft`;
        }
    }
    statsEl.classList.remove("hidden");
}

function renderSharedRouteStopsCard() {
    const container = document.getElementById("shared-route-stops-card");
    if (!container) return;
    if (!isSharedRouteViewerActive || !startMarker || !endMarker) {
        container.classList.add("hidden");
        container.innerHTML = "";
        return;
    }

    const startLabel = (document.getElementById("route-start-input")?.value || "").trim() || "Start Point";
    const endLabel = (document.getElementById("route-end-input")?.value || "").trim() || "Destination";
    const namedStops = getActiveWaypointObjects().filter(wp => wp.kind !== "via");

    const rows = [
        `<div class="shared-stop-row"><span class="shared-stop-badge start" aria-hidden="true">A</span><span class="shared-stop-name" title="${escapeHtml(startLabel)}">${escapeHtml(startLabel)}</span></div>`
    ];
    namedStops.forEach((wp, idx) => {
        const stopName = (wp.name || "").trim() || `Stop ${idx + 1}`;
        rows.push(`<div class="shared-stop-row"><span class="shared-stop-badge stop" aria-hidden="true">${idx + 1}</span><span class="shared-stop-name" title="${escapeHtml(stopName)}">${escapeHtml(stopName)}</span></div>`);
    });
    rows.push(`<div class="shared-stop-row"><span class="shared-stop-badge end" aria-hidden="true">B</span><span class="shared-stop-name" title="${escapeHtml(endLabel)}">${escapeHtml(endLabel)}</span></div>`);

    container.innerHTML = rows.join("");
    container.classList.remove("hidden");
}

function enterSharedRouteViewerMode(options = {}) {
    isSharedRouteViewerActive = true;
    document.body.classList.add("shared-route-viewer");
    setSharedViewerExpanded(false, { refit: false });

    const controlPanel = document.getElementById("control-panel");
    const panelToggle = document.getElementById("panel-toggle");
    if (controlPanel) controlPanel.classList.remove("collapsed");
    if (panelToggle) panelToggle.classList.add("hidden");

    const topPill = document.getElementById("shared-viewer-top-pill");
    const loadingCard = document.getElementById("shared-route-loading-card");
    const routeInfo = document.getElementById("route-info");
    const detailsToggle = document.getElementById("btn-shared-toggle-details");
    const footer = document.getElementById("shared-viewer-footer");

    if (topPill) topPill.classList.remove("hidden");
    if (detailsToggle) detailsToggle.classList.remove("hidden");
    if (footer) footer.classList.remove("hidden");

    const isLoading = Boolean(options.loading);
    if (loadingCard) loadingCard.classList.toggle("hidden", !isLoading);
    if (isLoading && routeInfo) routeInfo.classList.add("hidden");

    // Start with cues & legend collapsed inside the shared viewer
    document.getElementById("turn-by-turn-container")?.classList.remove("shared-accordion-open");
    document.getElementById("route-legend-box")?.classList.remove("shared-accordion-open");

    hideMapContextMenu();
    hideRouteDragHandle();
    setRouteMarkersDraggable(false);
}

function exitSharedRouteViewerMode(options = {}) {
    if (!isSharedRouteViewerActive && !document.body.classList.contains("shared-route-viewer")) return;
    isSharedRouteViewerActive = false;
    document.body.classList.remove("shared-route-viewer", "shared-viewer-expanded");

    document.getElementById("shared-viewer-top-pill")?.classList.add("hidden");
    document.getElementById("shared-route-loading-card")?.classList.add("hidden");
    document.getElementById("shared-route-quick-stats")?.classList.add("hidden");
    document.getElementById("shared-route-stops-card")?.classList.add("hidden");
    document.getElementById("shared-viewer-footer")?.classList.add("hidden");
    document.getElementById("btn-shared-toggle-details")?.classList.add("hidden");

    const isLockedOfficial = activeOfficialRouteType === "b180" || activeOfficialRouteType === "b360";
    setRouteMarkersDraggable(!isLockedOfficial);

    if (options.openPlanner !== false) {
        switchAppSection("plan");
        const secPlan = document.getElementById("sec-plan");
        if (secPlan) secPlan.open = true;
        setControlPanelCollapsed(false);
        setTimeout(() => {
            map?.resize();
            if (activeRouteBoundsPoints.length > 0) {
                fitMapToLatLngs(map, activeRouteBoundsPoints, getFitBoundsOptions());
            }
        }, 300);
    }
}

window.isSharedRouteViewerActive = () => isSharedRouteViewerActive;

function hasSharedRouteQueryParams() {
    const params = new URLSearchParams(window.location.search);
    const token = (params.get("share") || "").trim();
    if (/^[A-Za-z0-9_-]{8,64}$/.test(token)) return true;
    const start = parseCoordinateInput(params.get("start") || "");
    const end = parseCoordinateInput(params.get("end") || "");
    return Boolean(start && end);
}

function buildStatelessShareParams(payload) {
    const params = new URLSearchParams({
        start: `${Number(payload.start_lat).toFixed(6)},${Number(payload.start_lon).toFixed(6)}`,
        end: `${Number(payload.end_lat).toFixed(6)},${Number(payload.end_lon).toFixed(6)}`
    });
    if (payload.name) params.set("name", String(payload.name).trim().slice(0, 160));
    if (payload.start_point_name) params.set("sn", String(payload.start_point_name).trim().slice(0, 200));
    if (payload.end_point_name) params.set("en", String(payload.end_point_name).trim().slice(0, 200));
    if (Array.isArray(payload.waypoints) && payload.waypoints.length > 0) {
        params.set(
            "wp",
            payload.waypoints
                .slice(0, MAX_ROUTE_WAYPOINTS)
                .filter(wp => wp && typeof wp === "object" && Number.isFinite(Number(wp.lat)) && Number.isFinite(Number(wp.lon)))
                .map(wp => `${Number(wp.lat).toFixed(6)},${Number(wp.lon).toFixed(6)}`)
                .join(";")
        );
    }
    if (payload.region) params.set("region", String(payload.region).trim().slice(0, 64));
    if (payload.weights && typeof payload.weights === "object") {
        const diffPairs = [];
        for (const [k, v] of Object.entries(payload.weights)) {
            const num = Number(v);
            const def = Number(SYSTEM_DEFAULT_WEIGHTS[k] ?? DEFAULT_WEIGHTS[k]);
            if (Number.isFinite(num) && (!Number.isFinite(def) || Math.abs(num - def) > 1e-4)) {
                diffPairs.push(`${k}:${num}`);
            }
        }
        if (diffPairs.length > 0) {
            params.set("w", diffPairs.join(","));
        }
    }
    return params;
}

function getSharePublicOrigin() {
    if (window.location.origin && window.location.origin !== "null") {
        return window.location.origin;
    }
    return "https://bike.lockdev.com";
}

function buildSharePayloadFromCurrentPlan() {
    if (!startMarker || !endMarker) return null;
    const startLatLng = getMarkerLatLng(startMarker);
    const endLatLng = getMarkerLatLng(endMarker);
    const startPointName = (document.getElementById("route-start-input")?.value || "").trim() || formatCoordinateInput(startLatLng);
    const endPointName = (document.getElementById("route-end-input")?.value || "").trim() || formatCoordinateInput(endLatLng);
    return {
        name: suggestSavedRouteName(),
        start_lat: startLatLng.lat,
        start_lon: startLatLng.lng,
        end_lat: endLatLng.lat,
        end_lon: endLatLng.lng,
        start_point_name: startPointName,
        end_point_name: endPointName,
        waypoints: getActiveCanonicalWaypoints(),
        region: activeRegionId || "",
        weights: activeSharedWeightsOverride || getWeightsFromSliders(),
        offsets: activeSharedOffsetsOverride || getRouteOffsetsFromEditor(),
        total_length_meters: lastRouteLengthMeters,
        elevation_gain_meters: lastRouteElevationGainMeters
    };
}

function buildSharePayloadFromSavedRoute(route) {
    if (!route) return null;
    return {
        name: route.name || "Shared Bike Route",
        start_lat: route.start_lat,
        start_lon: route.start_lon,
        end_lat: route.end_lat,
        end_lon: route.end_lon,
        start_point_name: route.start_point_name || "",
        end_point_name: route.end_point_name || "",
        waypoints: Array.isArray(route.waypoints) ? route.waypoints : [],
        region: route.region || activeRegionId || "",
        weights: getWeightsFromSliders(),
        offsets: getRouteOffsetsFromEditor(),
        total_length_meters: route.total_length_meters || null
    };
}

function closeShareRouteModal() {
    const modal = document.getElementById("share-route-modal");
    if (modal) modal.classList.add("hidden");
    currentSharePayload = null;
}

async function openShareRouteModal(routePayload) {
    if (!routePayload) {
        showToast("Set both a start and destination to share a route.");
        return;
    }
    const modal = document.getElementById("share-route-modal");
    const loadingEl = document.getElementById("share-route-loading");
    const linkSection = document.getElementById("share-route-link-section");
    const previewWrap = document.getElementById("share-route-preview-wrap");
    const previewImg = document.getElementById("share-route-preview-img");
    const urlInput = document.getElementById("share-route-url-input");
    const nativeBtn = document.getElementById("btn-native-share-url");
    if (!modal || !urlInput) return;

    modal.classList.remove("hidden");
    if (loadingEl) loadingEl.classList.remove("hidden");
    if (linkSection) linkSection.classList.add("hidden");
    if (previewWrap) previewWrap.classList.add("hidden");

    const origin = getSharePublicOrigin();
    let shareUrl = "";
    let previewUrl = "";

    try {
        const resp = await fetch(`${API_BASE}/api/shared-routes`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(routePayload)
        });
        if (resp.ok) {
            const data = await resp.json();
            if (data.share_token) {
                shareUrl = `${origin}/?share=${encodeURIComponent(data.share_token)}`;
                previewUrl = `${API_BASE}/api/shared-routes/${encodeURIComponent(data.share_token)}/preview.png`;
            }
        }
    } catch (err) {
        console.warn("[ShareRoute] Short share API unavailable, falling back to stateless link:", err);
    }

    if (!shareUrl) {
        const params = buildStatelessShareParams(routePayload);
        shareUrl = `${origin}/?${params.toString()}`;
        previewUrl = `${API_BASE}/api/route-preview.png?${params.toString()}`;
    }

    currentSharePayload = {
        title: `${routePayload.name || "Shared Bike Route"} — Colorado Bike Map`,
        text: routePayload.start_point_name && routePayload.end_point_name
            ? `${routePayload.start_point_name} → ${routePayload.end_point_name}`
            : "Check out this bike route on Colorado Bike Map",
        url: shareUrl
    };

    urlInput.value = shareUrl;
    if (previewImg && previewWrap && previewUrl) {
        previewImg.onload = () => previewWrap.classList.remove("hidden");
        previewImg.onerror = () => previewWrap.classList.add("hidden");
        previewImg.src = previewUrl;
    }
    if (nativeBtn) {
        nativeBtn.classList.toggle("hidden", typeof navigator.share !== "function");
    }
    if (loadingEl) loadingEl.classList.add("hidden");
    if (linkSection) linkSection.classList.remove("hidden");
}

function initShareRouteControls() {
    const shareBtn = document.getElementById("btn-share-route");
    const planShareBtn = document.getElementById("btn-plan-share-route");
    const modal = document.getElementById("share-route-modal");
    const closeBtn = document.getElementById("btn-close-share-modal");
    const copyBtn = document.getElementById("btn-copy-share-url");
    const nativeBtn = document.getElementById("btn-native-share-url");
    const detailsToggleBtn = document.getElementById("btn-shared-toggle-details");
    const editRouteBtn = document.getElementById("btn-shared-edit-route");
    const exploreBtn = document.getElementById("btn-shared-explore");
    const tbtHeading = document.getElementById("turn-by-turn-heading");
    const legendHeading = document.getElementById("route-legend-heading");

    if (detailsToggleBtn) {
        detailsToggleBtn.addEventListener("click", () => {
            if (!isSharedRouteViewerActive) return;
            setSharedViewerExpanded(!document.body.classList.contains("shared-viewer-expanded"));
        });
    }
    if (editRouteBtn) {
        editRouteBtn.addEventListener("click", () => {
            exitSharedRouteViewerMode({ openPlanner: true });
            showToast("Editing route in planner.");
        });
    }
    if (exploreBtn) {
        exploreBtn.addEventListener("click", () => {
            exitSharedRouteViewerMode({ openPlanner: true });
        });
    }
    if (tbtHeading) {
        tbtHeading.addEventListener("click", () => {
            if (!isSharedRouteViewerActive) return;
            document.getElementById("turn-by-turn-container")?.classList.toggle("shared-accordion-open");
        });
    }
    if (legendHeading) {
        legendHeading.addEventListener("click", () => {
            if (!isSharedRouteViewerActive) return;
            document.getElementById("route-legend-box")?.classList.toggle("shared-accordion-open");
        });
    }

    if (shareBtn) {
        shareBtn.addEventListener("click", () => openShareRouteModal(buildSharePayloadFromCurrentPlan()));
    }
    if (planShareBtn) {
        planShareBtn.addEventListener("click", () => openShareRouteModal(buildSharePayloadFromCurrentPlan()));
    }
    if (closeBtn) {
        closeBtn.addEventListener("click", (event) => {
            event.stopPropagation();
            closeShareRouteModal();
        });
    }
    if (modal) {
        modal.addEventListener("click", (event) => {
            if (event.target === modal) {
                event.stopPropagation();
                closeShareRouteModal();
            }
        });
    }
    if (copyBtn) {
        copyBtn.addEventListener("click", async () => {
            const urlInput = document.getElementById("share-route-url-input");
            const url = urlInput?.value || currentSharePayload?.url || "";
            if (!url) return;
            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    await navigator.clipboard.writeText(url);
                } else if (urlInput) {
                    urlInput.select();
                    document.execCommand("copy");
                }
                showToast("Share link copied to clipboard!");
            } catch (_) {
                if (urlInput) {
                    urlInput.select();
                }
                showToast("Select and copy the share link above.");
            }
        });
    }
    if (nativeBtn) {
        nativeBtn.addEventListener("click", async () => {
            if (!currentSharePayload || typeof navigator.share !== "function") return;
            try {
                await navigator.share(currentSharePayload);
            } catch (err) {
                if (err?.name !== "AbortError") {
                    console.warn("[ShareRoute] navigator.share failed:", err);
                }
            }
        });
    }
}

async function applySharedRoutePayload(route) {
    if (!route) return;
    syncAutoRegion({
        force: true,
        explicitCoords: Number.isFinite(Number(route.start_lat)) && Number.isFinite(Number(route.start_lon))
            ? { lat: Number(route.start_lat), lng: Number(route.start_lon) }
            : null,
        explicitRegion: route.region,
        preserveCamera: true
    });
    activeSavedRouteId = null;
    activeOfficialRouteType = null;
    isViewingSharedRoute = true;
    activeSharedWeightsOverride = (route.weights && Object.keys(route.weights).length > 0) ? route.weights : null;
    activeSharedOffsetsOverride = (route.offsets && Object.keys(route.offsets).length > 0) ? route.offsets : null;

    document.querySelectorAll(".preset-item.active").forEach(el => el.classList.remove("active"));
    switchAppSection("plan");
    enterSharedRouteViewerMode({ loading: true });

    const loaded = await loadPresetRoute(
        [route.start_lat, route.start_lon],
        [route.end_lat, route.end_lon],
        route.waypoints || [],
        null,
        route.name || "Shared Bike Route",
        {
            startLabel: route.start_point_name || "",
            endLabel: route.end_point_name || "",
            skipFitBounds: true
        }
    );

    if (!loaded) {
        if (isSharedRouteViewerActive) {
            exitSharedRouteViewerMode({ openPlanner: true });
        }
        return;
    }

    setSharedRouteBannerVisible(true);
    updateSaveRouteButtonState();

    // Respect user exit if they tapped Explore / Edit while the route was still computing
    if (!isSharedRouteViewerActive) {
        return;
    }

    enterSharedRouteViewerMode({ loading: false });
    renderSharedRouteStopsCard();
    renderSharedRouteQuickStats(lastRouteLengthMeters, lastRouteElevationGainMeters);
    // Single instant camera frame after #route-info layout settles (avoids cold-load zoom stutter)
    const frameSharedRoute = () => {
        if (isSharedRouteViewerActive && activeRouteBoundsPoints.length > 0) {
            fitMapToLatLngs(map, activeRouteBoundsPoints, {
                ...getFitBoundsOptions(),
                duration: 0,
                animate: false
            });
            renderActiveCrossingsForCurrentZoom({ force: true });
        }
    };
    if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(() => requestAnimationFrame(frameSharedRoute));
    } else {
        setTimeout(frameSharedRoute, 16);
    }
}

async function loadIncomingSharedRouteFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const token = (params.get("share") || "").trim();

    if (token && /^[A-Za-z0-9_-]{8,64}$/.test(token)) {
        try {
            const resp = await fetch(`${API_BASE}/api/shared-routes/${encodeURIComponent(token)}`);
            if (resp.ok) {
                const route = await resp.json();
                await applySharedRoutePayload(route);
                return;
            }
            showToast("That shared route link could not be found.");
        } catch (err) {
            console.error("[ShareRoute] Failed to load shared route:", err);
            showToast("Unable to load shared route right now.");
        }
        exitSharedRouteViewerMode({ openPlanner: true });
        initWelcomeModal();
        return;
    }

    const start = parseCoordinateInput(params.get("start") || "");
    const end = parseCoordinateInput(params.get("end") || "");
    if (start && end) {
        const waypoints = [];
        const rawWp = (params.get("wp") || "").trim();
        if (rawWp) {
            rawWp.split(";").slice(0, MAX_ROUTE_WAYPOINTS).forEach(item => {
                const parsed = parseCoordinateInput(item);
                if (parsed) waypoints.push({ lat: parsed.lat, lon: parsed.lng, name: "", kind: "stop" });
            });
        }
        const parsedWeights = {};
        const rawWeights = (params.get("w") || "").trim();
        if (rawWeights) {
            rawWeights.split(",").slice(0, 24).forEach(pair => {
                const idx = pair.indexOf(":");
                if (idx <= 0) return;
                const key = pair.slice(0, idx).trim();
                const val = Number(pair.slice(idx + 1).trim());
                if (key && Number.isFinite(val)) parsedWeights[key] = val;
            });
        }
        await applySharedRoutePayload({
            name: (params.get("name") || "").trim() || "Shared Bike Route",
            start_lat: start.lat,
            start_lon: start.lng,
            end_lat: end.lat,
            end_lon: end.lng,
            start_point_name: (params.get("sn") || "").trim(),
            end_point_name: (params.get("en") || "").trim(),
            waypoints,
            region: (params.get("region") || "").trim(),
            weights: Object.keys(parsedWeights).length > 0 ? { ...DEFAULT_WEIGHTS, ...parsedWeights } : undefined
        });
    }
}

async function loadSavedRoutes() {
    const userId = getCurrentUserId();
    const localItems = getLocalSavedRoutes(true).map(item => normalizeSavedRoute(item, item.userId ?? userId));
    let merged = localItems;

    if (isCloudSyncActiveForSavedRoutes()) {
        await syncPendingSavedRoutes();
        const freshLocal = getLocalSavedRoutes(true).map(item => normalizeSavedRoute(item, item.userId ?? userId));
        merged = freshLocal;
        const authData = getAuthSession();
        try {
            const resp = await fetch(`${API_BASE}/api/saved-routes`, {
                headers: { "Authorization": `Bearer ${authData.token}` }
            });
            if (resp.ok) {
                const serverItems = await resp.json();
                const byKey = new Map(freshLocal.map(item => [item.server_id || item.local_id, item]));
                const serverIds = new Set();
                (Array.isArray(serverItems) ? serverItems : []).forEach(serverItem => {
                    serverIds.add(serverItem.id);
                    const localMatch = byKey.get(serverItem.id);
                    if (localMatch && (localMatch.deleted || !localMatch.synced)) return;
                    const normalized = normalizeSavedRoute({
                        ...serverItem,
                        local_id: localMatch?.local_id || serverItem.id,
                        server_id: serverItem.id,
                        userId,
                        synced: true,
                        deleted: false
                    }, userId);
                    byKey.set(serverItem.id, normalized);
                });
                // Drop already-synced server records that were deleted on another device
                for (const [key, item] of Array.from(byKey.entries())) {
                    if (item.synced && item.server_id && item.userId === userId && !serverIds.has(item.server_id)) {
                        byKey.delete(key);
                    }
                }
                merged = Array.from(byKey.values());
                saveLocalSavedRoutes(merged);
            }
        } catch (err) {
            console.error("[SavedRoutes] Failed to load saved routes from server:", err);
        }
    }

    savedRoutes = merged;
    renderSavedRoutes();
    updateSaveRouteButtonState();
}

async function persistSavedRoute(route) {
    const items = getLocalSavedRoutes(true);
    const idx = items.findIndex(item => (item.local_id || item.id) === route.local_id);
    if (idx >= 0) items[idx] = route;
    else items.unshift(route);
    saveLocalSavedRoutes(items);
    savedRoutes = items;

    if (isCloudSyncActiveForSavedRoutes()) {
        await syncPendingSavedRoutes();
    }
    renderSavedRoutes();
    updateSaveRouteButtonState();
}

async function saveCurrentRoute(name) {
    if (!startMarker || !endMarker) return;
    const startLatLng = getMarkerLatLng(startMarker);
    const endLatLng = getMarkerLatLng(endMarker);
    const startPointName = (document.getElementById("route-start-input")?.value || "").trim() || formatCoordinateInput(startLatLng);
    const endPointName = (document.getElementById("route-end-input")?.value || "").trim() || formatCoordinateInput(endLatLng);
    const userId = getCurrentUserId();

    const route = normalizeSavedRoute({
        local_id: `saved-${Date.now()}-${Math.random().toString(16).slice(2)}`,
        name: name.trim(),
        start_lat: startLatLng.lat,
        start_lon: startLatLng.lng,
        end_lat: endLatLng.lat,
        end_lon: endLatLng.lng,
        start_point_name: startPointName,
        end_point_name: endPointName,
        waypoints: getActiveCanonicalWaypoints(),
        region: activeRegionId || "",
        total_length_meters: lastRouteLengthMeters,
        notes: "",
        userId,
        synced: false,
        deleted: false,
        updated_at: new Date().toISOString()
    }, userId);

    activeSavedRouteId = route.local_id;
    setCurrentRouteTitle(route.name);
    await persistSavedRoute(route);
    const persisted = savedRoutes.find(item => item.local_id === route.local_id);
    if (persisted?.synced) {
        showToast(`Saved "${route.name}" and synced.`);
    } else if (isCloudSyncActiveForSavedRoutes()) {
        showToast(`Saved "${route.name}" locally (will sync when online).`);
    } else {
        showToast(`Saved "${route.name}".`);
    }
}

async function renameSavedRoute(localId, newName) {
    const trimmed = String(newName || "").trim();
    if (!trimmed) return;
    const items = getLocalSavedRoutes(true);
    const idx = items.findIndex(item => (item.local_id || item.id) === localId);
    if (idx < 0) return;

    items[idx] = {
        ...items[idx],
        name: trimmed,
        synced: false,
        updated_at: new Date().toISOString()
    };
    saveLocalSavedRoutes(items);
    savedRoutes = items;

    if (activeSavedRouteId === localId) {
        setCurrentRouteTitle(trimmed);
    }

    if (isCloudSyncActiveForSavedRoutes()) {
        await syncPendingSavedRoutes();
    }
    renderSavedRoutes();
    updateSaveRouteButtonState();
    showToast(`Renamed route to "${trimmed}".`);
}

async function deleteSavedRoute(localId) {
    const route = savedRoutes.find(item => item.local_id === localId && !item.deleted);
    if (!route) return;
    if (!confirm(`Delete saved route "${route.name}"?`)) return;

    const items = getLocalSavedRoutes(true);
    const idx = items.findIndex(item => (item.local_id || item.id) === localId);
    let remoteDeleted = false;

    if (isCloudSyncActiveForSavedRoutes() && route.server_id) {
        try {
            const resp = await fetch(`${API_BASE}/api/saved-routes/${route.server_id}`, {
                method: "DELETE",
                headers: { "Authorization": `Bearer ${getAuthSession().token}` }
            });
            remoteDeleted = resp.ok || resp.status === 404;
        } catch (err) {
            console.error("[SavedRoutes] Failed to delete route from server:", err);
        }
    }

    if (idx >= 0) {
        if (route.server_id && !remoteDeleted) {
            items[idx] = { ...route, deleted: true, synced: false, operation: "delete" };
        } else {
            items.splice(idx, 1);
        }
    }
    saveLocalSavedRoutes(items);
    savedRoutes = items;

    if (activeSavedRouteId === localId) {
        activeSavedRouteId = null;
    }
    renderSavedRoutes();
    updateSaveRouteButtonState();
    showToast(`Deleted "${route.name}".`);
}

async function syncPendingSavedRoutes() {
    if (!isCloudSyncActiveForSavedRoutes()) return;
    const authData = getAuthSession();
    const userId = authData.record.id;
    const items = getLocalSavedRoutes(true).map(item => normalizeSavedRoute(item, item.userId ?? userId));
    const pending = items
        .filter(item => item.userId === userId || item.userId === null)
        .filter(item => !item.synced || item.deleted);
    if (pending.length === 0) return;

    const payload = {
        routes: pending.map(item => ({
            local_id: item.local_id,
            server_id: item.server_id,
            name: item.name,
            start_lat: item.start_lat,
            start_lon: item.start_lon,
            end_lat: item.end_lat,
            end_lon: item.end_lon,
            start_point_name: item.start_point_name,
            end_point_name: item.end_point_name,
            waypoints: item.waypoints || [],
            region: item.region || "",
            total_length_meters: item.total_length_meters,
            notes: item.notes || "",
            operation: item.deleted ? "delete" : "upsert"
        }))
    };

    try {
        const resp = await fetch(`${API_BASE}/api/saved-routes/sync`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Authorization": `Bearer ${authData.token}`
            },
            body: JSON.stringify(payload)
        });
        if (!resp.ok) {
            console.error("[SavedRoutes] Sync failed with status:", resp.status);
            return;
        }
        const data = await resp.json();
        const syncedMap = {};
        (data.synced_routes || []).forEach(item => {
            syncedMap[item.local_id] = item.server_id;
        });
        const deletedIds = new Set((data.deleted_routes || []).map(item => item.local_id));
        const updatedItems = items
            .filter(item => !deletedIds.has(item.local_id))
            .map(item => {
                if (syncedMap[item.local_id]) {
                    return {
                        ...item,
                        server_id: syncedMap[item.local_id],
                        userId,
                        synced: true,
                        deleted: false
                    };
                }
                return item;
            });
        saveLocalSavedRoutes(updatedItems);
        savedRoutes = updatedItems;
    } catch (err) {
        console.error("[SavedRoutes] Sync error:", err);
    }
}

async function applySavedRoute(route) {
    if (!route) return;
    clearSharedRouteViewState();
    syncAutoRegion({
        force: true,
        explicitCoords: Number.isFinite(Number(route.start_lat)) && Number.isFinite(Number(route.start_lon))
            ? { lat: Number(route.start_lat), lng: Number(route.start_lon) }
            : null,
        explicitRegion: route.region,
        preserveCamera: true
    });
    activeSavedRouteId = route.local_id;
    activeOfficialRouteType = null;
    document.querySelectorAll(".preset-item.active").forEach(el => el.classList.remove("active"));
    switchAppSection("plan");

    await loadPresetRoute(
        [route.start_lat, route.start_lon],
        [route.end_lat, route.end_lon],
        route.waypoints || [],
        null,
        route.name,
        {
            startLabel: route.start_point_name || "",
            endLabel: route.end_point_name || ""
        }
    );

    activeSavedRouteId = route.local_id;
    renderSavedRoutes();
    updateSaveRouteButtonState();
}

function renderSavedRoutes() {
    const container = document.getElementById("saved-routes-list");
    if (!container) return;

    const visible = getVisibleSavedRoutes();
    container.innerHTML = "";

    if (visible.length === 0) {
        const empty = document.createElement("p");
        empty.className = "saved-routes-empty";
        empty.textContent = "No saved routes yet. Set a start and destination in Plan, then tap Save.";
        container.appendChild(empty);
        return;
    }

    visible.forEach(route => {
        const card = document.createElement("div");
        card.className = "saved-route-item";
        if (activeSavedRouteId && (route.local_id === activeSavedRouteId || route.server_id === activeSavedRouteId)) {
            card.classList.add("active");
        }

        const mainBtn = document.createElement("button");
        mainBtn.type = "button";
        mainBtn.className = "saved-route-main";
        const metaText = formatSavedRouteEndpoints(route.start_point_name, route.end_point_name, route.total_length_meters);
        mainBtn.innerHTML = `
            <span class="saved-route-title"><i class="fa-solid fa-bookmark"></i> ${escapeHtml(route.name)}</span>
            <span class="saved-route-meta">${escapeHtml(metaText)}</span>
        `;
        mainBtn.addEventListener("click", () => applySavedRoute(route));

        const actions = document.createElement("div");
        actions.className = "saved-route-actions";

        const shareBtn = document.createElement("button");
        shareBtn.type = "button";
        shareBtn.className = "saved-route-action-btn";
        shareBtn.title = "Share route link";
        shareBtn.setAttribute("aria-label", `Share ${route.name}`);
        shareBtn.innerHTML = '<i class="fa-solid fa-arrow-up-from-bracket"></i>';
        shareBtn.addEventListener("click", (event) => {
            event.stopPropagation();
            openShareRouteModal(buildSharePayloadFromSavedRoute(route));
        });

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "saved-route-action-btn";
        editBtn.title = "Rename saved route";
        editBtn.setAttribute("aria-label", `Rename ${route.name}`);
        editBtn.innerHTML = '<i class="fa-solid fa-pen"></i>';
        editBtn.addEventListener("click", (event) => {
            event.stopPropagation();
            openSaveRouteModal(route);
        });

        const deleteBtn = document.createElement("button");
        deleteBtn.type = "button";
        deleteBtn.className = "saved-route-action-btn danger";
        deleteBtn.title = "Delete saved route";
        deleteBtn.setAttribute("aria-label", `Delete ${route.name}`);
        deleteBtn.innerHTML = '<i class="fa-solid fa-trash-can"></i>';
        deleteBtn.addEventListener("click", (event) => {
            event.stopPropagation();
            deleteSavedRoute(route.local_id);
        });

        actions.append(shareBtn, editBtn, deleteBtn);
        card.append(mainBtn, actions);
        container.appendChild(card);
    });
}

// Clear drawn routes and markers
function clearRoute() {
    if (startMarker) {
        removeMapMarker(startMarker);
        startMarker = null;
    }
    if (endMarker) {
        removeMapMarker(endMarker);
        endMarker = null;
    }
    const startInput = document.getElementById("route-start-input");
    const endInput = document.getElementById("route-end-input");
    if (startInput) startInput.value = "";
    if (endInput) endInput.value = "";
    updateClearButton("start", false);
    updateClearButton("end", false);
    hideAutocompleteSuggestions("start");
    hideAutocompleteSuggestions("end");
    setCurrentRouteTitle();
    clearPolylines();
    clearWaypoints();
    clearActiveCrossings();
    lockWeights(false);
    document.getElementById("route-info").classList.add("hidden");
    
    const tbtContainer = document.getElementById("turn-by-turn-container");
    if (tbtContainer) {
        tbtContainer.classList.add("hidden");
        document.getElementById("turn-by-turn-list").innerHTML = "";
    }
    updatePlaygroundStartText("Cedar Ave");
    clearInspectHighlight();
    clearElevationProfile();

    // Reset history states
    if (typeof clearHistoryMapLayers === "function") {
        clearHistoryMapLayers();
    }
    const costContainer = document.getElementById("info-cost-container");
    if (costContainer) {
        costContainer.style.display = "";
    }
    const startNavBtn = document.getElementById("btn-start-nav");
    if (startNavBtn) {
        startNavBtn.style.display = "";
    }
    activeSavedRouteId = null;
    activeOfficialRouteType = null;
    clearSharedRouteViewState();
    lastRouteLengthMeters = null;
    lastRouteElevationGainMeters = null;
    updateSaveRouteButtonState();
    document.querySelectorAll(".history-item").forEach(x => x.classList.remove("active"));
    syncAutoRegion({ preserveCamera: true });
}

function clearWaypoints() {
    cancelLiveDragPreview();
    hideRouteDragHandle();
    waypointMarkers.forEach(marker => removeMapMarker(marker));
    waypointMarkers = [];
    currentWaypoints = [];
    lastRouteLegs = [];
    if (activeWaypointPopup) {
        activeWaypointPopup.remove();
        activeWaypointPopup = null;
    }
    updateDynamicOverlaySource("waypoints", "waypoints-source", EMPTY_FEATURE_COLLECTION);
    renderWaypointRows();
    renderLegsSummary([], []);
    updateRoutePlannerToolbarState();
}

function clearPolylines() {
    clearHoverFeedback();
    clearActiveCrossings();
    routeSegments = [];
    activeRouteBoundsPoints = [];
    updateDynamicOverlaySource("routeCasing", "active-route-casing", EMPTY_FEATURE_COLLECTION);
    updateDynamicOverlaySource("routeSegments", "active-route-segments", EMPTY_FEATURE_COLLECTION);
    updateDynamicOverlaySource("routeCrossings", "active-route-crossings", EMPTY_FEATURE_COLLECTION);
    updateDynamicOverlaySource("routeHover", "active-route-hover", EMPTY_FEATURE_COLLECTION);
}

// Debounce helper to avoid flooding API requests on rapid slider movements
let debounceTimeout;
function debouncedCalculateRoute() {
    clearTimeout(debounceTimeout);
    debounceTimeout = setTimeout(calculateRoute, 150);
}

// Call backend API to compute route and render path on map
async function calculateRoute(options = {}) {
    if (!startMarker || !endMarker) return false;
    const requestSeq = ++calculateRouteRequestSeq;

    const startLatLng = getMarkerLatLng(startMarker);
    const endLatLng = getMarkerLatLng(endMarker);
    const weights = activeSharedWeightsOverride || getWeightsFromSliders();
    const canonicalWaypoints = getActiveCanonicalWaypoints();

    const requestBody = {
        start_lat: startLatLng.lat,
        start_lon: startLatLng.lng,
        end_lat: endLatLng.lat,
        end_lon: endLatLng.lng,
        waypoints: canonicalWaypoints,
        weights: weights,
        offsets: activeSharedOffsetsOverride || getRouteOffsetsFromEditor(),
        region: activeRegionId
    };

    try {
        const response = await fetch(`${API_BASE}/api/route`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-Client-Source": "web",
                "X-Client-Session-Id": analyticsSessionId
            },
            body: JSON.stringify(requestBody)
        });

        const data = await response.json();
        if (requestSeq !== calculateRouteRequestSeq || !startMarker || !endMarker) return false;

        if (data.error) {
            const message = typeof data.error === "string" ? data.error : data.error.message;
            document.getElementById("shared-route-loading-card")?.classList.add("hidden");
            showToast(message || "Unable to calculate this route.");
            clearPolylines();
            return false;
        }

        // Draw path segments
        lastRouteLegs = Array.isArray(data.legs) ? data.legs : [];
        drawRoute(data.segments, { skipFitBounds: Boolean(options.skipFitBounds) });
        activePlanMapSource = "planner";
        sendAnalyticsEvent("/api/analytics/route-event", {
            event_type: "route_rendered",
            route_type: "dynamic",
            start_lat: startLatLng.lat,
            start_lon: startLatLng.lng,
            end_lat: endLatLng.lat,
            end_lon: endLatLng.lng,
            waypoint_count: canonicalWaypoints.length,
            total_length_meters: data.total_length_meters,
            total_weight: data.total_weight,
            segment_count: Array.isArray(data.segments) ? data.segments.length : 0,
            end_point_name: currentRouteTitle,
            weights,
            offsets: getRouteOffsetsFromEditor(),
            metadata: summarizeRouteSegments(data.segments)
        });

        // Store segments for navigation module
        window.lastRouteSegments = data.segments;
        lastRouteLengthMeters = Number(data.total_length_meters) || null;
        lastRouteElevationGainMeters = Number(data.elevation_summary?.total_ascent_meters) || null;

        // Update Route Info Panel
        const distanceMiles = (data.total_length_meters / 1609.34).toFixed(2);
        const costScore = data.total_weight.toFixed(0);
        
        document.getElementById("info-distance").textContent = `${distanceMiles} mi`;
        document.getElementById("info-cost").textContent = costScore;
        setCurrentRouteTitle(currentRouteTitle);
        renderLegsSummary(lastRouteLegs, getActiveWaypointObjects());
        renderElevationProfile(data.elevation_summary, data.elevation_profile, data.segments);
        renderSharedRouteQuickStats(lastRouteLengthMeters, lastRouteElevationGainMeters);
        renderSharedRouteStopsCard();
        document.getElementById("shared-route-loading-card")?.classList.add("hidden");
        document.getElementById("route-info").classList.remove("hidden");
        updateRoutePlannerToolbarState();
        updateSaveRouteButtonState();

        // Render turn-by-turn directions dynamically
        renderTurnByTurn(null, data.segments, lastRouteLegs, getActiveWaypointObjects());
        return true;

    } catch (err) {
        console.error("Failed to fetch route:", err);
        document.getElementById("shared-route-loading-card")?.classList.add("hidden");
        alert("Unable to connect to routing server. Make sure the backend routing service is running.");
        return false;
    }
}

// Draw route segments on the MapLibre map with type-specific color styling
function drawRoute(segments, options = {}) {
    clearPolylines();

    // Build one continuous casing underneath the entire route so segment joints stay seamless
    const casingCoords = [];
    const boundsPoints = [];
    const solidFeatures = [];
    const crossingFeatures = [];

    segments.forEach((segment, idx) => {
        if (!Array.isArray(segment.coords) || segment.coords.length < 2) return;
        const geoCoords = latLngCoordsToGeoJson(segment.coords);
        if (geoCoords.length < 2) return;

        segment.coords.forEach(pt => {
            boundsPoints.push(pt);
            const last = casingCoords[casingCoords.length - 1];
            if (!last || last[0] !== pt[0] || last[1] !== pt[1]) {
                casingCoords.push(pt);
            }
        });

        const quality = resolveSegmentQuality(segment);
        const color = quality.color;
        const isCrossing = segment.type === "crossing_safe" || segment.type === "crossing_unsafe";
        const formattedType = segment.type.replace(/_/g, " ").replace(/\b\w/g, c => c.toUpperCase());
        const lengthMeters = segment.length.toFixed(0);
        const speedMph = Number(segment.speed_mph) || 0;
        const crossingMajor = Number(segment.crossing_major_roads) || 0;

        let qualityBadge = `<br><span style="color: ${quality.color}; font-weight: bold;"><i class="fa-solid fa-shield-halved"></i> Quality: ${escapeHtml(quality.label)}</span>`;
        if (speedMph > 0) {
            const speedPrefix = segment.type === "sidewalk" ? "Adjacent road" : "Speed";
            qualityBadge += ` <span style="opacity:0.85;">(${speedPrefix}: ${speedMph} mph)</span>`;
        }

        let arterialNote = "";
        if (segment.arterial_adjacent) {
            arterialNote = `<br><span style="color: #ff7a00; font-weight: bold;"><i class="fa-solid fa-road"></i> Arterial-Adjacent Sidewalk</span>`;
        } else if (crossingMajor >= 2) {
            arterialNote = `<br><span style="color: #ff1744; font-weight: bold;"><i class="fa-solid fa-traffic-light"></i> 2× Major Road Intersection</span>`;
        } else if (crossingMajor === 1) {
            arterialNote = `<br><span style="color: #ff7a00; font-weight: bold;"><i class="fa-solid fa-traffic-light"></i> Major Road Crossing</span>`;
        }

        let stressBadge = "";
        if (segment.bikestress === "Low") {
            stressBadge = `<br><span style="color: #64ffda; font-weight: bold;"><i class="fa-solid fa-heart-circle-check"></i> Low Stress Overlay Match</span>`;
        } else if (segment.bikestress === "High") {
            stressBadge = `<br><span style="color: #e040fb; font-weight: bold;"><i class="fa-solid fa-circle-exclamation"></i> High Stress Overlay Match</span>`;
        }

        let offstreetBadge = "";
        if (segment.offstreet_type === "Multi-Use Path") {
            offstreetBadge = `<br><span style="color: #00b0ff; font-weight: bold;"><i class="fa-solid fa-tree-city"></i> Off-Street Multi-Use Path</span>`;
        }

        let restrictionBadge = "";
        if (segment.bicycles_allowed === "No") {
            restrictionBadge = `<br><span style="color: #ff1744; font-weight: bold;"><i class="fa-solid fa-ban"></i> Bicycles Forbidden!</span>`;
        } else if (segment.ebike_allowed === "No") {
            restrictionBadge = `<br><span style="color: #ff9100; font-weight: bold;"><i class="fa-solid fa-bolt-lightning"></i> E-Bikes Prohibited</span>`;
        }

        let signedRouteBadge = "";
        if (segment.bike_route_name || segment.bike_route_network) {
            const netLabel = segment.bike_route_network ? segment.bike_route_network.toUpperCase() : "ROUTE";
            const routeText = segment.bike_route_name ? `${netLabel}: ${segment.bike_route_name}` : netLabel;
            signedRouteBadge = `<br><span style="color: #38bdf8; font-weight: bold;"><i class="fa-solid fa-signs-post"></i> ${escapeHtml(routeText)}</span>`;
        }

        const gradeText = typeof segment.grade_pct === "number" && Number.isFinite(segment.grade_pct)
            ? ` · Grade: ${segment.grade_pct > 0 ? "+" : ""}${segment.grade_pct.toFixed(1)}%`
            : "";

        const tooltipHtml = `
            <strong>${escapeHtml(segment.name)}</strong>${qualityBadge}<br>
            Type: ${escapeHtml(formattedType)}${arterialNote}${stressBadge}${offstreetBadge}${signedRouteBadge}${restrictionBadge}<br>
            Length: ${lengthMeters}m${gradeText} (Cost Mult: ${segment.multiplier.toFixed(1)}x)
        `;

        const feature = {
            type: "Feature",
            geometry: {
                type: "LineString",
                coordinates: geoCoords
            },
            properties: {
                featureId: `seg-${idx}`,
                leg_index: Number.isFinite(Number(segment.leg_index)) ? Number(segment.leg_index) : 0,
                color,
                name: segment.name || "Route Segment",
                tooltipHtml
            }
        };

        if (isCrossing) {
            crossingFeatures.push(feature);
        } else {
            solidFeatures.push(feature);
        }
        routeSegments.push(feature);
    });

    const casingGeoCoords = latLngCoordsToGeoJson(casingCoords);
    updateDynamicOverlaySource(
        "routeCasing",
        "active-route-casing",
        casingGeoCoords.length >= 2
            ? {
                type: "FeatureCollection",
                features: [{
                    type: "Feature",
                    geometry: { type: "LineString", coordinates: casingGeoCoords },
                    properties: {}
                }]
            }
            : EMPTY_FEATURE_COLLECTION
    );
    updateDynamicOverlaySource("routeSegments", "active-route-segments", {
        type: "FeatureCollection",
        features: solidFeatures
    });
    updateDynamicOverlaySource("routeCrossings", "active-route-crossings", {
        type: "FeatureCollection",
        features: crossingFeatures
    });

    // Always include actual pin positions (start, destination, waypoints) so off-network pins are never clipped
    const startPinLL = getMarkerLatLng(startMarker);
    if (startPinLL) boundsPoints.push([startPinLL.lat, startPinLL.lng]);
    const endPinLL = getMarkerLatLng(endMarker);
    if (endPinLL) boundsPoints.push([endPinLL.lat, endPinLL.lng]);
    getActiveWaypointObjects().forEach(wp => {
        boundsPoints.push([wp.lat, wp.lon]);
    });

    activeRouteBoundsPoints = boundsPoints;
    if (boundsPoints.length > 0 && !options.skipFitBounds) {
        fitMapToLatLngs(map, boundsPoints, getFitBoundsOptions());
    }

    // Show crossing signals near the route path
    showCrossingsNearRoute(segments);
}

// Load a preset route by coordinates
async function loadPresetRoute(startCoords, endCoords, waypoints = [], routeType = null, routeTitle = null, labels = {}) {
    activePlanMapSource = "planner";
    activeOfficialRouteType = (routeType === "b180" || routeType === "b360") ? routeType : null;
    if (!labels.startLabel && !labels.endLabel) {
        activeSavedRouteId = null;
    }
    setCurrentRouteTitle(routeTitle);

    // Clear existing route markers and waypoints
    if (startMarker) { removeMapMarker(startMarker); startMarker = null; }
    if (endMarker) { removeMapMarker(endMarker); endMarker = null; }
    clearPolylines();
    clearWaypoints();
    lastRouteLengthMeters = null;
    const routeInfoEl = document.getElementById("route-info");
    if (routeInfoEl) routeInfoEl.classList.add("hidden");

    // Check if this is an official exact route
    if (routeType === "b180" || routeType === "b360") {
        lockWeights(true);
        
        try {
            const response = await fetch(`official_${routeType}.json`);
            const data = await response.json();
            
            drawOfficialGeoJSON(data, routeType);
            
            // Set Start marker statically (non-draggable)
            startMarker = createPinMarker([40.030, -105.234], {
                draggable: false,
                icon: createCustomIcon("green"),
                popupHtml: "<strong>Valmont Bike Park</strong><br>Start of Official Tour"
            });
            updateRouteInputValue("start", "Valmont Bike Park");
            
            // Set Destination marker statically (non-draggable)
            endMarker = createPinMarker([40.030, -105.234], {
                draggable: false,
                icon: createCustomIcon("red"),
                popupHtml: "<strong>Valmont Bike Park</strong><br>End of Official Tour"
            });
            updateRouteInputValue("end", "Valmont Bike Park");
            syncAutoRegion({
                force: true,
                explicitCoords: { lat: 40.030, lng: -105.234 },
                explicitRegion: "boulder",
                preserveCamera: true
            });
            
            // Render turn-by-turn directions
            renderTurnByTurn(routeType);
            
            // Display official distance
            const distanceMiles = routeType === "b180" ? 13.66 : 29.29;
            document.getElementById("info-distance").textContent = `${distanceMiles} mi`;
            document.getElementById("info-cost").textContent = "N/A (Official Track)";
            setCurrentRouteTitle(routeType === "b180" ? "Boulder Loops B-180" : "Boulder Loops B-360");
            sendAnalyticsEvent("/api/analytics/route-event", {
                event_type: "route_rendered",
                route_type: routeType,
                start_lat: 40.030,
                start_lon: -105.234,
                end_lat: 40.030,
                end_lon: -105.234,
                waypoint_count: waypoints.length,
                total_length_meters: distanceMiles * 1609.34,
                segment_count: routeSegments.length,
                end_point_name: currentRouteTitle,
                metadata: {
                    preset_name: currentRouteTitle,
                    render_source: "official_geojson"
                }
            });
            document.getElementById("route-info").classList.remove("hidden");
            lastRouteLengthMeters = distanceMiles * 1609.34;
            const startNavBtn = document.getElementById("btn-start-nav");
            if (startNavBtn) {
                startNavBtn.style.display = "";
                startNavBtn.disabled = false;
            }
            updateSaveRouteButtonState();
            
        } catch (err) {
            console.error("Failed to load official route GeoJSON:", err);
            alert("Error loading official route file from public sources.");
        }
        return;
    }

    // Otherwise, unlock weights and use dynamic router
    lockWeights(false);
    currentWaypoints = (Array.isArray(waypoints) ? waypoints : [])
        .map(wp => createCanonicalWaypoint(wp))
        .filter(Boolean);

    const startLatLng = toLatLng(startCoords);
    const endLatLng = toLatLng(endCoords);

    // Set Start
    const markersDraggable = !isSharedRouteViewerActive;
    startMarker = createPinMarker(startLatLng, {
        draggable: markersDraggable,
        icon: createCustomIcon("green"),
        popupHtml: markersDraggable ? "<strong>Start Point</strong><br>Drag to move" : "<strong>Start Point</strong>"
    });
    setupMarkerEvents("start", startMarker);
    if (labels.startLabel) {
        updateRouteInputValue("start", labels.startLabel);
    } else {
        fetchNearestPlaceImmediately("start", startLatLng);
    }

    // Set Destination
    endMarker = createPinMarker(endLatLng, {
        draggable: markersDraggable,
        icon: createCustomIcon("red"),
        popupHtml: markersDraggable ? "<strong>Destination</strong><br>Drag to move" : "<strong>Destination</strong>"
    });
    setupMarkerEvents("end", endMarker);
    if (labels.endLabel) {
        updateRouteInputValue("end", labels.endLabel);
    } else {
        fetchNearestPlaceImmediately("end", endLatLng);
    }

    renderWaypointRows();
    syncWaypointMarkers();
    syncAutoRegion({
        force: true,
        preferTarget: "start",
        explicitCoords: startLatLng,
        preserveCamera: true
    });

    // Render official turn-by-turn directions if applicable
    renderTurnByTurn(routeType);
    updateRoutePlannerToolbarState();
    updateSaveRouteButtonState();

    // Trigger path calculation
    return calculateRoute({ skipFitBounds: Boolean(labels.skipFitBounds) });
}

function drawOfficialGeoJSON(data, routeType) {
    clearPolylines();
    const navSegments = [];
    const routeName = routeType === "b180" ? "Boulder Loops B-180" : "Boulder Loops B-360";
    const labelName = routeType === "b180" ? "B-180 Official Loop" : "B-360 Official Loop";
    const tooltipHtml = `<strong>${labelName}</strong><br>Exact path from public GIS sources`;

    const paths = collectGeoJsonLinePaths(data);
    const boundsPoints = [];
    const lineFeatures = [];
    const casingFeatures = [];

    paths.forEach((latLngLine, idx) => {
        const geoCoords = latLngCoordsToGeoJson(latLngLine);
        if (geoCoords.length < 2) return;
        latLngLine.forEach(pt => boundsPoints.push(pt));
        const feature = {
            type: "Feature",
            geometry: { type: "LineString", coordinates: geoCoords },
            properties: {
                featureId: `official-${idx}`,
                color: "#64ffda",
                name: labelName,
                tooltipHtml
            }
        };
        lineFeatures.push(feature);
        casingFeatures.push({
            type: "Feature",
            geometry: { type: "LineString", coordinates: geoCoords },
            properties: {}
        });
        routeSegments.push(feature);
        appendOfficialLineNavigationSegments(latLngLine, navSegments, routeName);
    });

    updateDynamicOverlaySource("routeCasing", "active-route-casing", {
        type: "FeatureCollection",
        features: casingFeatures
    });
    updateDynamicOverlaySource("routeSegments", "active-route-segments", {
        type: "FeatureCollection",
        features: lineFeatures
    });
    updateDynamicOverlaySource("routeCrossings", "active-route-crossings", EMPTY_FEATURE_COLLECTION);

    window.lastRouteSegments = navSegments;
    activeRouteBoundsPoints = boundsPoints;

    if (boundsPoints.length > 0) {
        fitMapToLatLngs(map, boundsPoints, getFitBoundsOptions());
    }
}

function appendOfficialLineNavigationSegments(line, segments, name) {
    for (let i = 0; i < line.length - 1; i++) {
        const from = line[i];
        const to = line[i + 1];
        segments.push({
            coords: [[from[0], from[1]], [to[0], to[1]]],
            type: "separated_path",
            name,
            length: getLatLngDistance(from[0], from[1], to[0], to[1]),
            multiplier: 1.0,
            bikestress: "None",
            offstreet_type: "official_loop",
            bicycles_allowed: "Yes",
            ebike_allowed: "Yes"
        });
    }
}

function lockWeights(lock) {
    const sliders = document.querySelectorAll("#sliders-container input[type='range']");
    const resetButton = document.getElementById("btn-reset");
    const weightsSection = document.getElementById("sec-weights-manager");
    
    sliders.forEach(slider => {
        slider.disabled = lock;
    });
    if (resetButton) {
        resetButton.disabled = lock;
    }
    
    if (lock) {
        weightsSection?.classList.add("weights-locked");
        if (weightsSection && !document.getElementById("weights-lock-msg")) {
            const msg = document.createElement("div");
            msg.id = "weights-lock-msg";
            msg.className = "lock-message";
            msg.innerHTML = `<i class="fa-solid fa-lock"></i> Sliders locked to official route paths`;
            const editor = document.getElementById("weights-editor-view");
            if (editor) editor.prepend(msg);
        }
    } else {
        weightsSection?.classList.remove("weights-locked");
        const msg = document.getElementById("weights-lock-msg");
        if (msg) msg.remove();
    }
}

function renderTurnByTurn(routeType, segments = null, legs = null, activeWaypoints = null) {
    const tbtContainer = document.getElementById("turn-by-turn-container");
    const tbtList = document.getElementById("turn-by-turn-list");
    
    if (!tbtContainer || !tbtList) return;
    
    let cues = [];
    if (routeType && OFFICIAL_CUES[routeType]) {
        cues = OFFICIAL_CUES[routeType].map(text => ({ text, isStopArrival: false }));
    } else if (segments && segments.length > 0) {
        cues = generateDynamicCues(segments, legs, activeWaypoints);
    }
    
    if (cues.length > 0) {
        tbtList.innerHTML = "";
        cues.forEach((cueObj, index) => {
            const text = typeof cueObj === "string" ? cueObj : cueObj.text;
            const isStop = Boolean(cueObj && typeof cueObj === "object" && cueObj.isStopArrival);
            const li = document.createElement("li");
            li.className = isStop ? "cue-item cue-stop-arrival" : "cue-item";
            li.innerHTML = `
                <span class="cue-number">${index + 1}</span>
                <span class="cue-text">${escapeHtml(text)}</span>
            `;
            tbtList.appendChild(li);
        });
        tbtContainer.classList.remove("hidden");
    } else {
        tbtContainer.classList.add("hidden");
        tbtList.innerHTML = "";
    }
}

// Calculate bearing in degrees between two coordinates
function getBearing(pt1, pt2) {
    if (!pt1 || !pt2) return 0;
    const lat1 = pt1[0] * Math.PI / 180;
    const lat2 = pt2[0] * Math.PI / 180;
    const dLon = (pt2[1] - pt1[1]) * Math.PI / 180;

    const y = Math.sin(dLon) * Math.cos(lat2);
    const x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dLon);
    return (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
}

// Format distance in a human-readable way (feet if < 0.1 mi, otherwise miles)
function formatDistance(meters) {
    const miles = meters / 1609.34;
    if (miles < 0.1) {
        const feet = Math.round(meters * 3.28084);
        const roundedFeet = Math.round(feet / 10) * 10;
        return `${roundedFeet > 0 ? roundedFeet : 10} ft`;
    } else {
        return `${miles.toFixed(2)} mi`;
    }
}

// Generate dynamic cues from route segments (with stop arrival milestones)
function generateDynamicCues(segments, legs = null, activeWaypoints = null) {
    if (!segments || segments.length === 0) return [];

    const hasLegs = Array.isArray(legs) && legs.length > 1 && Array.isArray(activeWaypoints);
    const buildCuesForSlice = (slice, isFirstLeg) => {
        if (!slice || slice.length === 0) return [];
        const grouped = [];
        slice.forEach(seg => {
            const last = grouped[grouped.length - 1];
            if (last && last.name === seg.name) {
                last.length += seg.length;
                if (seg.coords && seg.coords.length > 1) {
                    last.coords.push(seg.coords[1]);
                }
            } else {
                grouped.push({
                    name: seg.name || "Unnamed Path",
                    length: seg.length,
                    coords: seg.coords ? [...seg.coords] : []
                });
            }
        });

        const out = [];
        if (isFirstLeg) {
            out.push({ text: `Start your route heading on ${grouped[0].name}.`, isStopArrival: false });
        } else {
            out.push({ text: `Continue on ${grouped[0].name}.`, isStopArrival: false });
        }

        for (let i = 0; i < grouped.length - 1; i++) {
            const legA = grouped[i];
            const legB = grouped[i + 1];
            const coordsA = legA.coords;
            const ptA1 = coordsA[coordsA.length - 2] || coordsA[0];
            const ptA2 = coordsA[coordsA.length - 1];
            const bearingA = getBearing(ptA1, ptA2);

            const coordsB = legB.coords;
            const ptB1 = coordsB[0];
            const ptB2 = coordsB[1] || coordsB[0];
            const bearingB = getBearing(ptB1, ptB2);

            let diff = bearingB - bearingA;
            if (diff > 180) diff -= 360;
            if (diff < -180) diff += 360;

            let action = "Continue onto";
            if (diff > 45 && diff <= 135) action = "Turn right onto";
            else if (diff > 135) action = "Make a sharp right onto";
            else if (diff > 15 && diff <= 45) action = "Slight right onto";
            else if (diff < -45 && diff >= -135) action = "Turn left onto";
            else if (diff < -135) action = "Make a sharp left onto";
            else if (diff < -15 && diff >= -45) action = "Slight left onto";
            else action = "Go straight onto";

            out.push({ text: `Go for ${formatDistance(legA.length)}, then ${action} ${legB.name}.`, isStopArrival: false });
        }
        return out;
    };

    if (!hasLegs) {
        const cues = buildCuesForSlice(segments, true);
        const lastDistStr = formatDistance(segments.reduce((sum, s) => sum + (Number(s.length) || 0), 0));
        cues.push({ text: `Arrive at your destination (${lastDistStr} total).`, isStopArrival: true });
        return cues;
    }

    const cues = [];
    let stopNum = 0;
    let sliceStart = 0;
    let isFirst = true;
    legs.forEach((leg, i) => {
        const targetWp = activeWaypoints[i];
        const isLastLeg = i === legs.length - 1;
        if (isLastLeg || !targetWp || targetWp.kind !== "via") {
            const sliceEnd = Number(leg.segment_end) || segments.length;
            const legSlice = segments.slice(sliceStart, sliceEnd);
            cues.push(...buildCuesForSlice(legSlice, isFirst));
            isFirst = false;
            sliceStart = sliceEnd;
            if (!isLastLeg && targetWp) {
                stopNum += 1;
                const stopLabel = targetWp.name ? `Stop ${stopNum}: ${targetWp.name}` : `Stop ${stopNum}`;
                cues.push({ text: `Arrive at ${stopLabel}`, isStopArrival: true });
            } else {
                const endLabel = (document.getElementById("route-end-input")?.value || "").trim() || "your destination";
                cues.push({ text: `Arrive at ${endLabel}`, isStopArrival: true });
            }
        }
    });
    return cues;
}

let userGPSMarker = null;

// Multi-Region helper functions
function getMostSpecificNamedRegionForCoords(lat, lon) {
    const numLat = Number(lat);
    const numLon = Number(lon);
    if (!Number.isFinite(numLat) || !Number.isFinite(numLon)) return null;
    let bestId = null;
    let bestArea = Infinity;
    let bestOrder = Infinity;
    for (const [rId, config] of Object.entries(regionsConfig)) {
        const bbox = config?.bbox; // [min_lat, min_lon, max_lat, max_lon]
        if (!Array.isArray(bbox) || bbox.length !== 4) continue;
        if (numLat >= bbox[0] && numLat <= bbox[2] && numLon >= bbox[1] && numLon <= bbox[3]) {
            const area = Math.abs(bbox[2] - bbox[0]) * Math.abs(bbox[3] - bbox[1]);
            const order = Number.isFinite(Number(config?.display_order)) ? Number(config.display_order) : 999;
            if (area < bestArea || (area === bestArea && (order < bestOrder || (order === bestOrder && String(rId) < String(bestId))))) {
                bestArea = area;
                bestOrder = order;
                bestId = rId;
            }
        }
    }
    return bestId;
}

function isWithinUnifiedServiceBbox(lat, lon) {
    const numLat = Number(lat);
    const numLon = Number(lon);
    return (
        Number.isFinite(numLat) &&
        Number.isFinite(numLon) &&
        unifiedRoutingEnabled &&
        Array.isArray(serviceBbox) &&
        serviceBbox.length === 4 &&
        numLat >= serviceBbox[0] && numLat <= serviceBbox[2] &&
        numLon >= serviceBbox[1] && numLon <= serviceBbox[3]
    );
}

function getRegionForCoords(lat, lon) {
    const named = getMostSpecificNamedRegionForCoords(lat, lon);
    if (named) return named;
    if (isWithinUnifiedServiceBbox(lat, lon)) {
        return unifiedGraphId;
    }
    return null;
}

function resolveNamedRegionForCoords(lat, lon) {
    const numLat = Number(lat);
    const numLon = Number(lon);
    if (!Number.isFinite(numLat) || !Number.isFinite(numLon)) return null;
    const containing = getMostSpecificNamedRegionForCoords(numLat, numLon);
    if (containing) return containing;
    if (!isWithinUnifiedServiceBbox(numLat, numLon)) return null;

    // Coordinate is in a Front Range corridor between named bboxes: pick nearest named region.
    let bestId = null;
    let bestBboxDistSq = Infinity;
    let bestCenterDistSq = Infinity;
    let bestOrder = Infinity;
    for (const [rId, config] of Object.entries(regionsConfig)) {
        const bbox = config?.bbox;
        if (!Array.isArray(bbox) || bbox.length !== 4) continue;
        const clampedLat = Math.max(bbox[0], Math.min(bbox[2], numLat));
        const clampedLon = Math.max(bbox[1], Math.min(bbox[3], numLon));
        const dLat = numLat - clampedLat;
        const dLon = numLon - clampedLon;
        const bboxDistSq = dLat * dLat + dLon * dLon;
        const centerLat = Array.isArray(config.center) ? Number(config.center[0]) : (bbox[0] + bbox[2]) / 2;
        const centerLon = Array.isArray(config.center) ? Number(config.center[1]) : (bbox[1] + bbox[3]) / 2;
        const centerDistSq = (numLat - centerLat) ** 2 + (numLon - centerLon) ** 2;
        const order = Number.isFinite(Number(config?.display_order)) ? Number(config.display_order) : 999;
        if (
            bboxDistSq < bestBboxDistSq ||
            (bboxDistSq === bestBboxDistSq && (
                centerDistSq < bestCenterDistSq ||
                (centerDistSq === bestCenterDistSq && order < bestOrder)
            ))
        ) {
            bestBboxDistSq = bboxDistSq;
            bestCenterDistSq = centerDistSq;
            bestOrder = order;
            bestId = rId;
        }
    }
    return bestId;
}

function isWithinServiceArea(lat, lon) {
    return getRegionForCoords(lat, lon) !== null;
}

function syncRegionSelectorUI() {
    const activeName = regionsConfig[activeRegionId]?.name || activeRegionId;
    for (const selectId of ["region-select", "header-region-select"]) {
        const select = document.getElementById(selectId);
        if (!select) continue;
        const autoOption = select.querySelector(`option[value="${AUTO_REGION_OPTION_VALUE}"]`);
        if (autoOption) {
            autoOption.textContent = `Auto · ${activeName}`;
        }
        const desiredValue = regionSelectionMode === "auto" && autoOption ? AUTO_REGION_OPTION_VALUE : activeRegionId;
        if (select.value !== desiredValue) {
            select.value = desiredValue;
        }
    }
    const activeLabel = document.getElementById("active-region-label");
    if (activeLabel) activeLabel.textContent = activeName;
    const statusEl = document.getElementById("region-auto-status");
    if (statusEl) {
        if (regionSelectionMode === "manual") {
            statusEl.textContent = `Jumped to ${activeName}. Returns to Auto when you plan a route or locate yourself.`;
        } else if (autoRegionSource === "route") {
            statusEl.textContent = `Auto-selected from your route (${activeName}). Pick an area to jump the map.`;
        } else if (autoRegionSource === "location") {
            statusEl.textContent = `Auto-selected from your location (${activeName}). Pick an area to jump the map.`;
        } else if (autoRegionSource === "map") {
            statusEl.textContent = `Auto-selected from the map area (${activeName}). Pick an area to jump the map.`;
        } else {
            statusEl.textContent = "Automatically matches your location or active route. Pick an area to jump the map.";
        }
    }
}

function populateRegionSelector() {
    const selects = [
        document.getElementById("region-select"),
        document.getElementById("header-region-select"),
    ].filter(Boolean);
    if (!selects.length) return;
    const sortedRegions = Object.entries(regionsConfig).sort(([, a], [, b]) => {
        const orderA = Number.isFinite(Number(a?.display_order)) ? Number(a.display_order) : 999;
        const orderB = Number.isFinite(Number(b?.display_order)) ? Number(b.display_order) : 999;
        if (orderA !== orderB) return orderA - orderB;
        return String(a?.name || "").localeCompare(String(b?.name || ""));
    });
    selects.forEach((select) => {
        select.innerHTML = "";
        const autoOpt = document.createElement("option");
        autoOpt.value = AUTO_REGION_OPTION_VALUE;
        autoOpt.textContent = `Auto · ${regionsConfig[activeRegionId]?.name || "Auto"}`;
        select.appendChild(autoOpt);
        for (const [rId, config] of sortedRegions) {
            const opt = document.createElement("option");
            opt.value = rId;
            opt.textContent = config.name;
            select.appendChild(opt);
        }
        select.onchange = (e) => {
            if (e.target.value === AUTO_REGION_OPTION_VALUE) {
                enableAutoRegionSelection();
            } else {
                switchRegion(e.target.value, { manual: true });
            }
        };
    });
    syncRegionSelectorUI();
}

function enableAutoRegionSelection() {
    regionSelectionMode = "auto";
    sessionStorage.removeItem("active_routing_region");
    const hasRoute = Boolean(startMarker || endMarker || getActiveWaypointObjects().length > 0 || activePlanMapSource === "history");
    syncAutoRegion({ force: true, preserveCamera: hasRoute });
}

function recordUserLocationForRegion(lat, lon, { forceAuto = false, isNavigation = false, preferLocation = forceAuto, preserveCamera = true } = {}) {
    const numLat = Number(lat);
    const numLon = Number(lon);
    if (!Number.isFinite(numLat) || !Number.isFinite(numLon)) return false;
    lastKnownUserLocation = { lat: numLat, lng: numLon };
    return syncAutoRegion({ force: forceAuto, isNavigation, preferLocation, preserveCamera });
}

function syncAutoRegion({
    force = false,
    preferTarget = null,
    explicitCoords = null,
    explicitRegion = null,
    isNavigation = false,
    preferLocation = false,
    preserveCamera = true
} = {}) {
    if (preferTarget === "start" || preferTarget === "end" || preferTarget === "waypoint") {
        lastRouteRegionAnchor = preferTarget;
    }
    if (force) {
        regionSelectionMode = "auto";
        sessionStorage.removeItem("active_routing_region");
    }
    if (regionSelectionMode === "manual") {
        syncRegionSelectorUI();
        return false;
    }

    let resolvedRegion = null;
    let resolvedSource = "default";

    // 1. Live GPS during active navigation (or explicit Locate Me) follows the rider's location first.
    if ((isNavigation || preferLocation) && lastKnownUserLocation) {
        const navRegion = resolveNamedRegionForCoords(lastKnownUserLocation.lat, lastKnownUserLocation.lng);
        if (navRegion) {
            resolvedRegion = navRegion;
            resolvedSource = "location";
        }
    }

    // 2. Active route points take priority over ambient user location when planning/viewing a route.
    if (!resolvedRegion) {
        const startLL = startMarker ? getMarkerLatLng(startMarker) : null;
        const endLL = endMarker ? getMarkerLatLng(endMarker) : null;
        const wpCoords = getActiveWaypointObjects().map(wp => ({ lat: wp.lat, lng: wp.lon }));
        const anchor = preferTarget || lastRouteRegionAnchor;
        const routeCandidates = [];
        if (explicitCoords && Number.isFinite(Number(explicitCoords.lat)) && Number.isFinite(Number(explicitCoords.lng ?? explicitCoords.lon))) {
            routeCandidates.push({
                lat: Number(explicitCoords.lat),
                lng: Number(explicitCoords.lng ?? explicitCoords.lon)
            });
        }
        if (anchor === "end") {
            if (endLL) routeCandidates.push(endLL);
            if (startLL) routeCandidates.push(startLL);
            routeCandidates.push(...wpCoords);
        } else if (anchor === "waypoint") {
            routeCandidates.push(...wpCoords.slice().reverse());
            if (startLL) routeCandidates.push(startLL);
            if (endLL) routeCandidates.push(endLL);
        } else {
            if (startLL) routeCandidates.push(startLL);
            if (endLL) routeCandidates.push(endLL);
            routeCandidates.push(...wpCoords);
        }

        for (const candidate of routeCandidates) {
            const matched = resolveNamedRegionForCoords(candidate.lat, candidate.lng);
            if (matched) {
                resolvedRegion = matched;
                resolvedSource = "route";
                break;
            }
        }
        if (!resolvedRegion && explicitRegion && regionsConfig[explicitRegion]) {
            resolvedRegion = explicitRegion;
            resolvedSource = "route";
        }
    }

    // 3. User location when no route is active.
    if (!resolvedRegion && lastKnownUserLocation) {
        const locRegion = resolveNamedRegionForCoords(lastKnownUserLocation.lat, lastKnownUserLocation.lng);
        if (locRegion) {
            resolvedRegion = locRegion;
            resolvedSource = "location";
        }
    }

    // 4. Map viewport center when browsing without a route or in-area GPS fix.
    if (!resolvedRegion && map && typeof map.getCenter === "function") {
        const center = map.getCenter();
        if (center && Number.isFinite(center.lat) && Number.isFinite(center.lng)) {
            const mapRegion = resolveNamedRegionForCoords(center.lat, center.lng);
            if (mapRegion) {
                resolvedRegion = mapRegion;
                resolvedSource = "map";
            }
        }
    }

    if (!resolvedRegion) {
        resolvedRegion = regionsConfig[defaultRegionId] ? defaultRegionId : activeRegionId;
        resolvedSource = "default";
    }

    autoRegionSource = resolvedSource;
    if (resolvedRegion && regionsConfig[resolvedRegion] && resolvedRegion !== activeRegionId) {
        switchRegion(resolvedRegion, {
            manual: false,
            preserveCamera,
            preserveRouteState: resolvedSource === "route"
        });
        return true;
    }
    syncRegionSelectorUI();
    return false;
}

window.onNavigationLocationUpdate = function(lat, lng) {
    recordUserLocationForRegion(lat, lng, { isNavigation: true, preserveCamera: true });
};

let initialRegionLookupPromise = null;

function selectInitialRegionFromLocation() {
    return new Promise(async (resolve) => {
        const startGeneration = regionSwitchGeneration;
        let settled = false;
        let safetyTimer = null;
        const finish = (coordsOrNull) => {
            if (settled) return;
            settled = true;
            if (safetyTimer) {
                clearTimeout(safetyTimer);
                safetyTimer = null;
            }
            if (coordsOrNull && Number.isFinite(coordsOrNull.lat) && Number.isFinite(coordsOrNull.lng)) {
                lastKnownUserLocation = coordsOrNull;
            }
            const userOrRouteTookOver =
                regionSwitchGeneration !== startGeneration ||
                regionSelectionMode === "manual" ||
                hasIncomingSharedRoute ||
                isViewingSharedRoute ||
                Boolean(startMarker) ||
                Boolean(endMarker);
            if (!userOrRouteTookOver && coordsOrNull) {
                const exactRegionId = getMostSpecificNamedRegionForCoords(coordsOrNull.lat, coordsOrNull.lng);
                const regionId = exactRegionId || resolveNamedRegionForCoords(coordsOrNull.lat, coordsOrNull.lng);
                if (regionId) {
                    autoRegionSource = "location";
                    const isCorridorFallback = !exactRegionId;
                    if (regionId !== activeRegionId) {
                        switchRegion(regionId, { manual: false, preserveCamera: isCorridorFallback });
                    } else {
                        syncRegionSelectorUI();
                    }
                    if (isCorridorFallback && map && typeof map.easeTo === "function") {
                        map.easeTo({ center: [coordsOrNull.lng, coordsOrNull.lat], zoom: ZOOM_LEVEL, duration: 500 });
                    }
                }
            }
            resolve();
        };
        if (!navigator.geolocation || hasSharedRouteQueryParams()) {
            finish(null);
            return;
        }
        // Only query geolocation silently during startup if permission is already granted;
        // otherwise avoid firing an unsolicited prompt before the welcome modal.
        let alreadyGranted = false;
        if (navigator.permissions && navigator.permissions.query) {
            try {
                const status = await navigator.permissions.query({ name: "geolocation" });
                alreadyGranted = status.state === "granted";
            } catch (_) {
                alreadyGranted = localStorage.getItem("geolocation_granted") === "true";
            }
        } else {
            alreadyGranted = localStorage.getItem("geolocation_granted") === "true";
        }
        if (!alreadyGranted) {
            finish(null);
            return;
        }
        safetyTimer = setTimeout(() => finish(null), 3000);
        try {
            navigator.geolocation.getCurrentPosition(
                (position) => {
                    recordFreshBrowserPosition(position, { highAccuracy: false });
                    finish({ lat: position.coords.latitude, lng: position.coords.longitude });
                },
                () => finish(null),
                { enableHighAccuracy: false, maximumAge: 300000, timeout: 2500 }
            );
        } catch (_) {
            finish(null);
        }
    });
}

function switchRegion(regionId, { manual = false, preserveCamera = false, preserveRouteState = false } = {}) {
    if (!regionsConfig[regionId]) {
        if (unifiedRoutingEnabled && regionId === unifiedGraphId) {
            if (unifiedResourcesLoaded) {
                // Corridor coordinates keep the current named map area
                // without clearing active routes or markers.
                return;
            }
            regionId = regionsConfig[activeRegionId] ? activeRegionId : defaultRegionId;
            if (!regionsConfig[regionId]) return;
        } else {
            return;
        }
    }
    regionSwitchGeneration += 1;
    activeRegionId = regionId;
    regionSelectionMode = manual ? "manual" : "auto";
    if (manual) {
        sessionStorage.setItem("active_routing_region", regionId);
    }
    syncRegionSelectorUI();
    
    if (!unifiedRoutingEnabled && !preserveRouteState) {
        // Clear map state when regions use isolated graphs
        if (startMarker) {
            removeMapMarker(startMarker);
            startMarker = null;
        }
        if (endMarker) {
            removeMapMarker(endMarker);
            endMarker = null;
        }
        const startInput = document.getElementById("route-start-input");
        if (startInput) startInput.value = "";
        const endInput = document.getElementById("route-end-input");
        if (endInput) endInput.value = "";
        clearWaypoints();
        Object.values(autocompleteAbortControllers).forEach(controller => controller.abort());
        autocompleteAbortControllers = {};
        
        clearPolylines();
        const routeInfo = document.getElementById("route-info");
        if (routeInfo) routeInfo.classList.add("hidden");
        activeSavedRouteId = null;
        lastRouteLengthMeters = null;
        updateSaveRouteButtonState();
    }

    if (!unifiedRoutingEnabled || !unifiedResourcesLoaded) {
        syncOfficialBikeRoutesVisibility();
        
        // Reset crossings
        loadCrossings(regionSwitchGeneration);
        if (unifiedRoutingEnabled) {
            unifiedResourcesLoaded = true;
        }
    }

    // Always reload playgrounds scoped to the active region/town
    playgroundPlaces = [];
    playgroundPlacesRegion = null;
    playgroundLoadPromise = null;
    loadPlaygrounds(regionSwitchGeneration);
    
    // Render presets (in unified mode, all areas + cross-corridor routes are available)
    renderPresets(regionId);
    
    // Fit bounds to region bbox unless preserving an explicit deep-link camera view
    const bbox = regionsConfig[regionId].bbox; // [min_lat, min_lon, max_lat, max_lon]
    if (!preserveCamera && map && Array.isArray(bbox) && bbox.length === 4) {
        map.fitBounds(
            [[bbox[1], bbox[0]], [bbox[3], bbox[2]]],
            { padding: 24, duration: 500 }
        );
    }

    console.log(`Switched active routing area to: ${regionId}`);
}

function renderPresets(regionId) {
    const presetList = document.getElementById("preset-list");
    if (!presetList) return;
    presetList.innerHTML = "";
    
    const allowedRouteTypes = new Set(["b180", "b360", "broomfield_loop", "us36_corridor"]);
    const filteredPresets = allPresets.filter(p => {
        if (!allowedRouteTypes.has(p.route_type)) {
            return false;
        }
        if (unifiedRoutingEnabled) {
            return true;
        }
        if (p.region && p.region !== regionId) return false;
        return !p.region && p.start?.length === 2 ? getRegionForCoords(p.start[0], p.start[1]) === regionId : true;
    });
    if (unifiedRoutingEnabled) {
        filteredPresets.sort((a, b) => {
            const rank = (preset) => {
                if (preset.region === regionId) return 0;
                if (preset.region === unifiedGraphId) return 1;
                return 2;
            };
            return rank(a) - rank(b);
        });
    }
    
    filteredPresets.forEach(p => {
        const btn = document.createElement("button");
        btn.className = "preset-item";
        btn.setAttribute("data-start", p.start.join(","));
        btn.setAttribute("data-end", p.end.join(","));
        if (p.waypoints && p.waypoints.length > 0) {
            btn.setAttribute(
                "data-waypoints",
                p.waypoints
                    .filter(wp => wp && typeof wp === "object" && Number.isFinite(Number(wp.lat)) && Number.isFinite(Number(wp.lon)))
                    .map(wp => `${wp.lat},${wp.lon}`)
                    .join(";")
            );
        }
        if (p.route_type) {
            btn.setAttribute("data-route-type", p.route_type);
        }

        const icon = p.route_type ? '<i class="fa-solid fa-arrows-spin"></i> ' : '';
        btn.innerHTML = `
            <span class="preset-name">${icon}${p.name}</span>
            <span class="preset-desc">${p.desc}</span>
        `;
        
        btn.addEventListener("click", () => {
            clearSharedRouteViewState();
            document.querySelectorAll(".preset-item").forEach(el => el.classList.remove("active"));
            btn.classList.add("active");

            const presetName = p.name;
            let startName = "Cedar Ave";
            if (presetName.includes("➔")) {
                startName = presetName.split("➔")[0].trim();
            } else if (p.route_type === "us36_corridor") {
                startName = "Table Mesa (US-36 Bikeway)";
            } else if (presetName.includes("Loop") || presetName.includes("Tour")) {
                startName = presetName.includes("Boulder") ? "Valmont Park" : "Broomfield Commons";
            }
            updatePlaygroundStartText(startName);

            if (allowedRouteTypes.has(p.route_type)) {
                sendAnalyticsEvent("/api/analytics/route-event", {
                    event_type: "official_route_selected",
                    route_type: p.route_type,
                    start_lat: p.start[0],
                    start_lon: p.start[1],
                    end_lat: p.end[0],
                    end_lon: p.end[1],
                    waypoint_count: p.waypoints ? p.waypoints.length : 0,
                    end_point_name: presetName,
                    metadata: {
                        preset_name: presetName
                    }
                });
                switchAppSection("plan");
            }
            loadPresetRoute(p.start, p.end, p.waypoints || [], p.route_type, presetName);
        });
        
        presetList.appendChild(btn);
    });
}


let toastHideTimer = null;

// Sleek Toast Notification
function showToast(message) {
    let toast = document.getElementById('nav-toast');
    if (!toast) {
        toast = document.createElement('div');
        toast.id = 'nav-toast';
        toast.className = 'nav-toast';
        document.body.appendChild(toast);
    }
    toast.textContent = message;
    toast.classList.add('visible');
    if (toastHideTimer) clearTimeout(toastHideTimer);
    toastHideTimer = setTimeout(() => {
        toast.classList.remove('visible');
        toastHideTimer = null;
    }, 4500);
}

// Dynamic update of the playgrounds start location text
function updatePlaygroundStartText(text) {
    const titleEl = document.getElementById("playground-start-title");
    const descEl = document.getElementById("playground-start-desc");
    if (titleEl) titleEl.textContent = text;
    if (descEl) descEl.textContent = text;
}

// Show user GPS dot with pulsing animation on MapLibre map
function showUserGPSDot(lat, lon) {
    if (userGPSMarker) {
        removeMapMarker(userGPSMarker);
    }
    const dotEl = document.createElement("div");
    dotEl.className = "nav-user-marker";
    dotEl.style.pointerEvents = "none";
    dotEl.style.zIndex = "9999";
    dotEl.innerHTML = `
        <div class="nav-user-dot-outer">
            <div class="nav-user-dot-inner"></div>
        </div>
    `;
    userGPSMarker = new maplibregl.Marker({
        element: dotEl,
        anchor: "center"
    })
        .setLngLat([lon, lat])
        .addTo(map);
}

// Dismiss welcome modal with a smooth fade-out transition
function dismissWelcomeModal() {
    const overlay = document.getElementById("welcome-modal-overlay");
    if (!overlay) return;
    overlay.classList.add("fade-out");
    setTimeout(() => {
        overlay.classList.add("hidden");
    }, 400);
}

function isGeolocationPermissionDenied(error) {
    return Boolean(error) && error.code === (error.PERMISSION_DENIED || 1);
}

function isGeolocationPositionUnavailable(error) {
    return Boolean(error) && error.code === (error.POSITION_UNAVAILABLE || 2);
}

function isGeolocationTimeout(error) {
    return Boolean(error) && error.code === (error.TIMEOUT || 3);
}

function isDebugOrSimSearch() {
    try {
        const params = new URLSearchParams(typeof window !== "undefined" ? (window.location?.search || "") : "");
        return params.has("debug") || params.has("sim");
    } catch (_) {
        return false;
    }
}

function getActiveMockGeolocationState() {
    if (!isDebugOrSimSearch()) return "default";
    return localStorage.getItem("mock_geolocation_state") || "default";
}

let lastFreshBrowserPosition = null;
let lastFreshBrowserPositionHighAccuracy = false;

function recordFreshBrowserPosition(position, { highAccuracy = false } = {}) {
    if (!position || !position.coords) return;
    if (!highAccuracy) return;
    const accuracy = Number(position.coords.accuracy);
    if (Number.isFinite(accuracy) && accuracy > 75) return;
    const posTs = Number(position.timestamp);
    if (!Number.isFinite(posTs) || posTs <= 0) return;
    lastFreshBrowserPosition = position;
    lastFreshBrowserPositionHighAccuracy = true;
}

function getRecentBrowserPosition(maxAgeMs = 15000) {
    if (!lastFreshBrowserPosition || !lastFreshBrowserPositionHighAccuracy) return null;
    const posTs = Number(lastFreshBrowserPosition.timestamp);
    if (!Number.isFinite(posTs) || (Date.now() - posTs) > maxAgeMs) return null;
    return lastFreshBrowserPosition;
}

function formatGeolocationDiagnostic(error, permissionState = null) {
    const parts = [];
    if (error) {
        let label = "Unknown error";
        if (isGeolocationPermissionDenied(error)) label = "Permission denied (code 1)";
        else if (isGeolocationPositionUnavailable(error)) label = "Position unavailable (code 2)";
        else if (isGeolocationTimeout(error)) label = "Timed out (code 3)";
        const rawMsg = typeof error.message === "string" ? error.message.trim() : "";
        parts.push(rawMsg ? `${label}: ${rawMsg}` : label);
    }
    if (permissionState) {
        parts.push(`Browser permission state: ${permissionState}`);
    }
    return parts.join(" · ");
}

function callSingleBrowserPosition(onSuccess, onError, options, { armWatchdogImmediately = false } = {}) {
    let settled = false;
    let safetyTimer = null;
    const timeoutMs = Number.isFinite(Number(options?.timeout)) ? Number(options.timeout) : 10000;
    const highAccuracy = Boolean(options?.enableHighAccuracy);

    const armSafetyTimer = () => {
        if (settled || safetyTimer !== null) return;
        // Guard against iOS Safari/WebKit silently stalling getCurrentPosition callbacks
        // when permission is already decided (never while awaiting an interactive prompt).
        safetyTimer = setTimeout(() => {
            if (settled) return;
            settled = true;
            safetyTimer = null;
            onError({
                code: 3,
                message: "Browser location request did not respond in time.",
                PERMISSION_DENIED: 1,
                POSITION_UNAVAILABLE: 2,
                TIMEOUT: 3
            });
        }, timeoutMs + 2500);
    };

    const finishSuccess = (pos) => {
        if (settled) return;
        settled = true;
        if (safetyTimer !== null) {
            clearTimeout(safetyTimer);
            safetyTimer = null;
        }
        recordFreshBrowserPosition(pos, { highAccuracy });
        onSuccess(pos);
    };

    const finishError = (err) => {
        if (settled) return;
        settled = true;
        if (safetyTimer !== null) {
            clearTimeout(safetyTimer);
            safetyTimer = null;
        }
        onError(err);
    };

    // Invoke getCurrentPosition synchronously first so iOS Safari preserves user-gesture activation.
    try {
        navigator.geolocation.getCurrentPosition(finishSuccess, finishError, options);
    } catch (err) {
        finishError({
            code: 2,
            message: err?.message || "Geolocation call failed.",
            PERMISSION_DENIED: 1,
            POSITION_UNAVAILABLE: 2,
            TIMEOUT: 3
        });
        return;
    }

    if (armWatchdogImmediately) {
        armSafetyTimer();
    } else if (navigator.permissions && navigator.permissions.query) {
        navigator.permissions.query({ name: "geolocation" }).then((status) => {
            if (status && status.state !== "prompt") {
                armSafetyTimer();
            }
        }).catch(() => {
            if (localStorage.getItem("geolocation_granted") === "true") {
                armSafetyTimer();
            }
        });
    } else if (localStorage.getItem("geolocation_granted") === "true") {
        armSafetyTimer();
    }
}

// Request current browser position with automatic low-accuracy fallback and stall guard.
// Desktop/laptop browsers and indoor mobile Safari sessions often fail or time out when
// enableHighAccuracy: true is requested without a fresh GPS lock, while enableHighAccuracy: false
// succeeds via Wi-Fi / OS location services.
function requestBrowserPosition(onSuccess, onError, options = {}) {
    if (!("geolocation" in navigator) || !navigator.geolocation) {
        onError({ code: 2, message: "Geolocation is not supported by this browser.", PERMISSION_DENIED: 1, POSITION_UNAVAILABLE: 2, TIMEOUT: 3 });
        return;
    }

    const {
        fallbackMaximumAge = 300000,
        fallbackTimeout = 12000,
        ...geoOptions
    } = options;

    const highAccuracyOptions = {
        enableHighAccuracy: true,
        maximumAge: 10000,
        timeout: 8000,
        ...geoOptions
    };
    const mockState = getActiveMockGeolocationState();

    callSingleBrowserPosition(
        onSuccess,
        (error) => {
            if (
                highAccuracyOptions.enableHighAccuracy &&
                mockState === "default" &&
                (isGeolocationPositionUnavailable(error) || isGeolocationTimeout(error))
            ) {
                console.warn("[Location] High-accuracy lookup failed, retrying with network/cached position:", error.code, error.message);
                callSingleBrowserPosition(
                    onSuccess,
                    onError,
                    {
                        enableHighAccuracy: false,
                        maximumAge: fallbackMaximumAge,
                        timeout: fallbackTimeout
                    },
                    { armWatchdogImmediately: true }
                );
                return;
            }
            onError(error);
        },
        highAccuracyOptions
    );
}

async function syncGeolocationPermissionState() {
    if (!(navigator.permissions && navigator.permissions.query)) return null;
    try {
        const status = await navigator.permissions.query({ name: 'geolocation' });
        if (status.state === 'granted') {
            localStorage.setItem("geolocation_granted", "true");
            localStorage.removeItem("geolocation_denied");
        } else if (status.state === 'denied') {
            localStorage.setItem("geolocation_denied", "true");
            localStorage.removeItem("geolocation_granted");
        } else {
            localStorage.removeItem("geolocation_denied");
            localStorage.removeItem("geolocation_granted");
        }
        if (typeof updateLocateButtonVisuals === "function") {
            updateLocateButtonVisuals();
        }
        return status.state;
    } catch (_) {
        return null;
    }
}

// Check if we should show the welcome modal based on permissions or localStorage
async function checkExistingPermission() {
    if (navigator.permissions && navigator.permissions.query) {
        try {
            const status = await navigator.permissions.query({ name: 'geolocation' });
            if (status.state === 'granted') {
                localStorage.setItem("geolocation_granted", "true");
                localStorage.removeItem("geolocation_denied");
                if (typeof updateLocateButtonVisuals === "function") updateLocateButtonVisuals();
                return false;
            }
            if (status.state === 'denied') {
                localStorage.setItem("geolocation_denied", "true");
                localStorage.removeItem("geolocation_granted");
                if (typeof updateLocateButtonVisuals === "function") updateLocateButtonVisuals();
                return false;
            }
            // Permission is 'prompt': clear stale flags from earlier sessions and show the welcome modal
            localStorage.removeItem("geolocation_denied");
            localStorage.removeItem("geolocation_granted");
            if (typeof updateLocateButtonVisuals === "function") updateLocateButtonVisuals();
            return true;
        } catch (e) {
            console.warn("Permissions API query for geolocation is not supported or failed:", e);
        }
    }

    // Fallback to checking localStorage flags when Permissions API is unavailable
    if (localStorage.getItem("geolocation_denied") === "true") {
        return false;
    }
    const hasGrantedBefore = localStorage.getItem("geolocation_granted") === "true";
    return !hasGrantedBefore;
}

// Automatically locate the user in the background (used when permission was already granted)
async function autoLocateUser() {
    const mockState = getActiveMockGeolocationState();
    if (mockState === "default" && !window.isSecureContext) {
        prepopulatePoints();
        return;
    }
    showToast("Locating your starting position...");

    if (initialRegionLookupPromise) {
        try {
            await initialRegionLookupPromise;
        } catch (_) {
            // Continue even if startup region lookup failed
        }
    }

    const applyAutoLocatedPosition = (position) => {
        const lat = position.coords.latitude;
        const lon = position.coords.longitude;

        // Keep the flag updated
        localStorage.setItem("geolocation_granted", "true");
        localStorage.removeItem("geolocation_denied");
        updateLocateButtonVisuals();

        const matchedRegion = resolveNamedRegionForCoords(lat, lon);
        if (matchedRegion) {
            recordUserLocationForRegion(lat, lon, { forceAuto: true, preserveCamera: true });
            map.easeTo({ center: [lon, lat], zoom: 15, duration: 500 });

            if (startMarker) {
                removeMapMarker(startMarker);
            }

            startMarker = createPinMarker([lat, lon], {
                draggable: true,
                icon: createCustomIcon("green"),
                popupHtml: "<strong>Start Point (Your Location)</strong><br>Drag to adjust starting position",
                openPopup: true
            });
            setupMarkerEvents("start", startMarker);
            fetchNearestPlaceImmediately("start", getMarkerLatLng(startMarker));

            showUserGPSDot(lat, lon);
            updatePlaygroundStartText("Current Location");
            showToast("Start point set to your location.");
        } else {
            showToast("Your location is outside our routing zones. Loading demo route instead.");
            prepopulatePoints();
        }
    };

    const cachedFresh = mockState === "default" ? getRecentBrowserPosition(15000) : null;
    if (cachedFresh) {
        applyAutoLocatedPosition(cachedFresh);
        return;
    }
    
    if ("geolocation" in navigator) {
        requestBrowserPosition(
            applyAutoLocatedPosition,
            (error) => {
                console.warn("Auto-location failed:", error.code, error.message);
                // Clear the granted flag if it failed due to permission revoking
                if (isGeolocationPermissionDenied(error)) {
                    localStorage.removeItem("geolocation_granted");
                    localStorage.setItem("geolocation_denied", "true");
                    updateLocateButtonVisuals();
                }
                prepopulatePoints();
            },
            {
                enableHighAccuracy: true,
                maximumAge: 10000,
                timeout: 8000
            }
        );
    } else {
        prepopulatePoints();
    }
}

// Request location permission and center map (used when user interacts with modal)
function requestLocation() {
    const mockState = getActiveMockGeolocationState();
    if (mockState === "default" && !window.isSecureContext) {
        dismissWelcomeModal();
        showToast("Insecure Context: Geolocation is disabled on HTTP. Please use HTTPS.");
        prepopulatePoints();
        return;
    }
    const overlay = document.getElementById("welcome-modal-overlay");
    if ("geolocation" in navigator) {
        requestBrowserPosition(
            (position) => {
                const lat = position.coords.latitude;
                const lon = position.coords.longitude;

                dismissWelcomeModal();
                
                // Store success state in localStorage
                localStorage.setItem("geolocation_granted", "true");
                localStorage.removeItem("geolocation_denied");
                updateLocateButtonVisuals();

                const matchedRegion = resolveNamedRegionForCoords(lat, lon);
                if (matchedRegion) {
                    recordUserLocationForRegion(lat, lon, { forceAuto: true, preserveCamera: true });
                    map.easeTo({ center: [lon, lat], zoom: 15, duration: 500 });
                    
                    if (startMarker) {
                        removeMapMarker(startMarker);
                    }
                    
                    startMarker = createPinMarker([lat, lon], {
                        draggable: true,
                        icon: createCustomIcon("green"),
                        popupHtml: "<strong>Start Point (Your Location)</strong><br>Drag to adjust starting position",
                        openPopup: true
                    });
                    setupMarkerEvents("start", startMarker);
                    fetchNearestPlaceImmediately("start", getMarkerLatLng(startMarker));

                    showUserGPSDot(lat, lon);
                    updatePlaygroundStartText("Current Location");

                    showToast("Starting point set to your location. Click on the map to set a destination!");
                } else {
                    showToast("Your location is outside our routing zones. Loading demo route instead.");
                    prepopulatePoints();
                }
            },
            (error) => {
                console.warn("Geolocation request failed:", error.code, error.message);
                dismissWelcomeModal();
                
                // Store denied state if blocked
                if (isGeolocationPermissionDenied(error)) {
                    localStorage.setItem("geolocation_denied", "true");
                    localStorage.removeItem("geolocation_granted");
                    updateLocateButtonVisuals();
                    
                    // Show settings instructions helper modal
                    showLocationSettingsModal(error);
                }
                
                let errorMsg = "Location access denied. Loading demo route.";
                if (isGeolocationTimeout(error)) {
                    errorMsg = "Location request timed out. Loading demo route.";
                } else if (isGeolocationPositionUnavailable(error)) {
                    errorMsg = "Location unavailable. Loading demo route.";
                }
                
                showToast(errorMsg);
                prepopulatePoints();
            },
            {
                enableHighAccuracy: true,
                maximumAge: 10000,
                timeout: 8000
            }
        );
    } else {
        dismissWelcomeModal();
        showToast("Geolocation is not supported by this browser. Loading demo route.");
        prepopulatePoints();
    }
}

// Show the custom location settings instructions modal and auto-select browser tab
function showLocationSettingsModal(error = null) {
    const settingsModal = document.getElementById("location-settings-modal");
    if (settingsModal) {
        // Detect mobile platform to preset correct tab
        const userAgent = navigator.userAgent || navigator.vendor || window.opera;
        const iosTab = document.querySelector("#location-settings-modal .tab-btn[data-tab='ios']");
        const androidTab = document.querySelector("#location-settings-modal .tab-btn[data-tab='android']");
        
        if (/iPad|iPhone|iPod/.test(userAgent) && !window.MSStream) {
            if (iosTab) iosTab.click();
        } else if (/Android/.test(userAgent)) {
            if (androidTab) androidTab.click();
        }

        const diagEl = document.getElementById("location-settings-diagnostic");
        if (diagEl) {
            const initialDiag = formatGeolocationDiagnostic(error);
            if (initialDiag) {
                diagEl.textContent = initialDiag;
                diagEl.classList.remove("hidden");
            } else {
                diagEl.textContent = "";
                diagEl.classList.add("hidden");
            }
            if (navigator.permissions && navigator.permissions.query) {
                navigator.permissions.query({ name: "geolocation" }).then((status) => {
                    const updatedDiag = formatGeolocationDiagnostic(error, status?.state || null);
                    if (updatedDiag) {
                        diagEl.textContent = updatedDiag;
                        diagEl.classList.remove("hidden");
                    }
                }).catch(() => {});
            }
        }
        
        settingsModal.classList.remove("hidden");
    }
}

// On-demand geolocation request flow
function onDemandLocate(isRetry = false) {
    const initialSection = activeAppSection;
    const locateBtn = document.getElementById("btn-locate-map");
    const settingsModal = document.getElementById("location-settings-modal");
    
    if (locateBtn) {
        locateBtn.classList.add("locating");
    }
    
    const mockState = getActiveMockGeolocationState();
    if (mockState === "default" && !window.isSecureContext) {
        showToast("Insecure Context: Geolocation is disabled on HTTP. Please use HTTPS or localhost.");
        if (locateBtn) locateBtn.classList.remove("locating");
        return;
    }
    
    showToast(isRetry ? "Checking permissions..." : "Acquiring location...");

    if ("geolocation" in navigator) {
        requestBrowserPosition(
            (position) => {
                const lat = position.coords.latitude;
                const lon = position.coords.longitude;

                if (locateBtn) locateBtn.classList.remove("locating");
                if (settingsModal) settingsModal.classList.add("hidden");
                
                // Store success state
                localStorage.setItem("geolocation_granted", "true");
                localStorage.removeItem("geolocation_denied");
                updateLocateButtonVisuals();

                const matchedRegion = resolveNamedRegionForCoords(lat, lon);
                if (matchedRegion) {
                    recordUserLocationForRegion(lat, lon, { forceAuto: true, preserveCamera: true });
                    map.easeTo({ center: [lon, lat], zoom: 15, duration: 500 });
                    
                    if (startMarker) {
                        removeMapMarker(startMarker);
                    }
                    if (activeAppSection === initialSection) {
                        ensurePlanSurfaceVisible();
                    }
                    document.querySelectorAll(".preset-item.active").forEach(preset => preset.classList.remove("active"));
                    clearWaypoints();
                    lockWeights(false);
                    activeSavedRouteId = null;
                    activeOfficialRouteType = null;
                    clearSharedRouteViewState();
                    
                    startMarker = createPinMarker([lat, lon], {
                        draggable: true,
                        icon: createCustomIcon("green"),
                        popupHtml: "<strong>Start Point (Your Location)</strong><br>Drag to adjust starting position",
                        openPopup: true
                    });
                    setupMarkerEvents("start", startMarker);
                    fetchNearestPlaceImmediately("start", getMarkerLatLng(startMarker));

                    showUserGPSDot(lat, lon);
                    updatePlaygroundStartText("Current Location");
                    
                    // Re-calculate route if endMarker is set
                    if (endMarker) {
                        calculateRoute();
                    }

                    showToast("Start point set to your location.");
                } else {
                    map.easeTo({ center: [lon, lat], zoom: 15, duration: 500 });
                    showToast("Your location is outside our routing zones. Location dot shown.");
                    showUserGPSDot(lat, lon);
                }
            },
            (error) => {
                console.warn("[Location] On-demand locate failed:", error.code, error.message);
                if (locateBtn) locateBtn.classList.remove("locating");
                
                if (isGeolocationPermissionDenied(error)) {
                    localStorage.setItem("geolocation_denied", "true");
                    localStorage.removeItem("geolocation_granted");
                    updateLocateButtonVisuals();
                    
                    // Show settings instructions helper modal
                    showLocationSettingsModal(error);
                    showToast("Location permission denied. Check Safari & iPhone Location Services.");
                } else {
                    let errorMsg = "Could not acquire location.";
                    if (isGeolocationTimeout(error)) {
                        errorMsg = "Location request timed out. Try again or tap the map.";
                    } else if (isGeolocationPositionUnavailable(error)) {
                        errorMsg = "Location unavailable. Check browser/OS Location Services.";
                    }
                    showToast(errorMsg);
                }
            },
            {
                enableHighAccuracy: true,
                maximumAge: 10000,
                timeout: 8000
            }
        );
    } else {
        if (locateBtn) locateBtn.classList.remove("locating");
        showToast("Geolocation is not supported by your browser.");
    }
}

// Initialize welcome modal event listeners and display flow
function initWelcomeModal() {
    const overlay = document.getElementById("welcome-modal-overlay");
    const btnUseLocation = document.getElementById("btn-use-location");
    const btnUseDemo = document.getElementById("btn-use-demo");
    const loadingEl = document.getElementById("location-loading");
    const actionsEl = document.querySelector(".welcome-modal-actions");

    if (!overlay) return;

    // Check if we should bypass the welcome modal
    checkExistingPermission().then((shouldShow) => {
        if (shouldShow) {
            // Show welcome modal (starts hidden by default in HTML to prevent layouts flashing)
            overlay.classList.remove("hidden");
        } else {
            // Bypass modal: check if we should auto-locate or just load demo
            const hasGrantedBefore = localStorage.getItem("geolocation_granted") === "true";
            
            if (navigator.permissions && navigator.permissions.query) {
                navigator.permissions.query({ name: 'geolocation' }).then((status) => {
                    if (status.state === 'granted') {
                        autoLocateUser();
                    } else {
                        prepopulatePoints();
                    }
                }).catch(() => {
                    if (hasGrantedBefore) {
                        autoLocateUser();
                    } else {
                        prepopulatePoints();
                    }
                });
            } else {
                if (hasGrantedBefore) {
                    autoLocateUser();
                } else {
                    prepopulatePoints();
                }
            }
        }
    });

    // "Explore Demo Tour" click handler
    btnUseDemo.addEventListener("click", () => {
        dismissWelcomeModal();
        prepopulatePoints();
    });

    // "Use Current Location" click handler
    btnUseLocation.addEventListener("click", () => {
        // Toggle view to loading state
        if (actionsEl) actionsEl.classList.add("hidden");
        if (loadingEl) loadingEl.classList.remove("hidden");

        requestLocation();
    });
}

// Prepopulate map with specific start and end coordinates by loading the first preset
function prepopulatePoints() {
    // Automatically trigger click on the first preset item to load default coordinates
    const firstPreset = document.querySelector(".preset-item");
    if (firstPreset) {
        firstPreset.click();
    }
}

// Fetch crossings and cache them on load
async function loadCrossings(generation = regionSwitchGeneration) {
    const regionId = unifiedRoutingEnabled ? unifiedGraphId : activeRegionId;
    try {
        const response = await fetch(`${API_BASE}/api/crossings?region=${regionId}`);
        const crossings = await response.json();
        if (!unifiedRoutingEnabled && (generation !== regionSwitchGeneration || regionId !== activeRegionId)) return;
        allCrossings = crossings;
        console.log(`Loaded ${allCrossings.length} crossing signals for dynamic route display.`);
        if (activeRouteCrossingSegments && activeRouteCrossingSegments.length > 0) {
            showCrossingsNearRoute(activeRouteCrossingSegments);
        }
    } catch (err) {
        console.error("Failed to load crossings:", err);
    }
}

function filterPlaygroundsForRegion(playgrounds, regionId) {
    if (!regionId || !regionsConfig[regionId]) return playgrounds;
    return playgrounds.filter(pg => {
        if (pg.region) return pg.region === regionId;
        let bestRegion = null;
        let bestArea = Infinity;
        for (const [rid, cfg] of Object.entries(regionsConfig)) {
            const bbox = cfg?.bbox;
            if (!Array.isArray(bbox) || bbox.length !== 4) continue;
            const [south, west, north, east] = bbox;
            if (pg.lat >= south && pg.lat <= north && pg.lng >= west && pg.lng <= east) {
                const area = Math.abs(north - south) * Math.abs(east - west);
                if (area < bestArea) {
                    bestArea = area;
                    bestRegion = rid;
                }
            }
        }
        return bestRegion === regionId;
    });
}

// Fetch playgrounds for the active region and cache them for the destination suggestion list.
async function loadPlaygrounds(generation = regionSwitchGeneration) {
    const regionId = activeRegionId;
    if (!unifiedRoutingEnabled && regionsConfig[regionId]?.capabilities?.playgrounds === false) {
        playgroundPlaces = [];
        playgroundPlacesRegion = regionId;
        playgroundLoadPromise = Promise.resolve([]);
        return playgroundLoadPromise;
    }
    if (playgroundPlacesRegion === regionId && playgroundPlaces.length) return playgroundPlaces;
    if (playgroundLoadPromise && playgroundPlacesRegion === regionId) return playgroundLoadPromise;

    playgroundPlacesRegion = regionId;
    playgroundLoadPromise = fetch(`${API_BASE}/api/playgrounds?region=${encodeURIComponent(regionId)}`)
        .then(response => response.json())
        .then(playgrounds => {
            if (generation !== regionSwitchGeneration || regionId !== activeRegionId) {
                playgroundLoadPromise = null;
                return [];
            }
            const mapped = playgrounds.map((pg, index) => ({
                id: pg.id || `playground-${index}`,
                name: pg.name,
                type: "playground",
                region: pg.region || null,
                city: pg.city || null,
                lat: Number(pg.lat),
                lng: Number(pg.lon ?? pg.lng)
            }));
            playgroundPlaces = filterPlaygroundsForRegion(mapped, regionId);
            console.log(`Loaded ${playgroundPlaces.length} playgrounds for ${regionId} destination suggestions.`);
            return playgroundPlaces;
        })
        .catch(err => {
            if (playgroundPlacesRegion === regionId) {
                playgroundPlacesRegion = null;
            }
            playgroundLoadPromise = null;
            console.error("Failed to load playgrounds:", err);
            return [];
        });

    return playgroundLoadPromise;
}

// Clear any crossings currently rendered on the map
function clearActiveCrossings(options = {}) {
    activeCrossingMarkers.forEach(marker => removeMapMarker(marker));
    activeCrossingMarkers = [];
    renderedCrossingClusterSignature = "";
    renderedCrossingQuantizedZoom = null;
    if (!options.preserveRoute) {
        activeRouteCrossings = [];
        activeRouteCrossingSegments = null;
    }
}

// Calculate the distance in meters between two lat/lon coordinates
function getLatLngDistance(lat1, lon1, lat2, lon2) {
    const dy = (lat2 - lat1) * 111000;
    const dx = (lon2 - lon1) * 111000 * Math.cos(lat1 * Math.PI / 180);
    return Math.sqrt(dx*dx + dy*dy);
}

function getCrossingTypeMeta(type) {
    if (type === "bike_signal") {
        return {
            iconClass: "fa-bicycle",
            color: ROUTE_QUALITY_COLORS.great,
            singular: "Dedicated Bike Signal",
            plural: "Dedicated Bike Signals",
            shortSingular: "Bike Signal",
            shortPlural: "Bike Signals"
        };
    }
    if (type === "flashing_beacon") {
        return {
            iconClass: "fa-bolt",
            color: ROUTE_QUALITY_COLORS.great,
            singular: "Flashing Beacon Crossing",
            plural: "Flashing Beacon Crossings",
            shortSingular: "Flashing Beacon",
            shortPlural: "Flashing Beacons"
        };
    }
    if (type === "stop_light") {
        return {
            iconClass: "fa-traffic-light",
            color: ROUTE_QUALITY_COLORS.fair,
            singular: "Controlled Intersection",
            plural: "Controlled Intersections",
            shortSingular: "Stop Light",
            shortPlural: "Stop Lights"
        };
    }
    return {
        iconClass: "fa-person-walking",
        color: ROUTE_QUALITY_COLORS.poor,
        singular: "Unsignalized Crosswalk",
        plural: "Unsignalized Crosswalks",
        shortSingular: "Crosswalk",
        shortPlural: "Crosswalks"
    };
}

function resolveCrossingSeverityMeta(item, fallbackType = "stop_light") {
    const type = item?.crossing_type || fallbackType;
    const typeMeta = getCrossingTypeMeta(type);
    const sev = window.CrossingClustering?.inferMemberSeverity
        ? window.CrossingClustering.inferMemberSeverity({ ...item, crossing_type: type })
        : (String(item?.severity || "").toLowerCase() || (type === "crosswalk" ? "poor" : (type === "bike_signal" || type === "flashing_beacon") ? "great" : "fair"));
    const color = item?.quality_color || ROUTE_QUALITY_COLORS[sev] || typeMeta.color;
    const majorCount = Number(item?.major_road_count) || 0;
    const maxSpeed = Number(item?.max_speed_mph) || 0;
    const roadNames = Array.isArray(item?.road_names) ? item.road_names.filter(Boolean) : [];
    const customDesc = String(item?.description || "").trim();
    let severityLabel = ROUTE_QUALITY_LABELS[sev] || "Moderate";
    if (type === "bike_signal") {
        severityLabel = customDesc || "Dedicated Bike Signal";
    } else if (type === "flashing_beacon") {
        severityLabel = customDesc || "Flashing Beacon Crossing";
    } else if (type === "crosswalk") {
        severityLabel = customDesc && customDesc !== "Unsignalized Crosswalk"
            ? customDesc
            : (majorCount >= 1 ? "Unsignalized Major Crossing" : "Unsignalized Crosswalk");
    } else if (majorCount >= 2) {
        severityLabel = "2× Major Road Intersection";
    } else if (majorCount === 1) {
        severityLabel = maxSpeed >= 40 ? "Major Arterial Crossing" : "Collector Road Signal";
    } else {
        severityLabel = "Calm Street Signal";
    }
    return {
        ...typeMeta,
        severity: sev,
        color,
        iconColor: isLightQualityColor(color) ? "#0f172a" : "#ffffff",
        severityLabel,
        majorCount,
        maxSpeed,
        roadNames
    };
}

function buildSingleCrossingPopup(c) {
    const sevMeta = resolveCrossingSeverityMeta(c, c.crossing_type);
    const heading = sevMeta.roadNames.length > 0
        ? sevMeta.roadNames.join(" & ")
        : (c.description || sevMeta.singular);
    const speedLine = sevMeta.maxSpeed > 0
        ? `<p><strong>Crossing Speed:</strong> ${sevMeta.maxSpeed} mph</p>`
        : "";
    let tagsHtml = "";
    if (c.tags && Object.keys(c.tags).length > 0) {
        tagsHtml = `<div class="popup-tags">` +
            Object.entries(c.tags)
                .map(([k, v]) => `<span class="popup-tag-badge"><strong>${escapeHtml(k)}</strong>: ${escapeHtml(v)}</span>`)
                .join(" ") +
            `</div>`;
    }

    return new maplibregl.Popup({ offset: 18 }).setHTML(`
        <div class="crossing-popup">
            <h3>${escapeHtml(heading)}</h3>
            <p><span class="crossing-cluster-dot" style="background:${sevMeta.color};display:inline-block;margin-right:6px;"></span><strong>${escapeHtml(sevMeta.severityLabel)}</strong></p>
            ${speedLine}
            <p><strong>OSM ID:</strong> ${escapeHtml(c.id)}</p>
            <p><strong>Coordinates:</strong> ${Number(c.lat).toFixed(6)}, ${Number(c.lon).toFixed(6)}</p>
            ${tagsHtml}
        </div>
    `);
}

function buildClusterCrossingPopup(cluster) {
    const popup = new maplibregl.Popup({ offset: 18 });
    let populated = false;

    const populatePopup = () => {
        if (populated) return;
        populated = true;
        const container = document.createElement("div");
        container.className = "crossing-popup crossing-cluster-popup";

        const sevMeta = resolveCrossingSeverityMeta(cluster, cluster.crossing_type);
        const title = sevMeta.roadNames.length > 0
            ? sevMeta.roadNames.join(" & ")
            : sevMeta.singular;
        const speedInfo = sevMeta.maxSpeed > 0 ? ` · ${sevMeta.maxSpeed} mph` : "";

        const currentZoom = map ? map.getZoom() : ZOOM_LEVEL;
        const expansionZoom = window.CrossingClustering?.computeExpansionZoom
            ? window.CrossingClustering.computeExpansionZoom(cluster.members, currentZoom)
            : null;
        const canZoomToExpand = Number.isFinite(expansionZoom) && expansionZoom > currentZoom + 0.05;

        const membersHtml = cluster.members.map(member => {
            const mMeta = resolveCrossingSeverityMeta(member, member.crossing_type);
            const desc = member.description || mMeta.singular;
            return `
                <div class="crossing-cluster-member-row">
                    <span class="crossing-cluster-dot" style="background:${mMeta.color};"></span>
                    <span class="crossing-cluster-member-name">${escapeHtml(desc)}</span>
                    <span class="crossing-cluster-member-id">#${escapeHtml(member.id)}</span>
                </div>
            `;
        }).join("");

        container.innerHTML = `
            <h3>${escapeHtml(title)}</h3>
            <div class="crossing-cluster-summary">
                <span class="crossing-cluster-summary-pill">
                    <span class="crossing-cluster-dot" style="background:${sevMeta.color};"></span>
                    ${escapeHtml(sevMeta.severityLabel)}${escapeHtml(speedInfo)}
                </span>
            </div>
            ${canZoomToExpand
                ? `<button type="button" class="crossing-cluster-zoom-btn"><i class="fa-solid fa-magnifying-glass-plus"></i> Zoom in to intersection</button>`
                : `<p class="crossing-cluster-note">Controlled intersection along your route.</p>`}
            <div class="crossing-cluster-member-list">${membersHtml}</div>
        `;

        const zoomBtn = container.querySelector(".crossing-cluster-zoom-btn");
        if (zoomBtn && canZoomToExpand && map) {
            zoomBtn.addEventListener("click", (ev) => {
                ev.stopPropagation();
                popup.remove();
                map.easeTo(
                    {
                        center: [cluster.lon, cluster.lat],
                        zoom: expansionZoom,
                        duration: 450
                    },
                    { originalEvent: ev }
                );
            });
        }

        popup.setDOMContent(container);
    };

    popup.on("open", populatePopup);
    return popup;
}

function renderActiveCrossingsForCurrentZoom(options = {}) {
    if (isProgrammaticFitActive && !options.force) {
        return;
    }
    if (!map || activeRouteCrossings.length === 0) {
        if (activeCrossingMarkers.length > 0) {
            clearActiveCrossings({ preserveRoute: true });
        }
        return;
    }

    const zoom = map.getZoom();
    const quantizedZoom = window.CrossingClustering?.quantizeZoom
        ? window.CrossingClustering.quantizeZoom(zoom)
        : Math.floor(zoom * 4) / 4;

    if (!options.force && renderedCrossingQuantizedZoom === quantizedZoom) {
        return;
    }

    let clusters;
    let signature;
    if (window.CrossingClustering?.clusterCrossings) {
        clusters = window.CrossingClustering.clusterCrossings(activeRouteCrossings, quantizedZoom, { quantize: false });
        signature = window.CrossingClustering.computeClustersSignature(clusters);
    } else {
        clusters = activeRouteCrossings.map(c => ({
            id: String(c.id),
            lat: c.lat,
            lon: c.lon,
            count: 1,
            isCluster: false,
            crossing_type: c.crossing_type,
            counts: { [c.crossing_type || "crosswalk"]: 1 },
            maxSpanMeters: 0,
            members: [c]
        }));
        signature = clusters.map(c => c.id).join("|");
    }

    renderedCrossingQuantizedZoom = quantizedZoom;
    if (!options.force && signature === renderedCrossingClusterSignature) {
        return;
    }

    clearActiveCrossings({ preserveRoute: true });
    renderedCrossingQuantizedZoom = quantizedZoom;
    renderedCrossingClusterSignature = signature;

    clusters.forEach(cluster => {
        const el = createCrossingIcon(cluster.crossing_type, cluster.count, cluster);
        if (mapNonPlanMode) {
            el.style.display = "none";
        }
        const popup = cluster.isCluster
            ? buildClusterCrossingPopup(cluster)
            : buildSingleCrossingPopup(cluster.members[0]);
        const marker = new maplibregl.Marker({
            element: el,
            anchor: "center"
        })
            .setLngLat([cluster.lon, cluster.lat])
            .setPopup(popup)
            .addTo(map);

        activeCrossingMarkers.push(marker);
    });
}

// Filter and render crossings that are on or near the current route path
function showCrossingsNearRoute(segments) {
    clearActiveCrossings();
    activeRouteCrossingSegments = Array.isArray(segments) ? segments : null;
    if (!activeRouteCrossingSegments || activeRouteCrossingSegments.length === 0) return;

    // Collect all vertex coordinates of the route
    const routePoints = [];
    activeRouteCrossingSegments.forEach(seg => {
        if (seg.coords) {
            seg.coords.forEach(pt => {
                routePoints.push(pt);
            });
        }
    });

    if (routePoints.length === 0) return;

    // Fast bounding-box pre-filter (~100m padding) before per-vertex distance checks
    let minLat = Infinity, maxLat = -Infinity, minLon = Infinity, maxLon = -Infinity;
    for (const pt of routePoints) {
        if (pt[0] < minLat) minLat = pt[0];
        if (pt[0] > maxLat) maxLat = pt[0];
        if (pt[1] < minLon) minLon = pt[1];
        if (pt[1] > maxLon) maxLon = pt[1];
    }
    const pad = 0.001;
    minLat -= pad; maxLat += pad; minLon -= pad; maxLon += pad;

    // Collect crossings within 40 meters of any route point; render clustered for the current zoom
    const nearby = [];
    allCrossings.forEach(c => {
        if (c.lat < minLat || c.lat > maxLat || c.lon < minLon || c.lon > maxLon) return;
        for (const pt of routePoints) {
            const dist = getLatLngDistance(c.lat, c.lon, pt[0], pt[1]);
            if (dist <= 40.0) {
                nearby.push(c);
                break;
            }
        }
    });

    activeRouteCrossings = nearby;
    renderActiveCrossingsForCurrentZoom({ force: true });
}

function createCrossingIcon(type, count = 1, cluster = null) {
    const source = cluster || { crossing_type: type };
    const sevMeta = resolveCrossingSeverityMeta(source, type);
    const roadTitle = sevMeta.roadNames.length > 0 ? `${sevMeta.roadNames.join(" & ")} — ` : "";
    const speedTitle = sevMeta.maxSpeed > 0 ? ` (${sevMeta.maxSpeed} mph)` : "";
    const label = `${roadTitle}${sevMeta.severityLabel}${speedTitle}`;

    const el = document.createElement("div");
    el.className = "crossing-marker-icon";
    el.setAttribute("title", label);
    el.setAttribute("aria-label", label);
    el.innerHTML = `
        <div class="crossing-icon-wrapper" style="background-color: ${sevMeta.color};">
            <i class="fa-solid ${sevMeta.iconClass} crossing-fa-icon" style="color: ${sevMeta.iconColor};"></i>
        </div>
    `;
    return el;
}

// Toggle logic for the official bike routes layer
async function handleOfficialRoutesToggle(e) {
    await applyOfficialRoutesPreference(e.target.checked);
}

function getOfficialRoutesPreference() {
    return localStorage.getItem(OFFICIAL_ROUTES_LAYER_KEY) === "true";
}

async function applyOfficialRoutesPreference(isChecked, options = {}) {
    const { persistRemote = true } = options;
    localStorage.setItem(OFFICIAL_ROUTES_LAYER_KEY, isChecked ? "true" : "false");

    const toggle = document.getElementById("toggle-official-routes");
    if (toggle) toggle.checked = isChecked;

    const legend = document.getElementById("layer-legend-routes");

    if (isChecked) {
        if (legend) legend.classList.remove("hidden");
        const shown = await showOfficialRoutes();
        if (!shown) {
            isChecked = false;
            localStorage.setItem(OFFICIAL_ROUTES_LAYER_KEY, "false");
            if (toggle) toggle.checked = false;
            if (legend) legend.classList.add("hidden");
        }
    } else {
        if (legend) legend.classList.add("hidden");
        hideOfficialRoutes();
    }

    if (persistRemote) {
        await saveMapLayerSettings(isChecked);
    }
}

// Instant vector-tile layer visibility toggle for official bike routes
async function showOfficialRoutes() {
    if (!map || !map.getStyle()) return true;
    for (const layerId of OFFICIAL_BIKE_ROUTE_LAYER_IDS) {
        if (map.getLayer(layerId)) {
            map.setLayoutProperty(layerId, "visibility", "visible");
        }
    }
    return true;
}

// Hide official bike routes vector layers
function hideOfficialRoutes() {
    clearHoverFeedback();
    if (!map || !map.getStyle()) return;
    for (const layerId of OFFICIAL_BIKE_ROUTE_LAYER_IDS) {
        if (map.getLayer(layerId)) {
            map.setLayoutProperty(layerId, "visibility", "none");
        }
    }
}

// Initialize debug mode based on URL parameter
function initDebugMode() {
    const urlParams = new URLSearchParams(window.location.search);
    const isDebug = urlParams.has("debug") || urlParams.has("sim");
    debugModeEnabled = isDebug;

    const debugTab = document.getElementById("debug-tab-btn");
    const debugSection = document.getElementById("sec-debug-tools");
    const debugInspectorTool = document.getElementById("debug-inspector-tool");
    const debugPermissionsTool = document.getElementById("debug-permissions-tool");
    const toggleStreetInspector = document.getElementById("toggle-street-inspector");

    if (isDebug) {
        if (debugTab) debugTab.classList.remove("hidden");
        if (debugSection) debugSection.classList.remove("hidden");
        if (debugInspectorTool) debugInspectorTool.classList.remove("hidden");
        if (debugPermissionsTool) debugPermissionsTool.classList.remove("hidden");
        
        // Listen to inspector switch
        if (toggleStreetInspector) {
            toggleStreetInspector.onchange = (e) => {
                inspectModeActive = e.target.checked;
                if (!inspectModeActive) {
                    clearInspectHighlight();
                } else {
                    showToast("Street Inspector Active. Click any street to inspect.");
                }
            };
        }
    } else {
        if (debugTab) debugTab.classList.add("hidden");
        if (debugSection) debugSection.classList.add("hidden");
        if (debugInspectorTool) debugInspectorTool.classList.add("hidden");
        if (debugPermissionsTool) debugPermissionsTool.classList.add("hidden");
        inspectModeActive = false;
        if (toggleStreetInspector) toggleStreetInspector.checked = false;
        clearInspectHighlight();
    }

    // Initialize mock permissions selectors
    initMockPermissionsSelectors();
}

// Initialize mock permissions selectors and persist choice in localStorage
function initMockPermissionsSelectors() {
    const geoSelect = document.getElementById("mock-geolocation-state");
    const compassSelect = document.getElementById("mock-compass-state");
    const wakeSelect = document.getElementById("mock-wakelock-state");

    if (geoSelect) {
        geoSelect.value = localStorage.getItem("mock_geolocation_state") || "default";
        geoSelect.addEventListener("change", (e) => {
            localStorage.setItem("mock_geolocation_state", e.target.value);
            showToast("Geolocation mock updated. Reloading page...");
            setTimeout(() => window.location.reload(), 800);
        });
    }

    if (compassSelect) {
        compassSelect.value = localStorage.getItem("mock_compass_state") || "default";
        compassSelect.addEventListener("change", (e) => {
            localStorage.setItem("mock_compass_state", e.target.value);
            showToast("Device compass mock updated. Reloading page...");
            setTimeout(() => window.location.reload(), 800);
        });
    }

    if (wakeSelect) {
        wakeSelect.value = localStorage.getItem("mock_wakelock_state") || "default";
        wakeSelect.addEventListener("change", (e) => {
            localStorage.setItem("mock_wakelock_state", e.target.value);
            showToast("Wake lock mock updated.");
        });
    }
}

// Inspect an edge on the map at the given latlng
async function inspectEdge(latlng) {
    try {
        const response = await fetch(`${API_BASE}/api/inspect-edge?lat=${latlng.lat}&lon=${latlng.lng}&region=${activeRegionId}`);
        if (!response.ok) {
            const err = await response.json();
            showToast(err.error || "Failed to inspect street segment.");
            return;
        }
        
        const edge = await response.json();
        
        // 1. Draw glowing highlight line over the clicked edge segment
        clearInspectHighlight();
        const highlightCoords = latLngCoordsToGeoJson(edge.coords);
        inspectHighlightCoords = highlightCoords;
        updateDynamicOverlaySource(
            "inspectHighlight",
            "inspect-highlight",
            highlightCoords.length >= 2
                ? {
                    type: "FeatureCollection",
                    features: [{
                        type: "Feature",
                        geometry: { type: "LineString", coordinates: highlightCoords },
                        properties: {}
                    }]
                }
                : EMPTY_FEATURE_COLLECTION
        );
        
        // 2. Format popup content
        const formattedType = edge.type.replace(/_/g, " ").replace(/\b\w/g, c => c.toUpperCase());
        const lengthMeters = edge.length.toFixed(1);
        const osmLink = edge.way_id 
            ? `<a href="https://www.openstreetmap.org/way/${edge.way_id}" target="_blank" style="color: #ffb300; font-weight: bold; text-decoration: none;"><i class="fa-solid fa-arrow-up-right-from-square"></i> OSM Way ${edge.way_id}</a>`
            : `<span style="color: #94a3b8; font-style: italic;">No OSM Way (Connector/Intersection)</span>`;
            
        // Stress Badge
        let stressText = "None Matched";
        let stressColor = "#94a3b8";
        if (edge.bikestress === "Low") {
            stressText = "Low Stress";
            stressColor = "#64ffda";
        } else if (edge.bikestress === "High") {
            stressText = "High Stress";
            stressColor = "#e040fb";
        }
        const stressBadge = `<span style="color: ${stressColor}; font-weight: 600;">${stressText}</span>`;
        
        // Facility type (Boulder GIS)
        let facilityText = edge.facility_type || "None";
        let facilityColor = "#94a3b8";
        const FACILITY_COLORS = {
            "Designated Bike Route": "#00e676",
            "Protected Bike Lane":   "#00e676",
            "Separated Bike Lane":   "#00e676",
            "On-Street Bike Lane":   "#ffb300",
            "Contra Flow Bike Lane": "#ffb300",
            "Bikeable Shoulder":     "#ff9100",
        };
        if (facilityText in FACILITY_COLORS) facilityColor = FACILITY_COLORS[facilityText];
        const facilityBadge = `<span style="color: ${facilityColor}; font-weight: 600;">${facilityText}</span>`;
        
        // Off-street
        const isOffstreet = edge.offstreet_type === "Multi-Use Path";
        const offstreetBadge = `<span style="color: ${isOffstreet ? '#00b0ff' : '#94a3b8'}; font-weight: 600;">${edge.offstreet_type}</span>`;
        
        // Restrictions
        const isBikesAllowed = edge.bicycles_allowed !== "No";
        const isEbikeAllowed = edge.ebike_allowed !== "No";
        const bikesBadge = `<span style="color: ${isBikesAllowed ? '#64ffda' : '#ff1744'}; font-weight: 600;">${edge.bicycles_allowed}</span>`;
        const ebikeBadge = `<span style="color: ${isEbikeAllowed ? '#64ffda' : '#ff9100'}; font-weight: 600;">${edge.ebike_allowed}</span>`;

        // Elevation & grade
        const elevMeters = typeof edge.elevation_meters === "number" && Number.isFinite(edge.elevation_meters)
            ? edge.elevation_meters
            : null;
        const gradePct = typeof edge.grade_pct === "number" && Number.isFinite(edge.grade_pct)
            ? edge.grade_pct
            : null;
        const elevGradeBadge = elevMeters !== null
            ? `<span style="color: #e2e8f0;">${Math.round(elevMeters)} m (${Math.round(elevMeters * 3.28084).toLocaleString()} ft)${gradePct !== null ? ` · <strong style="color:${gradePct > 6 ? '#f87171' : gradePct > 3 ? '#fbbf24' : '#34d399'}">${gradePct > 0 ? "+" : ""}${gradePct.toFixed(1)}%</strong>` : ""}</span>`
            : `<span style="color: #94a3b8;">Unavailable</span>`;

        // OSM Signed Bike Route
        const signedRouteBadge = (edge.bike_route_name || edge.bike_route_network)
            ? `<span style="color: #38bdf8; font-weight: 600;">${escapeHtml([edge.bike_route_network ? edge.bike_route_network.toUpperCase() : "", edge.bike_route_name || ""].filter(Boolean).join(" · "))}</span>`
            : `<span style="color: #94a3b8;">None</span>`;

        // COTREX Trail metadata (if matched)
        let cotrexRow = "";
        if (edge.cotrex_trail) {
            const ct = edge.cotrex_trail;
            const ctParts = [ct.name, ct.surface, ct.manager].filter(Boolean);
            if (ct.plowed) ctParts.push(`plowed: ${ct.plowed}`);
            if (ct.seasonality) ctParts.push(ct.seasonality);
            cotrexRow = `<span><strong>COTREX Trail:</strong></span> <span style="color: #a7f3d0;">${escapeHtml(ctParts.join(" · "))}</span>`;
        }

        // DRCOG Bike Count & Active Corridor (calibration)
        let drcogRow = "";
        if (edge.drcog_bike_count) {
            const dc = edge.drcog_bike_count;
            drcogRow += `<span><strong>DRCOG Count:</strong></span> <span style="color: #fcd34d;">${Math.round(dc.median_daily_bikes || 0)} bikes/day (${escapeHtml(dc.name || "Station")}, ${Math.round(dc.distance_meters || 0)}m)</span>`;
        }
        if (edge.drcog_active_corridor) {
            const ac = edge.drcog_active_corridor;
            drcogRow += `<span><strong>DRCOG Corridor:</strong></span> <span style="color: #c4b5fd;">${escapeHtml(ac.name || "Active Corridor")}${ac.fac_type ? ` (${escapeHtml(ac.fac_type)})` : ""}</span>`;
        }
        
        // Raw OSM tags table
        let tagsHtml = `<div style="margin-top: 8px; font-size: 11px; max-height: 120px; overflow-y: auto; border: 1px solid rgba(255,255,255,0.08); border-radius: 4px; padding: 4px; background: rgba(0,0,0,0.2);">`;
        if (edge.tags && Object.keys(edge.tags).length > 0) {
            tagsHtml += `<table style="width: 100%; border-collapse: collapse; line-height: 1.3;">`;
            for (const [key, value] of Object.entries(edge.tags)) {
                tagsHtml += `
                    <tr style="border-bottom: 1px solid rgba(255,255,255,0.03);">
                        <td style="color: #64ffda; font-weight: 500; padding: 2px 4px; width: 45%; word-break: break-all;">${key}</td>
                        <td style="color: #f8fafc; padding: 2px 4px; word-break: break-all;">${value}</td>
                    </tr>
                `;
            }
            tagsHtml += `</table>`;
        } else {
            tagsHtml += `<span style="color: #94a3b8; font-style: italic; padding: 2px 4px;">No tags available</span>`;
        }
        tagsHtml += `</div>`;
        
        // 3. Open Popup
        if (activeInfoPopup) {
            activeInfoPopup.remove();
            activeInfoPopup = null;
        }
        activeInfoPopup = new maplibregl.Popup({ maxWidth: "340px" })
            .setLngLat([latlng.lng, latlng.lat])
            .setHTML(`
                <div class="crossing-popup" style="min-width: 250px;">
                    <h3 style="margin-bottom: 4px; color: #ffb300;"><i class="fa-solid fa-magnifying-glass-location"></i> Inspect Edge</h3>
                    <p style="margin-bottom: 8px; font-size: 12px; font-weight: bold; color: #fff;">${edge.name}</p>
                    <p style="margin-bottom: 8px;">${osmLink}</p>
                    <hr style="border: none; border-top: 1px solid rgba(255,255,255,0.08); margin: 6px 0;">
                    <div style="display: grid; grid-template-columns: auto 1fr; gap: 4px 10px; font-size: 11px;">
                        <span><strong>Base Type:</strong></span> <span style="color: #64ffda;">${formattedType}</span>
                        <span><strong>Boulder GIS:</strong></span> ${facilityBadge}
                        <span><strong>Length:</strong></span> <span>${lengthMeters} m</span>
                        <span><strong>Multiplier:</strong></span> <span style="font-weight: bold; color: #ffb300;">${edge.multiplier.toFixed(2)}x</span>
                        <span><strong>Stress Overlay:</strong></span> ${stressBadge}
                        <span><strong>Off-Street Overlay:</strong></span> ${offstreetBadge}
                        <span><strong>Elevation / Grade:</strong></span> ${elevGradeBadge}
                        <span><strong>Signed Route:</strong></span> ${signedRouteBadge}
                        ${cotrexRow}
                        ${drcogRow}
                        <span><strong>Bicycles Allowed:</strong></span> ${bikesBadge}
                        <span><strong>E-Bikes Allowed:</strong></span> ${ebikeBadge}
                    </div>
                    <hr style="border: none; border-top: 1px solid rgba(255,255,255,0.08); margin: 8px 0 4px 0;">
                    <span style="font-size: 10px; text-transform: uppercase; letter-spacing: 0.5px; color: #94a3b8; font-weight: 600;">OSM Tags:</span>
                    ${tagsHtml}
                </div>
            `)
            .addTo(map);
            
    } catch (err) {
        console.error("Inspector failed:", err);
        showToast("Error inspecting street segment.");
    }
}

// Clear the inspector highlight layer
function clearInspectHighlight() {
    inspectHighlightCoords = null;
    updateDynamicOverlaySource("inspectHighlight", "inspect-highlight", EMPTY_FEATURE_COLLECTION);
}

// Get dynamic padding options for MapLibre fitBounds depending on screen size and side panel state
function getFitBoundsOptions() {
    const options = {
        duration: 500,
        maxZoom: 16
    };
    
    const controlPanel = document.getElementById("control-panel");
    const viewportHeight = window.innerHeight || 800;
    const isMobile = window.innerWidth < 768;
    const isPanelOpen = controlPanel && !controlPanel.classList.contains("collapsed");

    if (isSharedRouteViewerActive) {
        if (isMobile) {
            const panelHeight = controlPanel?.offsetHeight || 190;
            const bottomPad = Math.min(Math.floor(viewportHeight * 0.56), panelHeight + 40);
            options.padding = { top: 96, right: 48, bottom: bottomPad, left: 48 };
        } else {
            options.padding = { top: 72, right: 72, bottom: 56, left: 416 };
        }
        return options;
    }

    if (isPanelOpen) {
        if (isMobile) {
            const panelHeight = controlPanel.offsetHeight || 0;
            const bottomPad = Math.min(Math.floor(viewportHeight * 0.62), panelHeight + 36);
            options.padding = { top: 84, right: 48, bottom: bottomPad, left: 48 };
        } else {
            options.padding = { top: 64, right: 72, bottom: 56, left: 436 };
        }
    } else if (isMobile) {
        options.padding = { top: 84, right: 48, bottom: 112, left: 48 };
    } else {
        options.padding = { top: 64, right: 72, bottom: 56, left: 88 };
    }
    
    return options;
}

// ====================================
// USER AUTHENTICATION INTEGRATION
// ====================================
let PB_URL = "/pb";
let currentUser = null;

async function initAuth() {
    await detectPocketBaseUrl();
    await initHouseholdSSO();
    
    const storedAuth = localStorage.getItem("pocketbase_auth");
    if (storedAuth) {
        try {
            const authData = JSON.parse(storedAuth);
            if (authData && authData.token && authData.record) {
                currentUser = authData.record;
                
                // Set default Cloud Sync settings on load if not defined
                if (localStorage.getItem("cloud_sync_enabled") === null) {
                    localStorage.setItem("cloud_sync_enabled", "true");
                }
                // Auto sync pending local/guest routes on load
                setTimeout(() => syncPendingRoutes(), 500);
                setTimeout(() => loadRouteTuningProfiles(), 500);
                setTimeout(() => loadSavedRoutes(), 500);
            }
        } catch (e) {
            console.error("Failed to parse stored auth session:", e);
            localStorage.removeItem("pocketbase_auth");
        }
    }
    
    updateAuthUI();
    initAuthEventListeners();
    await loadHomeLocation();
    await loadMapLayerSettings();
}

async function initHouseholdSSO() {
    const buttons = ["household-sso", "household-link"].map(id => document.getElementById(id)).filter(Boolean);
    if (!buttons.length || typeof PocketBase !== "function") return;
    const pb = new PocketBase(new URL(PB_URL, window.location.origin).href);
    try {
        const methods = await pb.collection("users").listAuthMethods();
        if (!methods.oauth2?.providers?.some(provider => provider.name === "oidc")) return;
        document.getElementById("tab-btn-signup")?.classList.add("hidden");
        if (methods.password?.enabled === false) {
            document.getElementById("auth-form")?.classList.add("hidden");
            document.getElementById("auth-tabs")?.classList.add("hidden");
        } else {
            document.getElementById("household-link-instructions")?.classList.remove("hidden");
        }
        let storedAuth = null;
        try { storedAuth = JSON.parse(localStorage.getItem("pocketbase_auth") || "null"); } catch {}
        const alreadyLinked = Boolean(storedAuth?.record?.household_linked);
        for (const button of buttons) {
            if (button.id === "household-link" && alreadyLinked) {
                button.classList.add("hidden");
                document.getElementById("household-link-hint")?.classList.add("hidden");
                document.getElementById("household-linked-badge")?.classList.remove("hidden");
            } else {
                button.classList.remove("hidden");
                if (button.id === "household-link") {
                    document.getElementById("household-link-hint")?.classList.remove("hidden");
                }
            }
            button.addEventListener("click", async () => {
                const linking = button.id === "household-link";
                let previous = null;
                try { previous = JSON.parse(localStorage.getItem("pocketbase_auth") || "null"); } catch {}
                if (linking && (!previous?.token || !previous.record?.id)) {
                    showAuthError("Sign in to your existing Colorado Bike Map profile before linking LockDev.");
                    return;
                }
                buttons.forEach(item => { item.disabled = true; });
                hideAuthMessages();
                try {
                    // Read the current session at click time, including a password
                    // sign-in completed after provider discovery. The server requires
                    // that same profile's authenticated consent before linking.
                    if (previous?.token && previous.record?.id) pb.authStore.save(previous.token, previous.record);
                    else pb.authStore.clear();
                    const data = await pb.collection("users").authWithOAuth2({
                        provider: "oidc", scopes: ["openid", "profile", "email", "groups"]
                    });
                    if (linking && data.record?.id !== previous.record.id) {
                        throw new Error("This LockDev identity belongs to another Colorado Bike Map profile.");
                    }
                    if (data.record) data.record.household_linked = true;
                    await completeLogin(data);
                } catch (error) {
                    if (linking && previous) pb.authStore.save(previous.token, previous.record);
                    showAuthError(error.message || "LockDev sign-in did not complete.");
                } finally {
                    buttons.forEach(item => { item.disabled = false; });
                }
            });
        }
    } catch {
        buttons.forEach(button => button.classList.add("hidden"));
    }
}

async function detectPocketBaseUrl() {
    try {
        const resp = await fetch("/pb/api/health", { method: "GET" });
        if (resp.status === 200) {
            PB_URL = "/pb";
            console.log("[Auth] Using Nginx proxied PocketBase route (/pb)");
            return;
        }
    } catch (e) {
        // Failed
    }
    
    if (window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1") {
        PB_URL = "http://localhost:8090";
        console.log("[Auth] Nginx proxy not detected. Falling back to direct PocketBase at " + PB_URL);
    }
}

function updateAuthUI() {
    const loggedOutDiv = document.getElementById("auth-logged-out");
    const loggedInDiv = document.getElementById("auth-logged-in");
    const userEmailSpan = document.getElementById("user-display-email");
    const accountSummary = document.getElementById("account-settings-summary");
    const accountTitle = document.getElementById("account-status-title");
    const accountDetail = document.getElementById("account-status-detail");
    const accountIcon = document.getElementById("account-status-icon");
    const syncStatusLabel = document.getElementById("cloud-sync-status-label");
    
    if (!loggedOutDiv || !loggedInDiv) return;
    
    if (currentUser) {
        const syncSetting = localStorage.getItem("cloud_sync_enabled");
        const isSyncEnabled = syncSetting === null || syncSetting === "true";

        loggedOutDiv.classList.add("hidden");
        loggedInDiv.classList.remove("hidden");
        if (userEmailSpan) {
            userEmailSpan.textContent = currentUser.email;
        }
        if (accountSummary) accountSummary.textContent = currentUser.email || "Signed in";
        if (accountTitle) accountTitle.textContent = "Authenticated";
        if (accountDetail) accountDetail.innerHTML = `<i class="fa-solid fa-circle-check"></i> ${escapeHtml(currentUser.email || "Signed in")}`;
        if (accountIcon) {
            accountIcon.className = "fa-solid fa-circle-check";
        }
        const linkBtn = document.getElementById("household-link");
        const linkHint = document.getElementById("household-link-hint");
        const linkedBadge = document.getElementById("household-linked-badge");
        const isLinked = Boolean(currentUser.household_linked);
        if (linkedBadge) linkedBadge.classList.toggle("hidden", !isLinked);
        if (linkBtn && isLinked) linkBtn.classList.add("hidden");
        if (linkHint) linkHint.classList.toggle("hidden", isLinked || !linkBtn || linkBtn.classList.contains("hidden"));
        if (syncStatusLabel) syncStatusLabel.textContent = isSyncEnabled ? "Cloud Sync On" : "Cloud Sync Paused";
        
        // Setup Cloud Sync Toggle checkbox state
        const syncToggle = document.getElementById("toggle-cloud-sync");
        if (syncToggle) {
            syncToggle.checked = isSyncEnabled;
            
            syncToggle.onchange = function() {
                localStorage.setItem("cloud_sync_enabled", this.checked ? "true" : "false");
                if (syncStatusLabel) syncStatusLabel.textContent = this.checked ? "Cloud Sync On" : "Cloud Sync Paused";
                if (this.checked) {
                    syncPendingRoutes();
                    syncPendingRouteTuningProfiles().then(loadRouteTuningProfiles);
                    syncPendingSavedRoutes().then(loadSavedRoutes);
                } else {
                    loadHistory();
                    loadRouteTuningProfiles();
                    loadSavedRoutes();
                }
            };
        }
    } else {
        loggedInDiv.classList.add("hidden");
        loggedOutDiv.classList.remove("hidden");
        if (accountSummary) accountSummary.textContent = "Not signed in";
        if (accountTitle) accountTitle.textContent = "Not Signed In";
        if (accountDetail) accountDetail.textContent = "Sign in or sign up to enable account sync.";
        if (accountIcon) {
            accountIcon.className = "fa-solid fa-user";
        }
        if (syncStatusLabel) syncStatusLabel.textContent = "Cloud Sync Off";
        if (userEmailSpan) {
            userEmailSpan.textContent = "-";
        }
        document.getElementById("auth-email").value = "";
        document.getElementById("auth-password").value = "";
        const confirmField = document.getElementById("auth-password-confirm");
        if (confirmField) confirmField.value = "";
        hideAuthMessages();
    }
    
    // Load navigation adventures history and scoped import tokens
    loadHistory();
    loadImportApiTokens();
}

function getStoredAuthToken() {
    try {
        const authData = JSON.parse(localStorage.getItem("pocketbase_auth") || "null");
        return authData && authData.token ? authData.token : null;
    } catch (e) {
        return null;
    }
}

async function loadImportApiTokens() {
    const listEl = document.getElementById("import-tokens-list");
    const revealEl = document.getElementById("import-token-reveal");
    if (!listEl) return;
    if (!currentUser) {
        listEl.innerHTML = "";
        if (revealEl) revealEl.classList.add("hidden");
        return;
    }
    const token = getStoredAuthToken();
    if (!token) {
        listEl.innerHTML = "";
        return;
    }
    try {
        const resp = await fetch(`${API_BASE}/api/settings/api-tokens`, {
            headers: { "Authorization": `Bearer ${token}` }
        });
        if (!resp.ok) {
            listEl.innerHTML = "";
            return;
        }
        const data = await resp.json();
        const tokens = Array.isArray(data.tokens) ? data.tokens : [];
        if (tokens.length === 0) {
            listEl.innerHTML = '<p class="subtext import-tokens-empty">No active import tokens yet.</p>';
            return;
        }
        listEl.innerHTML = "";
        tokens.forEach(item => {
            const row = document.createElement("div");
            row.className = "import-token-row";
            const lastUsed = item.last_used_at
                ? `Last used ${new Date(item.last_used_at).toLocaleDateString()}`
                : "Never used";
            row.innerHTML = `
                <div class="import-token-meta">
                    <span class="import-token-label">${escapeHtml(item.label || "Import Token")}</span>
                    <span class="import-token-sub">${escapeHtml(item.token_prefix || "cbm_")}… · ${escapeHtml(lastUsed)}</span>
                </div>
                <button type="button" class="icon-btn danger import-token-revoke" aria-label="Revoke token"><i class="fa-solid fa-trash"></i></button>
            `;
            row.querySelector(".import-token-revoke")?.addEventListener("click", () => {
                revokeImportApiToken(item.id);
            });
            listEl.appendChild(row);
        });
    } catch (err) {
        console.error("Failed to load import API tokens:", err);
    }
}

async function createImportApiToken() {
    const token = getStoredAuthToken();
    if (!token || !currentUser) return;
    const labelInput = document.getElementById("import-token-label");
    const revealEl = document.getElementById("import-token-reveal");
    const secretEl = document.getElementById("import-token-secret");
    const btn = document.getElementById("btn-create-import-token");
    const label = (labelInput?.value || "").trim() || "Dawarich Import";
    if (btn) btn.disabled = true;
    try {
        const resp = await fetch(`${API_BASE}/api/settings/api-tokens`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Authorization": `Bearer ${token}`
            },
            body: JSON.stringify({ label, scope: "navigation:import" })
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.token) {
            showAuthMessage(data.error || "Could not create import token.", "error");
            return;
        }
        if (labelInput) labelInput.value = "";
        if (secretEl) secretEl.textContent = data.token;
        if (revealEl) revealEl.classList.remove("hidden");
        await loadImportApiTokens();
    } catch (err) {
        console.error("Failed to create import API token:", err);
    } finally {
        if (btn) btn.disabled = false;
    }
}

async function revokeImportApiToken(tokenId) {
    const token = getStoredAuthToken();
    if (!token || !tokenId) return;
    try {
        const resp = await fetch(`${API_BASE}/api/settings/api-tokens/${encodeURIComponent(tokenId)}`, {
            method: "DELETE",
            headers: { "Authorization": `Bearer ${token}` }
        });
        if (resp.ok) {
            await loadImportApiTokens();
        }
    } catch (err) {
        console.error("Failed to revoke import API token:", err);
    }
}

document.getElementById("btn-create-import-token")?.addEventListener("click", createImportApiToken);
document.getElementById("btn-copy-import-token")?.addEventListener("click", async () => {
    const secret = document.getElementById("import-token-secret")?.textContent || "";
    if (!secret) return;
    try {
        await navigator.clipboard.writeText(secret);
    } catch (e) {}
});

function hideAuthMessages() {
    const errDiv = document.getElementById("auth-message");
    const succDiv = document.getElementById("auth-success-message");
    if (errDiv) {
        errDiv.classList.add("hidden");
        errDiv.textContent = "";
    }
    if (succDiv) {
        succDiv.classList.add("hidden");
        succDiv.textContent = "";
    }
}

function showAuthError(msg) {
    const errDiv = document.getElementById("auth-message");
    const succDiv = document.getElementById("auth-success-message");
    if (succDiv) succDiv.classList.add("hidden");
    if (errDiv) {
        errDiv.textContent = msg;
        errDiv.classList.remove("hidden");
    }
}

function showAuthSuccess(msg) {
    const errDiv = document.getElementById("auth-message");
    const succDiv = document.getElementById("auth-success-message");
    if (errDiv) errDiv.classList.add("hidden");
    if (succDiv) {
        succDiv.textContent = msg;
        succDiv.classList.remove("hidden");
    }
}

function initAuthEventListeners() {
    const tabLogin = document.getElementById("tab-btn-login");
    const tabSignup = document.getElementById("tab-btn-signup");
    const confirmGroup = document.getElementById("signup-confirm-group");
    const submitBtn = document.getElementById("auth-submit-btn");
    const authForm = document.getElementById("auth-form");
    const logoutBtn = document.getElementById("btn-logout");
    
    let activeTab = "login";
    
    if (tabLogin && tabSignup) {
        tabLogin.addEventListener("click", () => {
            if (activeTab === "login") return;
            activeTab = "login";
            tabLogin.classList.add("active");
            tabSignup.classList.remove("active");
            if (confirmGroup) confirmGroup.classList.add("hidden");
            document.getElementById("auth-password-confirm").removeAttribute("required");
            if (submitBtn) submitBtn.textContent = "Log In";
            hideAuthMessages();
        });
        
        tabSignup.addEventListener("click", () => {
            if (activeTab === "signup") return;
            activeTab = "signup";
            tabSignup.classList.add("active");
            tabLogin.classList.remove("active");
            if (confirmGroup) confirmGroup.classList.remove("hidden");
            document.getElementById("auth-password-confirm").setAttribute("required", "required");
            if (submitBtn) submitBtn.textContent = "Sign Up";
            hideAuthMessages();
        });
    }
    
    if (authForm) {
        authForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            hideAuthMessages();
            
            const email = document.getElementById("auth-email").value.trim();
            const password = document.getElementById("auth-password").value;
            
            if (submitBtn) {
                submitBtn.disabled = true;
                submitBtn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Processing...';
            }
            
            try {
                if (activeTab === "signup") {
                    const confirmPass = document.getElementById("auth-password-confirm").value;
                    if (password !== confirmPass) {
                        showAuthError("Passwords do not match.");
                        if (submitBtn) {
                            submitBtn.disabled = false;
                            submitBtn.textContent = "Sign Up";
                        }
                        return;
                    }
                    
                    const regResp = await fetch(`${PB_URL}/api/collections/users/records`, {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            email: email,
                            password: password,
                            passwordConfirm: confirmPass,
                            emailVisibility: true
                        })
                    });
                    
                    const regData = await regResp.json();
                    if (!regResp.ok) {
                        const errorMsg = parsePocketBaseError(regData);
                        throw new Error(errorMsg || "Sign up failed.");
                    }
                    
                    showAuthSuccess("Account created! Logging in...");
                    await performLogin(email, password);
                } else {
                    await performLogin(email, password);
                }
            } catch (err) {
                console.error("[Auth Error]", err);
                showAuthError(err.message);
            } finally {
                if (submitBtn) {
                    submitBtn.disabled = false;
                    submitBtn.textContent = activeTab === "signup" ? "Sign Up" : "Log In";
                }
            }
        });
    }
    
    if (logoutBtn) {
        logoutBtn.addEventListener("click", () => {
            currentUser = null;
            localStorage.removeItem("pocketbase_auth");
            
            // Clear authenticated synced routes on logout
            let localRoutes = [];
            try {
                localRoutes = JSON.parse(localStorage.getItem("colorado_bike_map_local_routes") || "[]");
            } catch (e) {}
            // Keep only unauthenticated (guest) routes (where userId is null) and unsynced ones
            localRoutes = localRoutes.filter(r => r.userId === null && !r.synced);
            localStorage.setItem("colorado_bike_map_local_routes", JSON.stringify(localRoutes));
            const localProfiles = getLocalRouteTuningProfiles(true).filter(profile => profile.userId === null && !profile.synced);
            saveLocalRouteTuningProfiles(localProfiles);
            routeTuningProfiles = localProfiles;
            const localSaved = getLocalSavedRoutes(true).filter(route => route.userId === null && !route.synced);
            saveLocalSavedRoutes(localSaved);
            savedRoutes = localSaved;
            activeSavedRouteId = null;
            activeRouteTuningProfileId = "";
            localStorage.setItem(ACTIVE_ROUTE_TUNING_PROFILE_KEY, "");
            localStorage.removeItem("cloud_sync_enabled"); // Reset toggle settings
            homeLocation = null;
            removeHomeRouteMarker();
            renderHomeLocation();
            
            // Reset weights to system defaults on logout
            Object.keys(SYSTEM_DEFAULT_WEIGHTS).forEach(key => {
                DEFAULT_WEIGHTS[key] = SYSTEM_DEFAULT_WEIGHTS[key];
                const slider = document.getElementById(`weight-${key}`);
                const valueSpan = document.getElementById(`val-${key}`);
                if (slider && valueSpan) {
                    slider.value = SYSTEM_DEFAULT_WEIGHTS[key];
                    valueSpan.textContent = `${SYSTEM_DEFAULT_WEIGHTS[key].toFixed(1)}x`;
                }
            });
            if (startMarker && endMarker) {
                calculateRoute();
            }
            
            updateAuthUI();
            loadRouteTuningProfiles();
            loadSavedRoutes();
            showToast("Logged out successfully.");
        });
    }
}

async function performLogin(email, password) {
    const resp = await fetch(`${PB_URL}/api/collections/users/auth-with-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            identity: email,
            password: password
        })
    });
    
    const data = await resp.json();
    if (!resp.ok) {
        const errorMsg = parsePocketBaseError(data);
        throw new Error(errorMsg || "Invalid email or password.");
    }
    
    await completeLogin(data);
}

async function completeLogin(data) {
    if (!data.token || !data.record?.id) throw new Error("Invalid sign-in response.");
    localStorage.setItem("pocketbase_auth", JSON.stringify({
        token: data.token,
        record: data.record
    }));
    
    // Enable Cloud Sync by default on sign-in
    localStorage.setItem("cloud_sync_enabled", "true");
    
    currentUser = data.record;
    updateAuthUI();
    
    // Sync any pending routes immediately after login
    await syncPendingRoutes();
    await syncPendingRouteTuningProfiles();
    await loadRouteTuningProfiles();
    await syncPendingSavedRoutes();
    await loadSavedRoutes();
    await loadHomeLocation();
    await loadMapLayerSettings();
}

function parsePocketBaseError(data) {
    if (!data) return null;
    if (data.message) {
        if (data.data) {
            const errors = [];
            for (const key of Object.keys(data.data)) {
                const errDetail = data.data[key];
                errors.push(`${key}: ${errDetail.message || JSON.stringify(errDetail)}`);
            }
            if (errors.length > 0) {
                return `${data.message} (${errors.join(", ")})`;
            }
        }
        return data.message;
    }
    return null;
}

// Update the locate button's icon and color based on current permission state
function updateLocateButtonVisuals() {
    const locateBtn = document.getElementById("btn-locate-map");
    if (!locateBtn) return;

    const isGranted = localStorage.getItem("geolocation_granted") === "true";
    const isDenied = localStorage.getItem("geolocation_denied") === "true";

    locateBtn.classList.remove("granted", "denied");
    
    if (isGranted) {
        locateBtn.classList.add("granted");
        locateBtn.innerHTML = '<i class="fa-solid fa-location-crosshairs"></i> <span>Center on My Location</span>';
        locateBtn.title = "Location Access Allowed";
    } else if (isDenied) {
        locateBtn.classList.add("denied");
        locateBtn.innerHTML = '<i class="fa-solid fa-location-pin-lock"></i> <span>Location Access Blocked</span>';
        locateBtn.title = "Location Access Blocked - Click to resolve";
    } else {
        locateBtn.innerHTML = '<i class="fa-solid fa-location-crosshairs"></i> <span>Center on My Location</span>';
        locateBtn.title = "Find my location";
    }
}

function getAuthToken() {
    const storedAuth = localStorage.getItem("pocketbase_auth");
    if (!storedAuth) return null;
    try {
        const authData = JSON.parse(storedAuth);
        return authData.token || null;
    } catch (e) {
        return null;
    }
}

function formatHomeCoords(location) {
    if (!location || typeof location.lat !== "number" || typeof location.lng !== "number") {
        return "Home has not been set yet.";
    }
    return `${location.lat.toFixed(6)}, ${location.lng.toFixed(6)}`;
}

function renderHomeLocation() {
    const status = document.getElementById("home-location-status");
    const deleteBtn = document.getElementById("btn-delete-home");
    const routeFromHomeBtn = document.getElementById("btn-route-from-home");

    if (status) {
        status.textContent = currentUser ? formatHomeCoords(homeLocation) : "Log in to set a home location.";
    }
    if (deleteBtn) {
        deleteBtn.disabled = !currentUser || !homeLocation;
    }
    if (routeFromHomeBtn) {
        routeFromHomeBtn.classList.toggle("active", Boolean(homeLocation));
    }
}

async function loadMapLayerSettings() {
    if (!currentUser) {
        await applyOfficialRoutesPreference(getOfficialRoutesPreference(), { persistRemote: false });
        return;
    }

    const token = getAuthToken();
    if (!token) {
        await applyOfficialRoutesPreference(getOfficialRoutesPreference(), { persistRemote: false });
        return;
    }

    try {
        const resp = await fetch(`${API_BASE}/api/settings/map-layers`, {
            headers: { "Authorization": `Bearer ${token}` }
        });
        if (!resp.ok) {
            throw new Error("Failed to load map layer settings.");
        }
        const data = await resp.json();
        if (data.map_layers) {
            await applyOfficialRoutesPreference(Boolean(data.map_layers.show_official_bike_routes), { persistRemote: false });
        } else {
            const localPreference = getOfficialRoutesPreference();
            await applyOfficialRoutesPreference(localPreference, { persistRemote: false });
            await saveMapLayerSettings(localPreference);
        }
    } catch (err) {
        console.warn("[Settings] Failed to load map layer settings:", err);
        await applyOfficialRoutesPreference(getOfficialRoutesPreference(), { persistRemote: false });
    }
}

async function saveMapLayerSettings(showOfficialBikeRoutes) {
    if (!currentUser) return;
    const token = getAuthToken();
    if (!token) return;

    try {
        const resp = await fetch(`${API_BASE}/api/settings/map-layers`, {
            method: "PUT",
            headers: {
                "Content-Type": "application/json",
                "Authorization": `Bearer ${token}`
            },
            body: JSON.stringify({ show_official_bike_routes: Boolean(showOfficialBikeRoutes) })
        });
        if (!resp.ok) {
            const data = await resp.json().catch(() => ({}));
            throw new Error(data.error || "Failed to save map layer settings.");
        }
    } catch (err) {
        console.warn("[Settings] Failed to save map layer settings:", err);
        showToast("Could not save map layer setting.");
    }
}

async function loadHomeLocation() {
    if (!currentUser) {
        homeLocation = null;
        renderHomeLocation();
        return;
    }

    const token = getAuthToken();
    if (!token) return;

    try {
        const resp = await fetch(`${API_BASE}/api/settings/home`, {
            headers: { "Authorization": `Bearer ${token}` }
        });
        if (!resp.ok) {
            throw new Error("Failed to load home location.");
        }
        const data = await resp.json();
        homeLocation = data.home ? { lat: Number(data.home.lat), lng: Number(data.home.lng) } : null;
        renderHomeLocation();
    } catch (err) {
        console.error("[Home] Load error:", err);
        renderHomeLocation();
    }
}

function setPendingHomePin(latlng) {
    const ll = toLatLng(latlng);
    pendingHomeLatLng = ll;
    if (pendingHomeMarker) {
        pendingHomeMarker.setLngLat([ll.lng, ll.lat]);
    } else {
        pendingHomeMarker = createPinMarker(ll, {
            draggable: true,
            icon: createCustomIcon("home"),
            popupHtml: "<strong>Home Location</strong><br>Drag to adjust",
            openPopup: true
        });
        pendingHomeMarker.on("dragend", () => {
            pendingHomeLatLng = getMarkerLatLng(pendingHomeMarker);
            updateHomeEditorCoords();
        });
    }
    updateHomeEditorCoords();
}

function updateHomeEditorCoords() {
    const coords = document.getElementById("home-map-editor-coords");
    const saveBtn = document.getElementById("btn-save-home-pin");
    if (coords) {
        coords.textContent = pendingHomeLatLng
            ? `${pendingHomeLatLng.lat.toFixed(6)}, ${pendingHomeLatLng.lng.toFixed(6)}`
            : "Drop a pin on the map.";
    }
    if (saveBtn) {
        saveBtn.disabled = !pendingHomeLatLng;
    }
}

function setControlPanelCollapsed(collapsed) {
    const controlPanel = document.getElementById("control-panel");
    const panelToggle = document.getElementById("panel-toggle");
    if (!controlPanel || !panelToggle) return;
    controlPanel.classList.toggle("collapsed", collapsed);
    panelToggle.classList.toggle("hidden", !collapsed);
    syncMapPresentationForSection(activeAppSection);
    setTimeout(() => map?.resize(), 300);
}

function openHomeSettingsView() {
    setControlPanelCollapsed(false);
    setAccountSettingsMode(false);
    setWeightsManagerMode("root");
    document.querySelectorAll(".collapsible-section").forEach(section => {
        section.open = section.id === "sec-home";
    });
}

async function startHomeSelectionMode() {
    if (!currentUser) {
        showToast("Log in to set a home location.");
        return;
    }

    homeSelectionActive = true;
    syncMapPresentationForSection(activeAppSection);
    clearRoute();
    removeHomeRouteMarker();
    if (pendingHomeMarker) {
        removeMapMarker(pendingHomeMarker);
        pendingHomeMarker = null;
    }
    pendingHomeLatLng = null;

    const editor = document.getElementById("home-map-editor");
    if (editor) editor.classList.remove("hidden");

    try {
        const coords = await getCurrentPositionCoords();
        pendingHomeLatLng = { lat: coords[0], lng: coords[1] };
        setPendingHomePin(pendingHomeLatLng);
        map.easeTo({ center: [pendingHomeLatLng.lng, pendingHomeLatLng.lat], zoom: Math.max(map.getZoom(), 16), duration: 500 });
    } catch (error) {
        console.warn("[Home] Failed to seed home pin from current location:", error);
        updateHomeEditorCoords();
        if (isGeolocationPermissionDenied(error)) {
            showToast("Location permission denied. Click the map to drop your home pin.");
            showLocationSettingsModal(error);
        } else if (isGeolocationTimeout(error)) {
            showToast("Location request timed out. Tap the map to drop your home pin.");
        } else {
            showToast("Could not get current location. Tap the map to drop your home pin.");
        }
    }

    setControlPanelCollapsed(true);
}

function stopHomeSelectionMode(removePendingMarker = true, returnToSettings = false) {
    homeSelectionActive = false;
    pendingHomeLatLng = null;
    const editor = document.getElementById("home-map-editor");
    if (editor) editor.classList.add("hidden");
    if (removePendingMarker && pendingHomeMarker) {
        removeMapMarker(pendingHomeMarker);
        pendingHomeMarker = null;
    }
    updateHomeEditorCoords();
    if (returnToSettings) {
        openHomeSettingsView();
    }
    syncMapPresentationForSection(activeAppSection);
}

async function savePendingHomeLocation() {
    if (!pendingHomeLatLng) return;

    const token = getAuthToken();
    if (!currentUser || !token) {
        showToast("Log in to save a home location.");
        return;
    }

    const saveBtn = document.getElementById("btn-save-home-pin");
    if (saveBtn) saveBtn.disabled = true;

    try {
        const resp = await fetch(`${API_BASE}/api/settings/home`, {
            method: "PUT",
            headers: {
                "Content-Type": "application/json",
                "Authorization": `Bearer ${token}`
            },
            body: JSON.stringify({
                lat: pendingHomeLatLng.lat,
                lng: pendingHomeLatLng.lng
            })
        });
        const data = await resp.json();
        if (!resp.ok) {
            throw new Error(data.error || "Failed to save home location.");
        }
        homeLocation = { lat: Number(data.home.lat), lng: Number(data.home.lng) };
        stopHomeSelectionMode(true, true);
        renderHomeLocation();
        showToast("Home location saved.");
    } catch (err) {
        console.error("[Home] Save error:", err);
        showToast(err.message);
        if (saveBtn) saveBtn.disabled = false;
    }
}

async function deleteHomeLocation() {
    if (!homeLocation) return;

    const token = getAuthToken();
    if (!currentUser || !token) {
        showToast("Log in to clear a home location.");
        return;
    }

    try {
        const resp = await fetch(`${API_BASE}/api/settings/home`, {
            method: "DELETE",
            headers: { "Authorization": `Bearer ${token}` }
        });
        if (!resp.ok) {
            const data = await resp.json();
            throw new Error(data.error || "Failed to clear home location.");
        }
        homeLocation = null;
        removeHomeRouteMarker();
        renderHomeLocation();
        showToast("Home location cleared.");
    } catch (err) {
        console.error("[Home] Delete error:", err);
        showToast(err.message);
    }
}

function removeHomeRouteMarker() {
    if (homeRouteMarker) {
        removeMapMarker(homeRouteMarker);
        homeRouteMarker = null;
    }
}

function getCurrentPositionCoords() {
    return new Promise((resolve, reject) => {
        const mockState = getActiveMockGeolocationState();
        if (mockState === "default" && !window.isSecureContext) {
            reject(new Error("Current location is unavailable on insecure HTTP."));
            return;
        }
        if (!("geolocation" in navigator)) {
            reject(new Error("Geolocation is not supported by this browser."));
            return;
        }
        requestBrowserPosition(
            (position) => {
                const lat = position.coords.latitude;
                const lng = position.coords.longitude;
                localStorage.setItem("geolocation_granted", "true");
                localStorage.removeItem("geolocation_denied");
                updateLocateButtonVisuals();
                showUserGPSDot(lat, lng);
                resolve([lat, lng]);
            },
            (error) => {
                if (isGeolocationPermissionDenied(error)) {
                    localStorage.removeItem("geolocation_granted");
                    localStorage.setItem("geolocation_denied", "true");
                    updateLocateButtonVisuals();
                }
                reject(error);
            },
            { enableHighAccuracy: true, timeout: 8000, maximumAge: 30000 }
        );
    });
}

async function getCurrentStartCoords() {
    try {
        const coords = await getCurrentPositionCoords();
        const matchedRegion = resolveNamedRegionForCoords(coords[0], coords[1]);
        if (matchedRegion) {
            recordUserLocationForRegion(coords[0], coords[1], { forceAuto: true, preserveCamera: true });
            return coords;
        }
        showToast("Current location is outside routing zones. Cannot route from current location.");
    } catch (error) {
        console.warn("[Location] Failed to use current location:", error);
        if (isGeolocationPermissionDenied(error)) {
            showToast("Location permission denied. Check Safari & iPhone Location Services.");
            showLocationSettingsModal(error);
        } else if (isGeolocationTimeout(error)) {
            showToast("Location request timed out. Try again or tap the map.");
        } else if (isGeolocationPositionUnavailable(error)) {
            showToast("Location unavailable. Check iPhone Location Services or tap the map.");
        } else {
            showToast(error?.message || "Could not get current location.");
        }
    }
    return null;
}

function setHomeAsRoutePoint(target) {
    if (!homeLocation) {
        showToast(currentUser ? "Set your home location first." : "Log in and set your home location first.");
        openHomeSettingsView();
        return;
    }
    setRoutePoint(target, [homeLocation.lat, homeLocation.lng], {
        popup: "Home",
        icon: createCustomIcon("home"),
        label: "Home",
        startLabel: target === "start" ? "Home" : undefined,
        routeTitle: target === "end" ? "Home" : undefined
    });
    showToast(target === "start" ? "Home set as start." : "Home set as destination.");
}

async function routeFromHome() {
    if (!homeLocation) {
        showToast(currentUser ? "Set your home location first." : "Log in and set your home location first.");
        openHomeSettingsView();
        return;
    }

    stopHomeSelectionMode(true);
    const startCoords = await getCurrentStartCoords();
    if (!startCoords) return;
    setRoutePoint("start", startCoords, { popup: "Start Point (Your Location)", startLabel: "Current Location" });
    setHomeAsRoutePoint("end");
    updatePlaygroundStartText("Current Location");
    showToast("Routing to home from your current location.");
}

// ====================================
// USER PROFILE SETTINGS SYNC (OPTION A)
// ====================================

async function loadUserProfileConfig() {
    if (!currentUser) return;
    
    const storedAuth = localStorage.getItem("pocketbase_auth");
    if (!storedAuth) return;
    
    try {
        const authData = JSON.parse(storedAuth);
        const token = authData.token;
        
        const url = `${PB_URL}/api/collections/user_configs/records?filter=` + encodeURIComponent(`user='${currentUser.id}' && key='weights'`);
        const resp = await fetch(url, {
            headers: {
                "Authorization": `Bearer ${token}`
            }
        });
        
        if (resp.ok) {
            const data = await resp.json();
            const items = data.items || [];
            if (items.length > 0) {
                const overrideWeights = items[0].value;
                console.log("[Auth] Loaded custom user weights override from profile:", overrideWeights);
                
                // Apply overridden weights to the sliders
                for (const [key, val] of Object.entries(overrideWeights)) {
                    const slider = document.getElementById(`weight-${key}`);
                    const valDisplay = document.getElementById(`val-${key}`);
                    if (slider) {
                        slider.value = val;
                    }
                    if (valDisplay) {
                        valDisplay.textContent = `${val.toFixed(1)}x`;
                    }
                    DEFAULT_WEIGHTS[key] = val;
                }
                
                // Recalculate route if markers exist
                if (startMarker && endMarker) {
                    calculateRoute();
                }
            }
        }
    } catch (err) {
        console.error("[Auth] Failed to load user profile configs:", err);
    }
}

async function saveUserProfileConfig() {
    if (!currentUser) {
        showToast("Please log in to save settings.");
        return;
    }
    
    const storedAuth = localStorage.getItem("pocketbase_auth");
    if (!storedAuth) return;
    
    const saveBtn = document.getElementById("btn-save-profile");
    const originalHtml = saveBtn ? saveBtn.innerHTML : "";
    if (saveBtn) {
        saveBtn.disabled = true;
        saveBtn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Saving...';
    }
    
    try {
        const authData = JSON.parse(storedAuth);
        const token = authData.token;
        
        // Gather current slider weights
        const weights = getWeightsFromSliders();
        
        // Check if there is an existing override record
        const url = `${PB_URL}/api/collections/user_configs/records?filter=` + encodeURIComponent(`user='${currentUser.id}' && key='weights'`);
        const checkResp = await fetch(url, {
            headers: {
                "Authorization": `Bearer ${token}`
            }
        });
        
        if (!checkResp.ok) {
            throw new Error("Failed to check existing config.");
        }
        
        const checkData = await checkResp.json();
        const items = checkData.items || [];
        
        let resp;
        if (items.length > 0) {
            // Update existing record
            const recordId = items[0].id;
            resp = await fetch(`${PB_URL}/api/collections/user_configs/records/${recordId}`, {
                method: "PATCH",
                headers: {
                    "Content-Type": "application/json",
                    "Authorization": `Bearer ${token}`
                },
                body: JSON.stringify({
                    value: weights
                })
            });
        } else {
            // Create new record
            resp = await fetch(`${PB_URL}/api/collections/user_configs/records`, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "Authorization": `Bearer ${token}`
                },
                body: JSON.stringify({
                    user: currentUser.id,
                    key: "weights",
                    value: weights
                })
            });
        }
        
        if (resp.ok) {
            showToast("Settings saved to your profile successfully!");
        } else {
            const errorData = await resp.json();
            throw new Error(errorData.message || "Failed to save settings.");
        }
    } catch (err) {
        console.error("[Auth] Save settings error:", err);
        showToast("Error saving settings: " + err.message);
    } finally {
        if (saveBtn) {
            saveBtn.disabled = false;
            saveBtn.innerHTML = originalHtml;
        }
    }
}

async function resetUserWeights() {
    // 1. Reset client-side weights to system defaults
    Object.keys(SYSTEM_DEFAULT_WEIGHTS).forEach(key => {
        DEFAULT_WEIGHTS[key] = SYSTEM_DEFAULT_WEIGHTS[key];
        const slider = document.getElementById(`weight-${key}`);
        const valueSpan = document.getElementById(`val-${key}`);
        if (slider && valueSpan) {
            slider.value = SYSTEM_DEFAULT_WEIGHTS[key];
            valueSpan.textContent = `${SYSTEM_DEFAULT_WEIGHTS[key].toFixed(1)}x`;
        }
    });
    
    // 2. If logged in, delete from database
    if (currentUser) {
        const storedAuth = localStorage.getItem("pocketbase_auth");
        if (storedAuth) {
            try {
                const authData = JSON.parse(storedAuth);
                const token = authData.token;
                
                const url = `${PB_URL}/api/collections/user_configs/records?filter=` + encodeURIComponent(`user='${currentUser.id}' && key='weights'`);
                const checkResp = await fetch(url, {
                    headers: {
                        "Authorization": `Bearer ${token}`
                    }
                });
                
                if (checkResp.ok) {
                    const checkData = await checkResp.json();
                    const items = checkData.items || [];
                    if (items.length > 0) {
                        const recordId = items[0].id;
                        const delResp = await fetch(`${PB_URL}/api/collections/user_configs/records/${recordId}`, {
                            method: "DELETE",
                            headers: {
                                "Authorization": `Bearer ${token}`
                            }
                        });
                        if (delResp.ok) {
                            showToast("Profile settings reset to system defaults.");
                        }
                    }
                }
            } catch (err) {
                console.error("[Auth] Reset settings error:", err);
            }
        }
    } else {
        showToast("Settings reset to defaults.");
    }
    
    // 3. Recalculate route if applicable
    if (startMarker && endMarker) {
        calculateRoute();
    }
}

// --- Adventure History Rendering & Telemetry ---
let historyMarkers = [];
let historyPolylines = [];
let historyPreviewMap = null;
let historyPreviewLayers = [];
let historyPreviewRenderToken = 0;
let currentHistoryItems = [];
let currentHistoryRoute = null;
let isHistoryDetailEditing = false;

function getStoredAuthSession() {
    const storedAuth = localStorage.getItem("pocketbase_auth");
    if (!storedAuth) return null;
    try {
        const authData = JSON.parse(storedAuth);
        if (authData && authData.token && authData.record) return authData;
    } catch (e) {}
    return null;
}

function getLocalHistoryRoutes() {
    try {
        return JSON.parse(localStorage.getItem("colorado_bike_map_local_routes") || "[]");
    } catch (e) {
        return [];
    }
}

function saveLocalHistoryRoutes(routes) {
    localStorage.setItem("colorado_bike_map_local_routes", JSON.stringify(routes));
}

function getHistoryRouteTitle(route) {
    const displayName = (route.display_name || "").trim();
    return displayName || (route.end_point_name ? `${route.end_point_name} Route` : "Custom Route");
}

function escapeHtml(value) {
    return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
}

function formatHistoryDate(value) {
    if (!value) return "";
    return new Date(value).toLocaleDateString(undefined, {
        month: "long",
        day: "numeric",
        year: "numeric",
        hour: "2-digit",
        minute: "2-digit"
    });
}

function getPositiveNumber(value) {
    const numeric = Number(value);
    return Number.isFinite(numeric) && numeric > 0 ? numeric : null;
}

function getHistoryDisplayDistanceMeters(route) {
    return getPositiveNumber(route.actual_distance_meters)
        ?? 0;
}

function getHistoryDisplayDurationSeconds(route) {
    return getPositiveNumber(route.actual_duration_seconds)
        ?? 0;
}

function getHistoryDisplayAverageSpeedMps(route) {
    return getPositiveNumber(route.average_speed)
        ?? (getHistoryDisplayDurationSeconds(route) > 0
            ? getHistoryDisplayDistanceMeters(route) / getHistoryDisplayDurationSeconds(route)
            : 0);
}

function formatHistoryDuration(seconds) {
    if (seconds > 0 && seconds < 60) return "<1 min";
    return `${Math.ceil(seconds / 60)} min`;
}

function getRouteServerId(route) {
    return route.server_id || (route.synced ? route.id : null);
}

async function syncPendingRoutes() {
    const storedAuth = localStorage.getItem("pocketbase_auth");
    if (!storedAuth) return;
    
    const syncSetting = localStorage.getItem("cloud_sync_enabled");
    const isSyncEnabled = (syncSetting === null || syncSetting === "true");
    if (!isSyncEnabled) return;
    
    let localRoutes = getLocalHistoryRoutes();
    
    const unsynced = localRoutes.filter(r => !r.synced);
    if (unsynced.length === 0) return;
    
    console.log(`[Sync] Found ${unsynced.length} unsynced local routes. Syncing...`);
    
    try {
        const authData = JSON.parse(storedAuth);
        const token = authData.token;
        const userId = authData.record.id;
        
        const payload = {
            routes: unsynced.map(r => ({
                local_id: r.local_id || r.id,
                server_id: r.server_id || (r.id && !String(r.id).startsWith("local-") ? r.id : null),
                operation: r.deleted ? "delete" : "upsert",
                deleted: Boolean(r.deleted),
                display_name: r.display_name || "",
                notes: r.notes || "",
                start_lat: r.start_lat,
                start_lon: r.start_lon,
                end_lat: r.end_lat,
                end_lon: r.end_lon,
                start_point_name: r.start_point_name,
                end_point_name: r.end_point_name,
                start_near_name: r.start_near_name,
                end_near_name: r.end_near_name,
                route_geojson: r.route_geojson,
                total_length_meters: r.total_length_meters,
                total_estimated_time_seconds: r.total_estimated_time_seconds,
                status: r.status,
                started_at: r.started_at,
                ended_at: r.ended_at,
                ended_lat: r.ended_lat,
                ended_lon: r.ended_lon,
                device_type: "web",
                weights: r.weights || {},
                ticks: r.ticks || []
            }))
        };
        
        const base = typeof API_BASE !== "undefined" ? API_BASE : "";
        const resp = await fetch(`${base}/api/navigation/sync`, {
            method: "POST",
            headers: {
                ...getNavigationHeaders({ token })
            },
            body: JSON.stringify(payload)
        });
        
        if (resp.ok) {
            const data = await resp.json();
            const syncedMap = {};
            const syncedDeletes = new Set();
            data.synced_routes.forEach(item => {
                syncedMap[item.local_id] = item.server_id;
                if (item.operation === "delete") syncedDeletes.add(item.local_id);
            });
            
            localRoutes = localRoutes.filter(r => {
                const localId = r.local_id || r.id;
                const syncedDelete = r.deleted && (syncedMap[localId] || syncedDeletes.has(localId));
                return !syncedDelete;
            });

            localRoutes.forEach(r => {
                const localId = r.local_id || r.id;
                if (syncedMap[localId]) {
                    r.synced = true;
                    r.userId = userId;
                    r.server_id = syncedMap[localId];
                }
            });
            
            localStorage.setItem("colorado_bike_map_local_routes", JSON.stringify(localRoutes));
            console.log("[Sync] Batch sync successfully completed.");
            loadHistory();
        } else {
            console.error("[Sync] Sync request returned status:", resp.status);
        }
    } catch (err) {
        console.error("[Sync] Sync error:", err);
    }
}
window.syncPendingRoutes = syncPendingRoutes;
window.drawRoute = drawRoute;

let historyCurrentPage = 1;
let historyTotalPages = 1;
let historyTotalCount = 0;
let historyLoadedServerRoutes = [];
const HISTORY_PAGE_SIZE = 50;

function formatHistorySourceBadge(item) {
    const src = String(item?.external_source || "").trim();
    const mode = String(item?.transport_mode || "").trim();
    if (!src && !mode) return "";
    const srcLabel = src ? src.charAt(0).toUpperCase() + src.slice(1) : "";
    const modeLabel = mode ? mode.replace(/_/g, " ").replace(/\b\w/g, c => c.toUpperCase()) : "";
    const label = [srcLabel, modeLabel].filter(Boolean).join(" · ");
    return `<span class="history-source-badge">${escapeHtml(label)}</span>`;
}

async function loadHistory(options = {}) {
    const append = Boolean(options && options.append);
    const historyListContainer = document.getElementById("history-list");
    if (!historyListContainer) return;
    
    const storedAuth = localStorage.getItem("pocketbase_auth");
    let user = null;
    let token = null;
    if (storedAuth) {
        try {
            const authData = JSON.parse(storedAuth);
            if (authData && authData.token && authData.record) {
                user = authData.record;
                token = authData.token;
            }
        } catch(e) {}
    }
    
    const syncSetting = localStorage.getItem("cloud_sync_enabled");
    const isSyncEnabled = user && (syncSetting === null || syncSetting === "true");
    
    if (!append) {
        historyCurrentPage = 1;
        historyTotalPages = 1;
        historyTotalCount = 0;
        historyLoadedServerRoutes = [];
    } else {
        historyCurrentPage += 1;
    }

    if (isSyncEnabled) {
        try {
            const url = `${API_BASE}/api/navigation/history?page=${historyCurrentPage}&per_page=${HISTORY_PAGE_SIZE}`;
            const response = await fetch(url, {
                headers: getNavigationHeaders({ token })
            });
            if (response.ok) {
                const pageRoutes = await response.json();
                const totalPagesHeader = parseInt(response.headers.get("X-Total-Pages") || "1", 10);
                const totalCountHeader = parseInt(response.headers.get("X-Total-Count") || String(pageRoutes.length), 10);
                historyTotalPages = Number.isFinite(totalPagesHeader) && totalPagesHeader > 0 ? totalPagesHeader : 1;
                historyTotalCount = Number.isFinite(totalCountHeader) ? totalCountHeader : pageRoutes.length;
                historyLoadedServerRoutes = append
                    ? historyLoadedServerRoutes.concat(pageRoutes)
                    : pageRoutes;
            }
        } catch (err) {
            console.error("Failed to load telemetry history from server:", err);
        }
    }
    const serverRoutes = historyLoadedServerRoutes;
    
    let localRoutes = [];
    try {
        localRoutes = JSON.parse(localStorage.getItem("colorado_bike_map_local_routes") || "[]");
    } catch (e) {}
    
    const filteredLocalRoutes = localRoutes.filter(r => {
        if (r.deleted) return false;
        if (user) {
            return r.userId === user.id || r.userId === null;
        } else {
            return r.userId === null;
        }
    });
    
    const combinedMap = {};
    filteredLocalRoutes.forEach(r => {
        combinedMap[r.server_id || r.id] = { ...r, id: r.server_id || r.id };
    });
    serverRoutes.filter(r => !r.deleted).forEach(r => {
        combinedMap[r.id] = r;
    });
    
    const items = Object.values(combinedMap).sort((a, b) => {
        return new Date(b.started_at) - new Date(a.started_at);
    });
    currentHistoryItems = items;
    
    if (items.length === 0) {
        historyListContainer.innerHTML = '<p class="subtext" style="color: var(--text-secondary); text-align: center; padding: 20px 0;">No saved adventures yet. Log some routes to see them here.</p>';
        return;
    }
    
    historyListContainer.innerHTML = "";
    items.forEach(item => {
        const el = document.createElement("div");
        el.className = "history-item";
        el.setAttribute("data-id", item.id);
        
        const date = new Date(item.started_at).toLocaleDateString(undefined, {
            month: "short",
            day: "numeric",
            hour: "2-digit",
            minute: "2-digit"
        });
        
        const displayMiles = (getHistoryDisplayDistanceMeters(item) / 1609.34).toFixed(2);
        const displayDuration = formatHistoryDuration(getHistoryDisplayDurationSeconds(item));
        const speedMph = (getHistoryDisplayAverageSpeedMps(item) * 2.23694).toFixed(1);
        
        el.innerHTML = `
            <div class="history-header">
                <span class="history-title">${escapeHtml(getHistoryRouteTitle(item))}${formatHistorySourceBadge(item)}</span>
                <span class="history-date">${date}</span>
            </div>
            <div class="history-stats">
                <div class="history-stat-box">
                    <span class="label">Distance</span>
                    <span class="value">${displayMiles} mi</span>
                </div>
                <div class="history-stat-box">
                    <span class="label">Duration</span>
                    <span class="value">${displayDuration}</span>
                </div>
                <div class="history-stat-box">
                    <span class="label">Speed</span>
                    <span class="value">${speedMph} mph</span>
                </div>
            </div>
            <div class="history-endpoints">
                <div class="history-endpoints-row">
                    <i class="fa-solid fa-circle-dot"></i>
                    <span>${escapeHtml(getHistoryEndpointName(item, "start"))}</span>
                </div>
                <div class="history-endpoints-row">
                    <i class="fa-solid fa-circle"></i>
                    <span>${escapeHtml(getHistoryEndpointName(item, "end"))}</span>
                </div>
            </div>
        `;
        
        el.addEventListener("click", () => {
            document.querySelectorAll(".history-item").forEach(x => x.classList.remove("active"));
            el.classList.add("active");
            showHistoryDetail(item.id);
        });
        
        historyListContainer.appendChild(el);
    });

    if (isSyncEnabled && historyCurrentPage < historyTotalPages) {
        const remaining = Math.max(0, historyTotalCount - historyLoadedServerRoutes.length);
        const loadMoreBtn = document.createElement("button");
        loadMoreBtn.type = "button";
        loadMoreBtn.className = "btn btn-secondary history-load-more-btn";
        loadMoreBtn.textContent = remaining > 0
            ? `Load more (${remaining} remaining)`
            : "Load more";
        loadMoreBtn.addEventListener("click", () => {
            loadMoreBtn.disabled = true;
            loadHistory({ append: true });
        });
        historyListContainer.appendChild(loadMoreBtn);
    }
}

function getHistoryEndpointName(route, endpoint) {
    const nearName = String(route?.[`${endpoint}_near_name`] || "").trim();
    if (nearName) return nearName;

    const pointName = String(route?.[`${endpoint}_point_name`] || "").trim();
    if (pointName && pointName !== "Start Point" && pointName !== "Destination") return pointName;

    const lat = Number(route?.[`${endpoint}_lat`]);
    const lon = Number(route?.[`${endpoint}_lon`]);
    return Number.isFinite(lat) && Number.isFinite(lon)
        ? `${lat.toFixed(5)}, ${lon.toFixed(5)}`
        : pointName || (endpoint === "start" ? "Start Point" : "Destination");
}

async function showHistoryDetail(routeId) {
    const route = currentHistoryItems.find(item =>
        item.id === routeId || item.local_id === routeId || item.server_id === routeId
    );
    if (!route) return;

    currentHistoryRoute = route;
    isHistoryDetailEditing = false;

    document.getElementById("history-list")?.classList.add("hidden");
    document.getElementById("history-detail")?.classList.remove("hidden");
    renderHistoryDetail(route);
    renderHistoryMapPreview(route);
}

async function openCompletedRouteHistory(routeId) {
    if (!routeId) return;

    if (typeof loadHistory === "function") {
        await loadHistory();
    }

    switchAppSection("history");
    const activeRoute = currentHistoryItems.find(item =>
        item.id === routeId || item.local_id === routeId || item.server_id === routeId
    );
    const activeId = activeRoute?.id || routeId;
    document.querySelectorAll(".history-item").forEach(item => {
        const itemId = item.getAttribute("data-id");
        item.classList.toggle("active", itemId === activeId);
    });
    showHistoryDetail(routeId);
}

function hideHistoryDetail() {
    currentHistoryRoute = null;
    isHistoryDetailEditing = false;
    destroyHistoryMapPreview();
    document.getElementById("history-detail")?.classList.add("hidden");
    document.getElementById("history-list")?.classList.remove("hidden");
}

function renderHistoryDetail(route) {
    const titleInput = document.getElementById("history-detail-title");
    const notesInput = document.getElementById("history-detail-notes");
    const editIcon = document.querySelector("#btn-history-detail-edit i");

    if (titleInput) {
        titleInput.value = getHistoryRouteTitle(route);
        titleInput.readOnly = !isHistoryDetailEditing;
    }
    if (notesInput) {
        notesInput.value = route.notes || "";
        notesInput.readOnly = !isHistoryDetailEditing;
    }
    if (editIcon) {
        editIcon.className = isHistoryDetailEditing ? "fa-solid fa-check" : "fa-solid fa-pen";
    }

    const miles = (getHistoryDisplayDistanceMeters(route) / 1609.34).toFixed(2);
    const duration = formatHistoryDuration(getHistoryDisplayDurationSeconds(route));
    const speedMph = (getHistoryDisplayAverageSpeedMps(route) * 2.23694).toFixed(1);

    const dateEl = document.getElementById("history-detail-date");
    if (dateEl) dateEl.textContent = formatHistoryDate(route.started_at);
    document.getElementById("history-detail-distance").textContent = `${miles} mi`;
    document.getElementById("history-detail-duration").textContent = duration;
    document.getElementById("history-detail-speed").textContent = `${speedMph} mph`;
}

async function toggleHistoryDetailEdit() {
    if (!currentHistoryRoute) return;
    if (!isHistoryDetailEditing) {
        isHistoryDetailEditing = true;
        renderHistoryDetail(currentHistoryRoute);
        document.getElementById("history-detail-title")?.focus();
        return;
    }

    const title = document.getElementById("history-detail-title")?.value.trim() || getHistoryRouteTitle(currentHistoryRoute);
    const notes = document.getElementById("history-detail-notes")?.value.trim() || "";
    isHistoryDetailEditing = false;
    await updateHistoryRoute(currentHistoryRoute, { display_name: title, notes });
}

async function updateHistoryRoute(route, changes) {
    const routeId = route.id;
    let localRoutes = getLocalHistoryRoutes();
    const localIndex = localRoutes.findIndex(r => r.id === routeId || r.local_id === routeId || r.server_id === routeId);

    if (localIndex >= 0) {
        localRoutes[localIndex] = {
            ...localRoutes[localIndex],
            ...changes,
            synced: false,
            updated_at: new Date().toISOString()
        };
        saveLocalHistoryRoutes(localRoutes);
        currentHistoryRoute = localRoutes[localIndex];
    } else {
        currentHistoryRoute = { ...route, ...changes };
    }

    const authData = getStoredAuthSession();
    const serverId = getRouteServerId(route);
    if (authData && serverId) {
        try {
            const resp = await fetch(`${API_BASE}/api/navigation/${serverId}`, {
                method: "PATCH",
                headers: {
                    ...getNavigationHeaders(authData)
                },
                body: JSON.stringify(changes)
            });
            if (resp.ok) {
                const updated = await resp.json();
                currentHistoryRoute = { ...currentHistoryRoute, ...updated, synced: true, server_id: updated.id };
                if (localIndex >= 0) {
                    localRoutes = getLocalHistoryRoutes();
                    localRoutes[localIndex] = { ...localRoutes[localIndex], ...updated, synced: true, server_id: updated.id };
                    saveLocalHistoryRoutes(localRoutes);
                }
            }
        } catch (err) {
            console.error("Failed to update route history remotely:", err);
        }
    } else {
        await syncPendingRoutes();
    }

    showToast("Route details saved.");
    await loadHistory();
    if (currentHistoryRoute) {
        const refreshed = currentHistoryItems.find(item =>
            item.id === currentHistoryRoute.id ||
            item.local_id === currentHistoryRoute.local_id ||
            item.server_id === currentHistoryRoute.server_id ||
            item.id === currentHistoryRoute.server_id ||
            item.server_id === currentHistoryRoute.id
        ) || currentHistoryRoute;
        currentHistoryRoute = refreshed;
        renderHistoryDetail(refreshed);
        renderHistoryMapPreview(refreshed);
    }
}

async function deleteHistoryRoute(route) {
    if (!route) return;
    if (!confirm("Remove this route from history?")) return;

    const routeId = route.id;
    let localRoutes = getLocalHistoryRoutes();
    const localIndex = localRoutes.findIndex(r => r.id === routeId || r.local_id === routeId || r.server_id === routeId);
    const authData = getStoredAuthSession();
    const serverId = getRouteServerId(route);

    if (localIndex >= 0) {
        if (serverId && authData) {
            localRoutes[localIndex] = { ...localRoutes[localIndex], deleted: true, synced: false };
        } else {
            localRoutes.splice(localIndex, 1);
        }
        saveLocalHistoryRoutes(localRoutes);
    }

    if (authData && serverId) {
        try {
            const resp = await fetch(`${API_BASE}/api/navigation/${serverId}`, {
                method: "DELETE",
                headers: getNavigationHeaders(authData)
            });
            if (!resp.ok) throw new Error(`Delete failed with status ${resp.status}`);
            localRoutes = getLocalHistoryRoutes().filter(r => !(r.id === routeId || r.local_id === routeId || r.server_id === serverId));
            saveLocalHistoryRoutes(localRoutes);
        } catch (err) {
            console.error("Failed to delete route history remotely:", err);
            await syncPendingRoutes();
        }
    }

    clearHistoryMapLayers();
    hideHistoryDetail();
    await loadHistory();
    showToast("Route removed from history.");
}

function destroyHistoryMapPreview() {
    historyPreviewRenderToken += 1;
    historyPreviewLayers = [];
    if (historyPreviewMap) {
        historyPreviewMap.remove();
        historyPreviewMap = null;
    }
    const container = document.getElementById("history-map-preview-map");
    if (container) container.innerHTML = "";
}

async function resolveHistoryRouteDetails(route) {
    let localRoute = null;
    const routeIds = new Set([route?.id, route?.local_id, route?.server_id].filter(Boolean));

    try {
        localRoute = getLocalHistoryRoutes().find(item =>
            !item.deleted && [item.id, item.local_id, item.server_id].some(id => routeIds.has(id))
        );
    } catch (e) {}

    const cachedRoute = localRoute || route;
    // History list records may include the planned GeoJSON but omit server ticks.
    // Only treat the cache as complete when it has the recorded GPS trace.
    if (cachedRoute?.ticks?.length) {
        return cachedRoute;
    }

    const serverId = getRouteServerId(route);
    const authData = getStoredAuthSession();
    if (!serverId || !authData) {
        return cachedRoute;
    }

    const response = await fetch(`${API_BASE}/api/navigation/${serverId}`, {
        headers: getNavigationHeaders(authData)
    });
    if (!response.ok) throw new Error("Failed to fetch route preview details");
    const serverRoute = await response.json();
    return { ...cachedRoute, ...serverRoute, server_id: serverRoute.id };
}

function collectGeoJsonLinePaths(geojson) {
    const paths = [];

    function addGeometry(geometry) {
        if (!geometry) return;
        if (geometry.type === "LineString") {
            const path = geometry.coordinates
                .filter(coord => Array.isArray(coord) && coord.length >= 2)
                .map(coord => [coord[1], coord[0]]);
            if (path.length >= 2) paths.push(path);
            return;
        }
        if (geometry.type === "MultiLineString") {
            geometry.coordinates.forEach(line => addGeometry({ type: "LineString", coordinates: line }));
            return;
        }
        if (geometry.type === "GeometryCollection") {
            geometry.geometries.forEach(addGeometry);
        }
    }

    if (geojson?.type === "FeatureCollection") {
        geojson.features.forEach(feature => addGeometry(feature.geometry));
    } else if (geojson?.type === "Feature") {
        addGeometry(geojson.geometry);
    } else {
        addGeometry(geojson);
    }

    return paths;
}

function getHistoryPreviewPaths(route) {
    const tickPath = (route?.ticks || [])
        .slice()
        .sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp))
        .filter(tick => Number.isFinite(Number(tick.lat)) && Number.isFinite(Number(tick.lon)))
        .map(tick => [Number(tick.lat), Number(tick.lon)]);
    if (tickPath.length >= 2) return [tickPath];

    return [];
}

async function renderHistoryMapPreview(route) {
    const container = document.getElementById("history-map-preview-map");
    if (!container || !route) return;

    const renderToken = ++historyPreviewRenderToken;
    if (historyPreviewMap) {
        historyPreviewMap.remove();
        historyPreviewMap = null;
    }
    container.innerHTML = "";
    historyPreviewLayers = [];

    try {
        const detailRoute = await resolveHistoryRouteDetails(route);
        if (renderToken !== historyPreviewRenderToken || currentHistoryRoute?.id !== route.id) return;

        historyPreviewMap = new maplibregl.Map({
            container,
            style: getMapStyleUrl(currentMapTheme),
            interactive: false,
            attributionControl: false,
            center: [BOULDER_CO[1], BOULDER_CO[0]],
            zoom: ZOOM_LEVEL
        });

        const paths = getHistoryPreviewPaths(detailRoute);
        const recordedPath = (detailRoute.ticks || [])
            .slice()
            .sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp))
            .filter(tick => Number.isFinite(Number(tick.lat)) && Number.isFinite(Number(tick.lon)))
            .map(tick => [Number(tick.lat), Number(tick.lon)]);
        const startLatLng = recordedPath[0];
        const endLatLng = recordedPath.at(-1);

        const previewLineFeatures = paths
            .map(path => latLngCoordsToGeoJson(path))
            .filter(coords => coords.length >= 2)
            .map(coords => ({
                type: "Feature",
                geometry: { type: "LineString", coordinates: coords },
                properties: {}
            }));

        const previewPointFeatures = [];
        if (recordedPath.length === 1 && startLatLng.every(Number.isFinite)) {
            previewPointFeatures.push({
                type: "Feature",
                geometry: { type: "Point", coordinates: [startLatLng[1], startLatLng[0]] },
                properties: { color: "#64ffda" }
            });
        } else if (recordedPath.length >= 2 && startLatLng.every(Number.isFinite)) {
            previewPointFeatures.push({
                type: "Feature",
                geometry: { type: "Point", coordinates: [startLatLng[1], startLatLng[0]] },
                properties: { color: "#00e676" }
            });
        }
        if (recordedPath.length >= 2 && endLatLng.every(Number.isFinite)) {
            previewPointFeatures.push({
                type: "Feature",
                geometry: { type: "Point", coordinates: [endLatLng[1], endLatLng[0]] },
                properties: { color: "#ff1744" }
            });
        }

        const boundsPoints = paths.flat().concat(recordedPath.filter(point => point.every(Number.isFinite)));

        historyPreviewMap.on("style.load", () => {
            if (!historyPreviewMap || renderToken !== historyPreviewRenderToken) return;
            for (const lid of OFFICIAL_BIKE_ROUTE_LAYER_IDS) {
                if (historyPreviewMap.getLayer(lid)) {
                    historyPreviewMap.setLayoutProperty(lid, "visibility", "none");
                }
            }
            historyPreviewMap.addSource("history-preview-lines", {
                type: "geojson",
                data: { type: "FeatureCollection", features: previewLineFeatures }
            });
            historyPreviewMap.addLayer({
                id: "history-preview-lines-layer",
                type: "line",
                source: "history-preview-lines",
                layout: { "line-cap": "round", "line-join": "round" },
                paint: {
                    "line-color": "#64ffda",
                    "line-width": 4.5,
                    "line-opacity": 0.95
                }
            });
            historyPreviewMap.addSource("history-preview-points", {
                type: "geojson",
                data: { type: "FeatureCollection", features: previewPointFeatures }
            });
            historyPreviewMap.addLayer({
                id: "history-preview-points-layer",
                type: "circle",
                source: "history-preview-points",
                paint: {
                    "circle-radius": 6,
                    "circle-color": ["coalesce", ["get", "color"], "#64ffda"],
                    "circle-stroke-color": "#ffffff",
                    "circle-stroke-width": 2
                }
            });
            if (boundsPoints.length) {
                fitMapToLatLngs(historyPreviewMap, boundsPoints, { padding: 20, duration: 0, animate: false });
            }
        });
        setTimeout(() => historyPreviewMap?.resize(), 50);
    } catch (err) {
        console.error("Failed to render history map preview:", err);
        container.innerHTML = "";
    }
}

function initializeHistoryDetailControls() {
    document.getElementById("btn-history-detail-back")?.addEventListener("click", hideHistoryDetail);
    document.getElementById("btn-history-detail-edit")?.addEventListener("click", toggleHistoryDetailEdit);
    document.getElementById("btn-history-view-map")?.addEventListener("click", () => {
        if (currentHistoryRoute) loadHistoryRouteOnMap(currentHistoryRoute.id);
    });
    document.getElementById("history-map-preview")?.addEventListener("click", () => {
        if (currentHistoryRoute) loadHistoryRouteOnMap(currentHistoryRoute.id);
    });
    document.getElementById("btn-history-delete")?.addEventListener("click", () => deleteHistoryRoute(currentHistoryRoute));
}

async function loadHistoryRouteOnMap(routeId) {
    clearRoute();
    clearHistoryMapLayers();
    activePlanMapSource = "history";
    switchAppSection("plan");
    
    let localRoute = null;
    try {
        const localRoutes = getLocalHistoryRoutes();
        localRoute = localRoutes.find(r => !r.deleted && (r.id === routeId || r.local_id === routeId || r.server_id === routeId));
    } catch (e) {}
    
    try {
        let route;
        if (localRoute) {
            route = localRoute;
            console.log("[History] Loaded route details from local storage cache.");
        } else {
            const authData = getStoredAuthSession();
            const response = await fetch(`${API_BASE}/api/navigation/${routeId}`, {
                headers: getNavigationHeaders(authData)
            });
            if (!response.ok) throw new Error("Failed to fetch route details");
            route = await response.json();
        }
        
        const tickCoords = (route.ticks || [])
            .slice()
            .sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp))
            .filter(tick => Number.isFinite(Number(tick.lat)) && Number.isFinite(Number(tick.lon)))
            .map(tick => [Number(tick.lat), Number(tick.lon)]);

        if (tickCoords.length > 0) {
            if (tickCoords.length >= 2) {
                const startMarkerLoc = createPinMarker(tickCoords[0], {
                    draggable: false,
                    icon: createCustomIcon("green"),
                    popupHtml: `<strong>Recorded start:</strong> ${tickCoords[0][0].toFixed(5)}, ${tickCoords[0][1].toFixed(5)}`
                });
                historyMarkers.push(startMarkerLoc);

                const endMarkerLoc = createPinMarker(tickCoords.at(-1), {
                    draggable: false,
                    icon: createCustomIcon("red"),
                    popupHtml: `<strong>Recorded end:</strong> ${tickCoords.at(-1)[0].toFixed(5)}, ${tickCoords.at(-1)[1].toFixed(5)}`
                });
                historyMarkers.push(endMarkerLoc);

                updateDynamicOverlaySource("historyLine", "history-route-line", {
                    type: "FeatureCollection",
                    features: [{
                        type: "Feature",
                        geometry: {
                            type: "LineString",
                            coordinates: latLngCoordsToGeoJson(tickCoords)
                        },
                        properties: {}
                    }]
                });
                updateDynamicOverlaySource("historyPoint", "history-route-point", EMPTY_FEATURE_COLLECTION);
            } else if (tickCoords.length === 1) {
                updateDynamicOverlaySource("historyLine", "history-route-line", EMPTY_FEATURE_COLLECTION);
                updateDynamicOverlaySource("historyPoint", "history-route-point", {
                    type: "FeatureCollection",
                    features: [{
                        type: "Feature",
                        geometry: {
                            type: "Point",
                            coordinates: [tickCoords[0][1], tickCoords[0][0]]
                        },
                        properties: {}
                    }]
                });
            }

            fitMapToLatLngs(map, tickCoords, getFitBoundsOptions());
        } else {
            map.easeTo({ center: [BOULDER_CO[1], BOULDER_CO[0]], zoom: ZOOM_LEVEL, duration: 400 });
        }

        const historyAnchor = tickCoords.length > 0
            ? { lat: tickCoords[0][0], lng: tickCoords[0][1] }
            : (Number.isFinite(Number(route.start_lat)) && Number.isFinite(Number(route.start_lon))
                ? { lat: Number(route.start_lat), lng: Number(route.start_lon) }
                : null);
        syncAutoRegion({
            force: true,
            explicitCoords: historyAnchor,
            explicitRegion: route.region,
            preserveCamera: true
        });
        
        const distanceMiles = (getHistoryDisplayDistanceMeters(route) / 1609.34).toFixed(2);
        const duration = formatHistoryDuration(getHistoryDisplayDurationSeconds(route));
        const avgSpeedMph = (getHistoryDisplayAverageSpeedMps(route) * 2.23694).toFixed(1);
        
        document.getElementById("info-distance").innerHTML = `
            <strong>Actual:</strong> ${distanceMiles} mi<br>
            <strong>Duration:</strong> ${duration}<br>
            <strong>Avg Speed:</strong> ${avgSpeedMph} mph
        `;
        
        const costContainer = document.getElementById("info-cost-container");
        if (costContainer) {
            costContainer.style.display = "none";
        }
        
        const startNavBtn = document.getElementById("btn-start-nav");
        if (startNavBtn) {
            startNavBtn.style.display = "none";
        }
        const tbtContainer = document.getElementById("turn-by-turn-container");
        if (tbtContainer) {
            tbtContainer.classList.add("hidden");
        }
        clearElevationProfile();
        
        document.getElementById("route-info").classList.remove("hidden");
        updateSaveRouteButtonState();
        
    } catch (err) {
        console.error("Error drawing history route:", err);
        activePlanMapSource = "planner";
        alert("Unable to draw history route telemetry on map.");
    }
}

function clearHistoryMapLayers() {
    historyMarkers.forEach(m => removeMapMarker(m));
    historyMarkers = [];
    historyPolylines = [];
    updateDynamicOverlaySource("historyLine", "history-route-line", EMPTY_FEATURE_COLLECTION);
    updateDynamicOverlaySource("historyPoint", "history-route-point", EMPTY_FEATURE_COLLECTION);
}


// --- Elevation Profile Chart & Interactive Map Scrubbing ---

let elevationScrubMarker = null;
let activeElevationProfile = null;
let activeElevationSegments = null;

function clearElevationScrubMarker() {
    if (elevationScrubMarker) {
        removeMapMarker(elevationScrubMarker);
        elevationScrubMarker = null;
    }
    const readout = document.getElementById("elevation-scrub-readout");
    if (readout) readout.classList.add("hidden");
    const crosshair = document.getElementById("elevation-scrub-line");
    if (crosshair) crosshair.setAttribute("opacity", "0");
    const dot = document.getElementById("elevation-scrub-dot");
    if (dot) dot.setAttribute("opacity", "0");
}

function clearElevationProfile() {
    clearElevationScrubMarker();
    activeElevationProfile = null;
    activeElevationSegments = null;
    const box = document.getElementById("route-elevation-box");
    if (box) box.classList.add("hidden");
    const svg = document.getElementById("elevation-profile-svg");
    if (svg) svg.innerHTML = "";
}

function _interpolateRouteCoordAtDistance(segments, targetDistMeters) {
    if (!Array.isArray(segments) || segments.length === 0) return null;
    let cum = 0;
    for (const seg of segments) {
        const len = Number(seg.length || 0);
        const coords = seg.coords;
        if (Array.isArray(coords) && coords.length >= 2) {
            if (cum + len >= targetDistMeters || len <= 0) {
                const t = len > 0 ? Math.max(0, Math.min(1, (targetDistMeters - cum) / len)) : 0;
                const p0 = coords[0];
                const p1 = coords[coords.length - 1];
                return [
                    p0[0] + (p1[0] - p0[0]) * t,
                    p0[1] + (p1[1] - p0[1]) * t
                ];
            }
        }
        cum += len;
    }
    const lastSeg = segments[segments.length - 1];
    if (lastSeg && Array.isArray(lastSeg.coords) && lastSeg.coords.length > 0) {
        return lastSeg.coords[lastSeg.coords.length - 1];
    }
    return null;
}

function _elevationGradeColor(gradePct) {
    const g = Number(gradePct || 0);
    if (g > 6.0) return "#f87171";
    if (g > 3.0) return "#fbbf24";
    return "#34d399";
}

function renderElevationProfile(elevationSummary, elevationProfile, segments) {
    const box = document.getElementById("route-elevation-box");
    const svg = document.getElementById("elevation-profile-svg");
    const wrap = document.getElementById("elevation-chart-wrap");
    if (!box || !svg || !wrap) return;

    if (
        !elevationSummary ||
        !Array.isArray(elevationProfile) ||
        elevationProfile.length < 2
    ) {
        clearElevationProfile();
        return;
    }

    clearElevationScrubMarker();
    activeElevationProfile = elevationProfile;
    activeElevationSegments = Array.isArray(segments) ? segments : [];

    const M_TO_FT = 3.28084;
    const ascentFt = Math.round((Number(elevationSummary.total_ascent_meters) || 0) * M_TO_FT);
    const descentFt = Math.round((Number(elevationSummary.total_descent_meters) || 0) * M_TO_FT);
    const maxGrade = Number(elevationSummary.max_grade_pct || 0);

    const ascentEl = document.getElementById("info-elevation-ascent");
    const descentEl = document.getElementById("info-elevation-descent");
    const maxGradeEl = document.getElementById("info-elevation-max-grade");
    if (ascentEl) {
        ascentEl.textContent = `↑ ${ascentFt.toLocaleString()} ft`;
        ascentEl.title = `${Math.round(elevationSummary.total_ascent_meters || 0)} m ascent`;
    }
    if (descentEl) {
        descentEl.textContent = `↓ ${descentFt.toLocaleString()} ft`;
        descentEl.title = `${Math.round(elevationSummary.total_descent_meters || 0)} m descent`;
    }
    if (maxGradeEl) {
        maxGradeEl.textContent = `Max ${maxGrade.toFixed(1)}%`;
    }

    const W = 320;
    const H = 92;
    const padLeft = 4;
    const padRight = 4;
    const padTop = 14;
    const padBottom = 16;
    const plotW = W - padLeft - padRight;
    const plotH = H - padTop - padBottom;

    const totalDist = Math.max(1, Number(elevationProfile[elevationProfile.length - 1].distance_meters || 1));
    let minE = Infinity;
    let maxE = -Infinity;
    elevationProfile.forEach(pt => {
        const e = Number(pt.elevation_meters || 0);
        if (e < minE) minE = e;
        if (e > maxE) maxE = e;
    });
    const spanE = Math.max(15.0, maxE - minE);
    const minPlotE = minE - spanE * 0.08;
    const maxPlotE = maxE + spanE * 0.08;
    const plotSpanE = Math.max(1, maxPlotE - minPlotE);

    const pts = elevationProfile.map(pt => {
        const x = padLeft + (Number(pt.distance_meters || 0) / totalDist) * plotW;
        const y = padTop + (1 - (Number(pt.elevation_meters || 0) - minPlotE) / plotSpanE) * plotH;
        return { x, y, raw: pt };
    });

    const areaPoints = [
        `${pts[0].x.toFixed(1)},${(padTop + plotH).toFixed(1)}`,
        ...pts.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`),
        `${pts[pts.length - 1].x.toFixed(1)},${(padTop + plotH).toFixed(1)}`
    ].join(" ");

    let coloredLines = "";
    for (let i = 1; i < pts.length; i++) {
        const p0 = pts[i - 1];
        const p1 = pts[i];
        const stroke = _elevationGradeColor(p1.raw.grade_pct);
        coloredLines += `<line x1="${p0.x.toFixed(1)}" y1="${p0.y.toFixed(1)}" x2="${p1.x.toFixed(1)}" y2="${p1.y.toFixed(1)}" stroke="${stroke}" stroke-width="2.2" stroke-linecap="round" />`;
    }

    const minFt = Math.round(minE * M_TO_FT);
    const maxFt = Math.round(maxE * M_TO_FT);
    const totalMi = (totalDist / 1609.344).toFixed(1);

    svg.innerHTML = `
        <defs>
            <linearGradient id="elevAreaGrad" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="#38bdf8" stop-opacity="0.32" />
                <stop offset="100%" stop-color="#38bdf8" stop-opacity="0.03" />
            </linearGradient>
        </defs>
        <line x1="${padLeft}" y1="${padTop}" x2="${W - padRight}" y2="${padTop}" stroke="rgba(148,163,184,0.16)" stroke-dasharray="3 3" />
        <line x1="${padLeft}" y1="${padTop + plotH}" x2="${W - padRight}" y2="${padTop + plotH}" stroke="rgba(148,163,184,0.22)" />
        <polygon points="${areaPoints}" fill="url(#elevAreaGrad)" />
        ${coloredLines}
        <text x="${padLeft + 2}" y="${padTop - 3}" fill="#94a3b8" font-size="9" font-family="system-ui, sans-serif">${maxFt.toLocaleString()} ft</text>
        <text x="${padLeft + 2}" y="${H - 3}" fill="#64748b" font-size="9" font-family="system-ui, sans-serif">${minFt.toLocaleString()} ft</text>
        <text x="${W - padRight - 2}" y="${H - 3}" text-anchor="end" fill="#64748b" font-size="9" font-family="system-ui, sans-serif">${totalMi} mi</text>
        <line id="elevation-scrub-line" x1="0" y1="${padTop}" x2="0" y2="${padTop + plotH}" stroke="#38bdf8" stroke-width="1.2" stroke-dasharray="2 2" opacity="0" />
        <circle id="elevation-scrub-dot" cx="0" cy="0" r="3.8" fill="#38bdf8" stroke="#ffffff" stroke-width="1.5" opacity="0" />
    `;

    const handleScrub = (clientX) => {
        if (!activeElevationProfile || activeElevationProfile.length < 2) return;
        const rect = wrap.getBoundingClientRect();
        if (!rect.width) return;
        const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
        const idx = Math.round(ratio * (pts.length - 1));
        const pt = pts[idx];
        if (!pt) return;

        const crosshair = document.getElementById("elevation-scrub-line");
        const dot = document.getElementById("elevation-scrub-dot");
        const readout = document.getElementById("elevation-scrub-readout");
        if (crosshair) {
            crosshair.setAttribute("x1", pt.x.toFixed(1));
            crosshair.setAttribute("x2", pt.x.toFixed(1));
            crosshair.setAttribute("opacity", "1");
        }
        if (dot) {
            dot.setAttribute("cx", pt.x.toFixed(1));
            dot.setAttribute("cy", pt.y.toFixed(1));
            dot.setAttribute("opacity", "1");
        }
        if (readout) {
            const mi = (Number(pt.raw.distance_meters || 0) / 1609.344).toFixed(2);
            const ft = Math.round(Number(pt.raw.elevation_meters || 0) * M_TO_FT);
            const g = Number(pt.raw.grade_pct || 0);
            const gStr = `${g > 0 ? "+" : ""}${g.toFixed(1)}%`;
            readout.textContent = `${mi} mi · ${ft.toLocaleString()} ft · ${gStr}`;
            readout.classList.remove("hidden");
        }

        const coord = _interpolateRouteCoordAtDistance(activeElevationSegments, Number(pt.raw.distance_meters || 0));
        if (coord && map) {
            if (!elevationScrubMarker) {
                const el = document.createElement("div");
                el.className = "elevation-scrub-marker";
                elevationScrubMarker = new maplibregl.Marker({ element: el, anchor: "center" })
                    .setLngLat([coord[1], coord[0]])
                    .addTo(map);
            } else {
                elevationScrubMarker.setLngLat([coord[1], coord[0]]);
            }
        }
    };

    wrap.onmousemove = (ev) => handleScrub(ev.clientX);
    wrap.onmouseleave = () => clearElevationScrubMarker();
    wrap.ontouchstart = (ev) => {
        if (ev.touches && ev.touches[0]) handleScrub(ev.touches[0].clientX);
    };
    wrap.ontouchmove = (ev) => {
        if (ev.touches && ev.touches[0]) handleScrub(ev.touches[0].clientX);
    };
    wrap.ontouchend = () => clearElevationScrubMarker();

    box.classList.remove("hidden");
}
