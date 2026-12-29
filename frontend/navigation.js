// Navigation Module for Colorado Bike Map
// GPS tracking, heading-up map, voice turn-by-turn guidance

const Navigation = (() => {
    // --- State ---
    const state = {
        active: false,
        routeCoords: [],       // Flattened [lat, lng] array of entire route
        segments: [],          // Original segments from router
        legs: [],              // Per-leg metadata from router
        legBoundaries: [],     // Computed cumulative distances & coord indices per leg
        waypoints: [],         // Canonical { id, lat, lon, name, kind } waypoints for current route
        activeLegIdx: 0,       // Index of current leg (0 .. waypoints.length)
        destinationName: 'Destination',
        maneuvers: [],         // Structured turn instructions
        currentManeuverIdx: 0,
        watchId: null,
        wakeLock: null,
        position: null,        // { lat, lng, accuracy, speed, heading }
        lastPositions: [],     // For smoothing + bearing calc
        heading: 0,            // Degrees from north
        lastCameraBearing: null,
        lastCameraUpdateMs: 0,
        isFollowingCamera: true,
        mapGestureHandlersBound: false,
        muted: false,
        mapInstance: null,
        userMarker: null,
        headingConeMarker: null,
        originalMapState: null, // { center, zoom, bearing, pitch } to restore on exit
        routeId: null,
        lastLoggedPosition: null,
        lastLoggedTime: 0,
        idleAnchorPosition: null,
        destination: null,
        routeRegion: null,
        rerouteWeights: {},
        rerouteOffsets: null,
        onRouteModified: null,
        offRouteCount: 0,
        isRerouting: false,
        stopsDrawerOpen: false,
        isPickingStopOnMap: false,
        navSearchTimer: null,
        navSearchAbort: null,
        manualFallback: false,
        fallbackReason: null,
        manualStepMarker: null,
        gpsFallbackTimer: null,
        gpsAttemptToken: 0
    };

    // --- Constants ---
    const MAX_NAV_WAYPOINTS = 25;
    const NAV_DEFAULT_ZOOM = 16.5;
    const STOP_PASS_RADIUS_METERS = 45;
    const CASUAL_SPEED_MPS = 4.47;  // 10 mph in m/s
    const PRE_ANNOUNCE_DIST = 200;  // meters — "In 600 feet..."
    const CONFIRM_DIST = 30;        // meters — "Turn left now"
    const PASSED_MANEUVER_DIST = 20; // meters beyond a maneuver before advancing
    const GPS_INITIAL_LOCK_FALLBACK_MS = 6000;
    const ANNOUNCED_PRE = new Set();
    const ANNOUNCED_CONFIRM = new Set();
    let navControlsInitialized = false;
    let navFallbackControlsInitialized = false;
    let navCameraControlsInitialized = false;

    function normalizeNavWaypoints(rawWaypoints) {
        if (!Array.isArray(rawWaypoints)) return [];
        return rawWaypoints
            .filter(wp => wp && typeof wp === 'object' && Number.isFinite(Number(wp.lat)) && Number.isFinite(Number(wp.lon)))
            .slice(0, MAX_NAV_WAYPOINTS)
            .map((wp, idx) => ({
                id: wp.id || `nav-wp-${Date.now()}-${idx}`,
                lat: Number(wp.lat),
                lon: Number(wp.lon),
                name: String(wp.name || '').trim().slice(0, 200),
                kind: wp.kind === 'via' ? 'via' : 'stop'
            }));
    }

    function getRemainingWaypoints() {
        return state.waypoints.slice(state.activeLegIdx);
    }

    function toCanonicalApiWaypoints(list) {
        return (list || []).map(wp => ({
            lat: Number(wp.lat),
            lon: Number(wp.lon),
            name: String(wp.name || '').trim(),
            kind: wp.kind === 'via' ? 'via' : 'stop'
        }));
    }

    function computeLegBoundaries(segments, legs) {
        const boundaries = [];
        if (!Array.isArray(segments) || segments.length === 0) return boundaries;

        const legRanges = (Array.isArray(legs) && legs.length > 0)
            ? legs
            : [{ leg_index: 0, segment_start: 0, segment_end: segments.length }];

        let cumDist = 0;
        let coordCursor = 0;
        let lastCoord = null;

        legRanges.forEach((leg, idx) => {
            const segStart = Math.max(0, Number(leg.segment_start) || 0);
            const segEnd = Math.min(segments.length, Number(leg.segment_end) || segments.length);
            const startMeters = cumDist;
            const coordStart = coordCursor;
            for (let s = segStart; s < segEnd; s++) {
                const seg = segments[s];
                cumDist += Number(seg.length) || 0;
                if (Array.isArray(seg.coords)) {
                    for (const c of seg.coords) {
                        if (!lastCoord || lastCoord[0] !== c[0] || lastCoord[1] !== c[1]) {
                            coordCursor++;
                            lastCoord = c;
                        }
                    }
                }
            }
            boundaries.push({
                legIndex: idx,
                segmentStart: segStart,
                segmentEnd: segEnd,
                startMeters,
                endMeters: cumDist,
                distanceMeters: Math.max(0, cumDist - startMeters),
                coordStart: Math.max(0, coordStart - (coordStart > 0 ? 1 : 0)),
                coordEnd: Math.max(0, coordCursor - 1)
            });
        });

        return boundaries;
    }

    // --- Public API ---
    function start(segments, mapInstance, rerouteParams) {
        if (state.active) return;

        state.segments = segments;
        state.legs = Array.isArray(rerouteParams?.legs) ? rerouteParams.legs : [];
        state.waypoints = normalizeNavWaypoints(rerouteParams?.waypoints);
        state.activeLegIdx = 0;
        state.routeCoords = flattenSegments(segments);
        state.legBoundaries = computeLegBoundaries(segments, state.legs);
        state.destinationName = String(rerouteParams?.destinationName || '').trim() || 'Destination';
        state.maneuvers = buildManeuvers(segments, state.legs, state.waypoints, state.destinationName);
        state.currentManeuverIdx = 0;
        state.active = true;
        state.muted = false;
        state.destination = rerouteParams?.destination && Number.isFinite(rerouteParams.destination.lat)
            ? { lat: Number(rerouteParams.destination.lat), lng: Number(rerouteParams.destination.lng) }
            : (state.routeCoords.length > 0
                ? { lat: state.routeCoords[state.routeCoords.length - 1][0], lng: state.routeCoords[state.routeCoords.length - 1][1] }
                : null);
        state.routeRegion = rerouteParams?.region ?? null;
        state.rerouteWeights = rerouteParams?.weights ?? {};
        state.rerouteOffsets = rerouteParams?.offsets ?? null;
        state.onRouteModified = typeof rerouteParams?.onRouteModified === 'function' ? rerouteParams.onRouteModified : null;
        state.offRouteCount = 0;
        state.isRerouting = false;
        state.stopsDrawerOpen = false;
        state.isPickingStopOnMap = false;
        state.manualFallback = false;
        state.fallbackReason = null;
        clearTimeout(state.gpsFallbackTimer);
        state.gpsFallbackTimer = null;
        if (state.manualStepMarker) {
            state.manualStepMarker.remove();
            state.manualStepMarker = null;
        }
        state.sessionToken = (state.sessionToken || 0) + 1;
        const activeSessionToken = state.sessionToken;
        ANNOUNCED_PRE.clear();
        ANNOUNCED_CONFIRM.clear();

        initNavStopsControls();
        initNavFallbackControls();
        initNavCameraControls();
        setStopsDrawerOpen(false);
        setMapPickMode(false);
        renderManualFallbackUI();

        // Save map state for restore
        state.mapInstance = mapInstance;
        state.lastCameraBearing = null;
        state.lastCameraUpdateMs = 0;
        state.isFollowingCamera = true;
        bindMapGestureListeners(mapInstance);
        renderRecenterButton();
        state.originalMapState = {
            center: mapInstance.getCenter(),
            zoom: mapInstance.getZoom(),
            bearing: typeof mapInstance.getBearing === 'function' ? mapInstance.getBearing() : 0,
            pitch: typeof mapInstance.getPitch === 'function' ? mapInstance.getPitch() : 0
        };

        // Show nav overlay
        showOverlay();

        // Immediately display the first turn cue and total trip stats (zero-friction start)
        if (state.maneuvers.length > 0) {
            const firstManeuver = state.maneuvers[0];
            updateManeuverBanner(firstManeuver, firstManeuver.distanceToNext || null);
        }
        renderBottomBarStats(computeRouteTotalMeters());

        // Wire up permissions fix buttons
        const btnFixGps = document.getElementById('btn-fix-gps');
        if (btnFixGps) {
            btnFixGps.onclick = () => {
                retryGpsWatch(activeSessionToken, { explicitRetry: true });
            };
        }

        const btnFixCompass = document.getElementById('btn-fix-compass');
        if (btnFixCompass) {
            btnFixCompass.onclick = () => {
                requestDeviceOrientation();
            };
        }

        const btnFixWakelock = document.getElementById('btn-fix-wakelock');
        if (btnFixWakelock) {
            btnFixWakelock.onclick = () => {
                requestWakeLock();
            };
        }

        // Zoom in cleanly on the route start in flat 2D navigation
        const startCoord = state.routeCoords[0];
        if (startCoord && Number.isFinite(startCoord[0]) && Number.isFinite(startCoord[1])) {
            mapInstance.easeTo(
                { center: [startCoord[1], startCoord[0]], zoom: NAV_DEFAULT_ZOOM, bearing: 0, pitch: 0, duration: 400 },
                { navProgrammatic: true }
            );
        } else {
            mapInstance.easeTo({ zoom: 17, pitch: 0, duration: 400 }, { navProgrammatic: true });
        }

        // Request wake lock (best-effort)
        requestWakeLock();

        // Start GPS with safe fallback to manual turn-by-turn if unavailable.
        // Route telemetry logging starts lazily on the first real GPS fix so
        // manual step-through sessions never create empty 0-GPS ride records.
        startGpsTrackingWithFallback(mapInstance, activeSessionToken);

        // Request device orientation for compass heading (best-effort)
        requestDeviceOrientation();

        renderNavStopsUI();
    }

    function renderRecenterButton() {
        const btn = document.getElementById('btn-nav-recenter');
        const row = document.getElementById('nav-recenter-row') || btn?.parentElement;
        const shouldShow = Boolean(state.active && !state.isFollowingCamera && !state.isPickingStopOnMap);
        if (btn) btn.classList.toggle('hidden', !shouldShow);
        if (row) row.classList.toggle('hidden', !shouldShow);
    }

    function pauseCameraFollow() {
        if (!state.active || !state.isFollowingCamera) return;
        state.isFollowingCamera = false;
        renderRecenterButton();
    }

    function recenterCamera(options = {}) {
        if (!state.active || !state.mapInstance) return false;
        state.isFollowingCamera = true;
        state.lastCameraBearing = null;
        state.lastCameraUpdateMs = 0;
        renderRecenterButton();

        const duration = Number.isFinite(options.duration) ? options.duration : 400;
        if (state.position && Number.isFinite(state.position.lat) && Number.isFinite(state.position.lng)) {
            state.mapInstance.easeTo(
                {
                    center: [state.position.lng, state.position.lat],
                    zoom: NAV_DEFAULT_ZOOM,
                    bearing: state.heading || 0,
                    pitch: 0,
                    duration
                },
                { navProgrammatic: true }
            );
            state.lastCameraBearing = state.heading || 0;
            state.lastCameraUpdateMs = Date.now();
            return true;
        }

        const activeManeuver = state.maneuvers[state.currentManeuverIdx];
        const fallbackCoord = activeManeuver?.triggerCoord || state.routeCoords[0];
        if (fallbackCoord && Number.isFinite(fallbackCoord[0]) && Number.isFinite(fallbackCoord[1])) {
            state.mapInstance.easeTo(
                {
                    center: [fallbackCoord[1], fallbackCoord[0]],
                    zoom: NAV_DEFAULT_ZOOM,
                    bearing: 0,
                    pitch: 0,
                    duration
                },
                { navProgrammatic: true }
            );
            return true;
        }
        return false;
    }

    function onMapUserCameraInteraction(e) {
        if (!state.active) return;
        if (e && e.navProgrammatic) return;
        if (e && !e.originalEvent) return;
        pauseCameraFollow();
    }

    function bindMapGestureListeners(mapInstance) {
        if (!mapInstance || typeof mapInstance.on !== 'function') return;
        if (state.mapGestureHandlersBound) return;
        mapInstance.on('movestart', onMapUserCameraInteraction);
        mapInstance.on('dragstart', onMapUserCameraInteraction);
        mapInstance.on('zoomstart', onMapUserCameraInteraction);
        mapInstance.on('rotatestart', onMapUserCameraInteraction);
        state.mapGestureHandlersBound = true;
    }

    function unbindMapGestureListeners(mapInstance) {
        if (!mapInstance || typeof mapInstance.off !== 'function') return;
        if (!state.mapGestureHandlersBound) return;
        mapInstance.off('movestart', onMapUserCameraInteraction);
        mapInstance.off('dragstart', onMapUserCameraInteraction);
        mapInstance.off('zoomstart', onMapUserCameraInteraction);
        mapInstance.off('rotatestart', onMapUserCameraInteraction);
        state.mapGestureHandlersBound = false;
    }

    function initNavCameraControls() {
        if (navCameraControlsInitialized) return;
        navCameraControlsInitialized = true;
        document.getElementById('btn-nav-recenter')?.addEventListener('click', () => {
            recenterCamera();
        });
    }

    function computeRouteTotalMeters() {
        if (Array.isArray(state.segments) && state.segments.length > 0) {
            const segSum = state.segments.reduce((acc, seg) => acc + (Number(seg?.length) || 0), 0);
            if (segSum > 0) return segSum;
        }
        let total = 0;
        for (let i = 0; i < state.routeCoords.length - 1; i++) {
            total += getDistance(
                state.routeCoords[i][0], state.routeCoords[i][1],
                state.routeCoords[i + 1][0], state.routeCoords[i + 1][1]
            );
        }
        return total;
    }

    function renderBottomBarStats(remainingMeters) {
        const distEl = document.getElementById('nav-remaining-dist');
        const etaEl = document.getElementById('nav-eta');
        if (!Number.isFinite(remainingMeters) || remainingMeters < 0) return;

        const remainingMiles = (remainingMeters / 1609.34).toFixed(1);
        const etaMinutes = Math.max(0, Math.ceil(remainingMeters / CASUAL_SPEED_MPS / 60));

        if (distEl) distEl.textContent = `${remainingMiles} mi`;
        if (etaEl) etaEl.textContent = `${etaMinutes} min`;
    }

    function updateManualStepMarker(coord) {
        if (!state.mapInstance || !coord || !Number.isFinite(coord[0]) || !Number.isFinite(coord[1])) {
            if (state.manualStepMarker) {
                state.manualStepMarker.remove();
                state.manualStepMarker = null;
            }
            return;
        }
        if (typeof maplibregl === 'undefined' || !maplibregl.Marker) return;
        if (!state.manualStepMarker) {
            const el = document.createElement('div');
            el.className = 'nav-manual-step-marker';
            state.manualStepMarker = new maplibregl.Marker({ element: el, anchor: 'center' })
                .setLngLat([coord[1], coord[0]])
                .addTo(state.mapInstance);
        } else {
            state.manualStepMarker.setLngLat([coord[1], coord[0]]);
        }
    }

    function getFallbackReasonLabel(reason) {
        switch (reason) {
            case 'denied':
                return 'Location blocked \u2014 step through turns manually';
            case 'unsupported':
                return 'Location unsupported \u2014 step through turns manually';
            case 'insecure':
                return 'Location requires HTTPS \u2014 step through turns manually';
            case 'timeout':
                return 'Still locating GPS \u2014 step through turns meanwhile';
            case 'unavailable':
            default:
                return 'Location unavailable \u2014 step through turns manually';
        }
    }

    function renderManualFallbackUI() {
        const bar = document.getElementById('nav-fallback-bar');
        if (!bar) return;

        if (!state.active || !state.manualFallback) {
            bar.classList.add('hidden');
            return;
        }

        bar.classList.remove('hidden');
        const reasonEl = document.getElementById('nav-fallback-reason');
        const retryBtn = document.getElementById('btn-nav-retry-gps');
        const helpBtn = document.getElementById('btn-nav-gps-help');
        const prevBtn = document.getElementById('btn-nav-prev-step');
        const nextBtn = document.getElementById('btn-nav-next-step');
        const counterEl = document.getElementById('nav-fallback-step-counter');

        if (reasonEl) {
            reasonEl.textContent = getFallbackReasonLabel(state.fallbackReason);
        }
        const canRetry = Boolean(
            typeof navigator !== 'undefined' &&
            'geolocation' in navigator &&
            state.fallbackReason !== 'unsupported' &&
            state.fallbackReason !== 'insecure'
        );
        if (retryBtn) retryBtn.classList.toggle('hidden', !canRetry);
        if (helpBtn) helpBtn.classList.toggle('hidden', state.fallbackReason !== 'denied');

        const total = state.maneuvers.length;
        const idx = Math.max(0, Math.min(total - 1, state.currentManeuverIdx));
        if (counterEl) {
            counterEl.textContent = total > 0 ? `${idx + 1} / ${total}` : '0 / 0';
        }
        if (prevBtn) prevBtn.disabled = total <= 1 || idx <= 0;
        if (nextBtn) nextBtn.disabled = total <= 1 || idx >= total - 1;
    }

    function focusManualStep(targetIdx, options = {}) {
        if (!state.active || state.maneuvers.length === 0) {
            renderManualFallbackUI();
            return;
        }
        const clamped = Math.max(0, Math.min(state.maneuvers.length - 1, targetIdx));
        state.currentManeuverIdx = clamped;
        const maneuver = state.maneuvers[clamped];

        updateManeuverBanner(maneuver, maneuver.distanceToNext > 0 ? maneuver.distanceToNext : null);

        const totalMeters = computeRouteTotalMeters();
        const remaining = Math.max(0, totalMeters - (Number(maneuver.distanceFromStart) || 0));
        renderBottomBarStats(remaining);

        if (options.userStep && !state.isFollowingCamera) {
            state.isFollowingCamera = true;
            renderRecenterButton();
        }

        if (maneuver.triggerCoord && state.mapInstance && !state.isPickingStopOnMap) {
            if (options.userStep || state.isFollowingCamera) {
                const [lat, lng] = maneuver.triggerCoord;
                state.mapInstance.easeTo(
                    {
                        center: [lng, lat],
                        zoom: NAV_DEFAULT_ZOOM,
                        bearing: 0,
                        pitch: 0,
                        duration: 380
                    },
                    { navProgrammatic: true }
                );
            }
            updateManualStepMarker(maneuver.triggerCoord);
        }

        if (options.announce) {
            speak(maneuver.instruction);
        }
        renderManualFallbackUI();
    }

    function enterManualFallbackMode(reason, options = {}) {
        if (!state.active) return;
        clearTimeout(state.gpsFallbackTimer);
        state.gpsFallbackTimer = null;
        state.manualFallback = true;
        state.fallbackReason = reason || 'unavailable';

        updateNavPermissionsPanel();
        focusManualStep(state.currentManeuverIdx || 0, { announce: false });

        if (options.toastMessage) {
            showToast(options.toastMessage);
        }
    }

    function exitManualFallbackMode() {
        const wasManualFallback = state.manualFallback;
        clearTimeout(state.gpsFallbackTimer);
        state.gpsFallbackTimer = null;
        state.manualFallback = false;
        state.fallbackReason = null;
        if (state.manualStepMarker) {
            state.manualStepMarker.remove();
            state.manualStepMarker = null;
        }
        if (wasManualFallback) {
            // Reset maneuver cursor so live GPS doesn't skip earlier turns after manual preview stepping
            state.currentManeuverIdx = 0;
            ANNOUNCED_PRE.clear();
            ANNOUNCED_CONFIRM.clear();
        }
        renderManualFallbackUI();
    }

    function startGpsTrackingWithFallback(mapInstance, activeSessionToken, options = {}) {
        const attemptToken = (state.gpsAttemptToken || 0) + 1;
        state.gpsAttemptToken = attemptToken;

        if (state.watchId !== null && typeof navigator !== 'undefined' && navigator.geolocation) {
            navigator.geolocation.clearWatch(state.watchId);
            state.watchId = null;
        }
        clearTimeout(state.gpsFallbackTimer);
        state.gpsFallbackTimer = null;

        if (typeof navigator === 'undefined' || !('geolocation' in navigator) || !navigator.geolocation) {
            enterManualFallbackMode('unsupported', {
                toastMessage: 'Location not supported here \u2014 use Next/Prev to follow turns.'
            });
            return;
        }

        const urlParams = new URLSearchParams(window.location?.search || '');
        const isDebugOrSim = urlParams.has('debug') || urlParams.has('sim');
        const mockState = isDebugOrSim ? (localStorage.getItem("mock_geolocation_state") || "default") : "default";
        if (mockState === "default" && window.isSecureContext === false) {
            enterManualFallbackMode('insecure', {
                toastMessage: 'Location requires HTTPS \u2014 step through turns manually.'
            });
            return;
        }

        state.usedLowAccuracyWatchFallback = false;
        state.lastAcceptedPositionTs = 0;

        // If GPS takes too long for initial lock, seamlessly offer manual stepping while watch stays live
        state.gpsFallbackTimer = setTimeout(() => {
            if (
                state.active &&
                state.sessionToken === activeSessionToken &&
                state.gpsAttemptToken === attemptToken &&
                !state.position &&
                !state.manualFallback
            ) {
                enterManualFallbackMode('timeout');
            }
        }, GPS_INITIAL_LOCK_FALLBACK_MS);

        if (options.explicitRetry) {
            const requestFn = typeof window.requestBrowserPosition === 'function'
                ? window.requestBrowserPosition
                : (ok, err, opts) => navigator.geolocation.getCurrentPosition(ok, err, opts);
            requestFn(
                (pos) => {
                    if (!state.active || state.sessionToken !== activeSessionToken || state.gpsAttemptToken !== attemptToken) return;
                    showToast("GPS location acquired!");
                    onPositionUpdate(pos, mapInstance);
                },
                (err) => {
                    if (!state.active || state.sessionToken !== activeSessionToken || state.gpsAttemptToken !== attemptToken) return;
                    onPositionError(err, mapInstance, activeSessionToken, attemptToken);
                },
                { enableHighAccuracy: true, maximumAge: 10000, timeout: 8000, fallbackMaximumAge: 15000 }
            );
        }

        state.watchId = navigator.geolocation.watchPosition(
            (pos) => {
                if (!state.active || state.sessionToken !== activeSessionToken || state.gpsAttemptToken !== attemptToken) return;
                onPositionUpdate(pos, mapInstance);
            },
            (err) => {
                if (!state.active || state.sessionToken !== activeSessionToken || state.gpsAttemptToken !== attemptToken) return;
                onPositionError(err, mapInstance, activeSessionToken, attemptToken);
            },
            {
                enableHighAccuracy: true,
                maximumAge: 3000,
                timeout: 10000
            }
        );
    }

    function retryGpsWatch(activeSessionToken = state.sessionToken, options = {}) {
        if (!state.active || !state.mapInstance) return;
        startGpsTrackingWithFallback(state.mapInstance, activeSessionToken, { explicitRetry: Boolean(options.explicitRetry) });
    }

    function initNavFallbackControls() {
        if (navFallbackControlsInitialized) return;
        navFallbackControlsInitialized = true;

        const prevBtn = document.getElementById('btn-nav-prev-step');
        const nextBtn = document.getElementById('btn-nav-next-step');
        const retryBtn = document.getElementById('btn-nav-retry-gps');
        const helpBtn = document.getElementById('btn-nav-gps-help');

        if (prevBtn) {
            prevBtn.addEventListener('click', () => {
                if (!state.active) return;
                focusManualStep(state.currentManeuverIdx - 1, { announce: true, userStep: true });
            });
        }
        if (nextBtn) {
            nextBtn.addEventListener('click', () => {
                if (!state.active) return;
                focusManualStep(state.currentManeuverIdx + 1, { announce: true, userStep: true });
            });
        }
        if (retryBtn) {
            retryBtn.addEventListener('click', () => {
                if (!state.active) return;
                showToast('Retrying GPS location...');
                retryGpsWatch(state.sessionToken, { explicitRetry: true });
            });
        }
        if (helpBtn) {
            helpBtn.addEventListener('click', () => {
                if (typeof window.showLocationSettingsModal === 'function') {
                    window.showLocationSettingsModal();
                }
            });
        }
    }

    function stop(mapInstance) {
        if (!state.active) return;
        state.active = false;

        // Stop GPS
        state.gpsAttemptToken = (state.gpsAttemptToken || 0) + 1;
        clearTimeout(state.gpsFallbackTimer);
        state.gpsFallbackTimer = null;
        if (state.watchId !== null) {
            navigator.geolocation.clearWatch(state.watchId);
            state.watchId = null;
        }

        // Release wake lock
        releaseWakeLock();
        
        // End route logging
        endRouteLogging();

        // Stop compass listener
        window.removeEventListener('deviceorientation', onDeviceOrientation);

        // Remove user & manual step markers
        if (state.userMarker) {
            state.userMarker.remove();
            state.userMarker = null;
        }
        if (state.headingConeMarker) {
            state.headingConeMarker.remove();
            state.headingConeMarker = null;
        }
        if (state.manualStepMarker) {
            state.manualStepMarker.remove();
            state.manualStepMarker = null;
        }
        state.manualFallback = false;
        state.fallbackReason = null;
        renderManualFallbackUI();

        // Restore map view (including bearing & pitch)
        const targetMap = mapInstance || state.mapInstance;
        unbindMapGestureListeners(targetMap);
        state.isFollowingCamera = true;
        renderRecenterButton();
        if (state.originalMapState && targetMap) {
            targetMap.easeTo(
                {
                    center: state.originalMapState.center,
                    zoom: state.originalMapState.zoom,
                    bearing: state.originalMapState.bearing || 0,
                    pitch: state.originalMapState.pitch || 0,
                    duration: 500
                },
                { navProgrammatic: true }
            );
        }
        state.mapInstance = null;
        state.lastCameraBearing = null;
        state.lastCameraUpdateMs = 0;

        // Hide overlay
        hideOverlay();

        // Reset state
        setStopsDrawerOpen(false);
        setMapPickMode(false);
        clearTimeout(state.navSearchTimer);
        if (state.navSearchAbort) {
            state.navSearchAbort.abort();
            state.navSearchAbort = null;
        }
        state.lastPositions = [];
        state.position = null;
        state.heading = 0;
        state.maneuvers = [];
        state.routeCoords = [];
        state.segments = [];
        state.legs = [];
        state.legBoundaries = [];
        state.waypoints = [];
        state.activeLegIdx = 0;
        state.destination = null;
        state.destinationName = 'Destination';
        state.routeRegion = null;
        state.onRouteModified = null;
        state.offRouteCount = 0;
        state.isRerouting = false;
        state.sessionToken = (state.sessionToken || 0) + 1;
        const activeSessionToken = state.sessionToken;
        ANNOUNCED_PRE.clear();
        ANNOUNCED_CONFIRM.clear();
        renderNavStopsUI();
    }

    function toggleMute() {
        state.muted = !state.muted;
        const btn = document.getElementById('nav-mute-btn');
        if (btn) {
            btn.innerHTML = state.muted
                ? '<i class="fa-solid fa-volume-xmark"></i>'
                : '<i class="fa-solid fa-volume-high"></i>';
        }
        if (state.muted) {
            window.speechSynthesis.cancel();
        }
    }

    // --- GPS Handling ---
    function onPositionUpdate(pos, mapInstance) {
        if (!state.active) return;

        const posTs = Number(pos?.timestamp);
        if (Number.isFinite(posTs) && state.lastAcceptedPositionTs && posTs < state.lastAcceptedPositionTs) {
            return;
        }
        if (Number.isFinite(posTs) && posTs > 0) {
            state.lastAcceptedPositionTs = posTs;
        }

        try {
            localStorage.setItem("geolocation_granted", "true");
            localStorage.removeItem("geolocation_denied");
        } catch (storageErr) {
            console.warn('Geolocation state not persisted:', storageErr);
        }
        if (typeof window.updateLocateButtonVisuals === 'function') {
            window.updateLocateButtonVisuals();
        }

        const lat = pos.coords.latitude;
        const lng = pos.coords.longitude;
        const accuracy = pos.coords.accuracy;
        const speed = pos.coords.speed; // may be null

        // Smoothing: keep last 2 positions for bearing calc
        state.lastPositions.push({ lat, lng, ts: pos.timestamp });
        if (state.lastPositions.length > 3) {
            state.lastPositions.shift();
        }

        // Smooth position (average of last 2)
        let smoothLat = lat, smoothLng = lng;
        if (state.lastPositions.length >= 2) {
            const recent = state.lastPositions.slice(-2);
            smoothLat = (recent[0].lat + recent[1].lat) / 2;
            smoothLng = (recent[0].lng + recent[1].lng) / 2;
        }

        state.position = { lat: smoothLat, lng: smoothLng, accuracy, speed };
        if (typeof window.onNavigationLocationUpdate === 'function') {
            window.onNavigationLocationUpdate(smoothLat, smoothLng);
            const updatedRegion = typeof window.getNavigationHelperContext === 'function'
                ? window.getNavigationHelperContext()?.region
                : null;
            if (updatedRegion) {
                state.routeRegion = updatedRegion;
            }
        }

        // Seamlessly exit manual fallback once a live GPS lock is acquired
        if (state.manualFallback || state.gpsFallbackTimer) {
            exitManualFallbackMode();
        }
        if (!state.routeId && state.segments.length > 0) {
            startRouteLogging(state.segments);
        }

        // Hide permissions checklist on first position lock
        updateNavPermissionsPanel();

        // Calculate GPS-derived bearing if no compass
        if (state.lastPositions.length >= 2) {
            const prev = state.lastPositions[state.lastPositions.length - 2];
            const curr = state.lastPositions[state.lastPositions.length - 1];
            const dist = getDistance(prev.lat, prev.lng, curr.lat, curr.lng);
            if (dist > 3) { // Only update bearing if moved > 3m (avoid jitter)
                const gpsBearing = getBearing([prev.lat, prev.lng], [curr.lat, curr.lng]);
                // Only use GPS bearing if we don't have device compass
                if (!state._hasDeviceHeading) {
                    state.heading = gpsBearing;
                }
            }
        }

        // Update blue dot & heading cone
        updateUserMarker(mapInstance, smoothLat, smoothLng);

        // Smoothly re-center and rotate map natively with MapLibre GL JS (paused while user explores or picks a stop)
        if (!state.isPickingStopOnMap && state.isFollowingCamera) {
            mapInstance.easeTo(
                {
                    center: [smoothLng, smoothLat],
                    bearing: state.heading,
                    pitch: 0,
                    duration: 450
                },
                { navProgrammatic: true }
            );
            state.lastCameraBearing = state.heading;
            state.lastCameraUpdateMs = Date.now();
        }

        // Check maneuver proximity
        checkManeuvers();

        // Off-route detection with debounce
        const routeProgress = getRouteProgressMeters();
        if (routeProgress && routeProgress.distanceFromRoute > 50) {
            state.offRouteCount++;
            if (state.offRouteCount >= 4 && !state.isRerouting && state.destination) {
                triggerReroute(mapInstance);
            }
        } else {
            state.offRouteCount = 0;
        }

        // Update bottom bar
        updateBottomBar();

        if (updateIdleAnchor(smoothLat, smoothLng, accuracy)) {
            showToast("Navigation ended after a long idle stop.");
            stop(mapInstance);
            return;
        }
        
        // Telemetry logging to backend
        logTick(smoothLat, smoothLng, accuracy, speed);
    }

    function onPositionError(err, mapInstance, sessionToken = state.sessionToken, attemptToken = state.gpsAttemptToken) {
        if (!state.active || sessionToken !== state.sessionToken || attemptToken !== state.gpsAttemptToken) return;
        console.warn('GPS error:', err?.code, err?.message);
        if (err && err.code === 1) { // PERMISSION_DENIED
            try {
                localStorage.setItem("geolocation_denied", "true");
                localStorage.removeItem("geolocation_granted");
            } catch (storageErr) {
                console.warn('Geolocation state not persisted:', storageErr);
            }
            if (typeof window.updateLocateButtonVisuals === 'function') {
                window.updateLocateButtonVisuals();
            }
            if (state.watchId !== null && typeof navigator !== 'undefined' && navigator.geolocation) {
                navigator.geolocation.clearWatch(state.watchId);
                state.watchId = null;
            }
            enterManualFallbackMode('denied', {
                toastMessage: 'Location blocked \u2014 follow turns manually or tap Help.'
            });
        } else {
            // If high-accuracy watchPosition times out or is unavailable before first lock,
            // issue a one-shot low-accuracy lookup for a quick initial lock while keeping
            // the high-accuracy watch running for turn-by-turn precision once GPS acquires.
            if (
                state.active &&
                state.sessionToken === sessionToken &&
                state.gpsAttemptToken === attemptToken &&
                !state.position &&
                !state.usedLowAccuracyWatchFallback &&
                err &&
                (err.code === 2 || err.code === 3) &&
                'geolocation' in navigator
            ) {
                state.usedLowAccuracyWatchFallback = true;
                navigator.geolocation.getCurrentPosition(
                    (pos) => {
                        if (
                            state.active &&
                            state.sessionToken === sessionToken &&
                            state.gpsAttemptToken === attemptToken &&
                            !state.position
                        ) {
                            onPositionUpdate(pos, mapInstance);
                        }
                    },
                    () => {
                        if (
                            state.active &&
                            state.sessionToken === sessionToken &&
                            state.gpsAttemptToken === attemptToken &&
                            !state.position
                        ) {
                            enterManualFallbackMode(err.code === 3 ? 'timeout' : 'unavailable');
                        }
                    },
                    {
                        enableHighAccuracy: false,
                        maximumAge: 15000,
                        timeout: 12000
                    }
                );
                return;
            }
            if (!state.position) {
                enterManualFallbackMode(err?.code === 3 ? 'timeout' : 'unavailable');
            }
        }
    }

    // --- User Marker ---
    function updateUserMarker(mapInstance, lat, lng) {
        if (!state.headingConeMarker) {
            const coneWrap = document.createElement('div');
            coneWrap.className = 'nav-cone-marker';
            coneWrap.style.pointerEvents = 'none';
            coneWrap.style.zIndex = '9998';
            coneWrap.innerHTML = `<div class="nav-heading-cone" id="nav-heading-cone"></div>`;
            state.headingConeMarker = new maplibregl.Marker({
                element: coneWrap,
                anchor: 'center',
                rotationAlignment: 'map',
                pitchAlignment: 'map'
            })
                .setLngLat([lng, lat])
                .setRotation(state.heading)
                .addTo(mapInstance);
        } else {
            state.headingConeMarker.setLngLat([lng, lat]);
            state.headingConeMarker.setRotation(state.heading);
        }

        if (!state.userMarker) {
            const dotWrap = document.createElement('div');
            dotWrap.className = 'nav-user-marker';
            dotWrap.style.pointerEvents = 'none';
            dotWrap.style.zIndex = '9999';
            dotWrap.innerHTML = `
                <div class="nav-user-dot-outer">
                    <div class="nav-user-dot-inner"></div>
                </div>
            `;
            state.userMarker = new maplibregl.Marker({
                element: dotWrap,
                anchor: 'center'
            })
                .setLngLat([lng, lat])
                .addTo(mapInstance);
        } else {
            state.userMarker.setLngLat([lng, lat]);
        }
    }

    // --- Map Rotation ---
    function rotateMap() {
        if (!state.mapInstance) return;
        const now = Date.now();
        const prev = state.lastCameraBearing;
        let delta = prev === null ? 360 : Math.abs(((state.heading - prev + 540) % 360) - 180);

        if (state.headingConeMarker) {
            state.headingConeMarker.setRotation(state.heading);
        }
        if (!state.isFollowingCamera || state.isPickingStopOnMap) return;
        if (delta < 3 && (now - state.lastCameraUpdateMs) < 1000) return;

        state.mapInstance.easeTo(
            {
                bearing: state.heading,
                pitch: 0,
                duration: 250
            },
            { navProgrammatic: true }
        );
        state.lastCameraBearing = state.heading;
        state.lastCameraUpdateMs = now;
    }

    // --- Device Orientation (compass) ---
    function requestDeviceOrientation() {
        state._hasDeviceHeading = false;

        // iOS 13+ requires permission
        if (typeof DeviceOrientationEvent !== 'undefined' &&
            typeof DeviceOrientationEvent.requestPermission === 'function') {
            DeviceOrientationEvent.requestPermission()
                .then(response => {
                    if (response === 'granted') {
                        window.addEventListener('deviceorientation', onDeviceOrientation);
                        state._hasDeviceHeading = true;
                    } else {
                        state._hasDeviceHeading = false;
                    }
                    updateNavPermissionsPanel();
                })
                .catch(err => {
                    console.warn('DeviceOrientation permission error:', err);
                    updateNavPermissionsPanel();
                });
        } else if ('DeviceOrientationEvent' in window) {
            window.addEventListener('deviceorientation', onDeviceOrientation);
            state._hasDeviceHeading = true;
            updateNavPermissionsPanel();
        }
    }

    function onDeviceOrientation(event) {
        if (!state.active) return;
        // webkitCompassHeading for iOS, alpha for Android (inverted)
        let heading = event.webkitCompassHeading;
        if (heading === undefined || heading === null) {
            if (event.alpha !== null) {
                heading = (360 - event.alpha) % 360;
            }
        }
        if (heading !== undefined && heading !== null && !isNaN(heading)) {
            state.heading = heading;
            if (!state._hasDeviceHeading) {
                state._hasDeviceHeading = true;
                updateNavPermissionsPanel();
            }
            rotateMap();
        }
    }

    // --- Maneuver System (Multi-Leg & Stop-Aware) ---
    function buildManeuvers(segments, legs = [], waypoints = [], destinationName = 'Destination') {
        if (!segments || segments.length === 0) return [];

        const buildSliceManeuvers = (slice, baseDist, isFirstLeg) => {
            if (!slice || slice.length === 0) return { maneuvers: [], length: 0 };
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
                        name: seg.name || 'Unnamed Path',
                        length: seg.length,
                        type: seg.type,
                        coords: seg.coords ? [...seg.coords] : []
                    });
                }
            });

            const out = [];
            let dist = baseDist;
            if (isFirstLeg) {
                out.push({
                    instruction: `Head onto ${grouped[0].name}`,
                    shortInstruction: grouped[0].name,
                    distanceFromStart: 0,
                    triggerCoord: grouped[0].coords[0] || null,
                    icon: 'fa-location-arrow',
                    distanceToNext: grouped[0].length
                });
            }

            for (let i = 0; i < grouped.length - 1; i++) {
                dist += grouped[i].length;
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

                let action, icon;
                if (diff > 135) { action = 'Sharp right onto'; icon = 'fa-arrow-right'; }
                else if (diff > 45) { action = 'Turn right onto'; icon = 'fa-arrow-right'; }
                else if (diff > 15) { action = 'Slight right onto'; icon = 'fa-arrow-right'; }
                else if (diff < -135) { action = 'Sharp left onto'; icon = 'fa-arrow-left'; }
                else if (diff < -45) { action = 'Turn left onto'; icon = 'fa-arrow-left'; }
                else if (diff < -15) { action = 'Slight left onto'; icon = 'fa-arrow-left'; }
                else { action = 'Continue onto'; icon = 'fa-arrow-up'; }

                out.push({
                    instruction: `${action} ${legB.name}`,
                    shortInstruction: legB.name,
                    distanceFromStart: dist,
                    triggerCoord: ptA2,
                    icon: icon,
                    distanceToNext: legB.length
                });
            }

            const sliceLength = grouped.reduce((acc, g) => acc + g.length, 0);
            return { maneuvers: out, length: sliceLength, lastCoord: grouped[grouped.length - 1].coords.slice(-1)[0] || null };
        };

        const hasMultipleLegs = Array.isArray(legs) && legs.length > 1 && Array.isArray(waypoints) && waypoints.length > 0;
        if (!hasMultipleLegs) {
            const built = buildSliceManeuvers(segments, 0, true);
            const destLabel = destinationName && destinationName !== 'Destination' ? destinationName : 'your destination';
            built.maneuvers.push({
                instruction: `Arrive at ${destLabel}`,
                shortInstruction: destinationName || 'Destination',
                distanceFromStart: built.length,
                triggerCoord: built.lastCoord,
                icon: 'fa-flag-checkered',
                distanceToNext: 0
            });
            return built.maneuvers;
        }

        const maneuvers = [];
        let baseDist = 0;
        let sliceStart = 0;
        let stopNum = 0;
        let isFirst = true;

        legs.forEach((leg, i) => {
            const targetWp = waypoints[i];
            const isLastLeg = i === legs.length - 1;
            // Via points pass through silently: merge their segments into the next named stop or final destination
            if (isLastLeg || !targetWp || targetWp.kind !== 'via') {
                const sliceEnd = Math.min(segments.length, Number(leg.segment_end) || segments.length);
                const legSlice = segments.slice(sliceStart, sliceEnd);
                const built = buildSliceManeuvers(legSlice, baseDist, isFirst);
                maneuvers.push(...built.maneuvers);
                baseDist += built.length;
                sliceStart = sliceEnd;
                isFirst = false;

                if (!isLastLeg && targetWp) {
                    stopNum += 1;
                    const stopLabel = targetWp.name ? `Stop ${stopNum}: ${targetWp.name}` : `Stop ${stopNum}`;
                    maneuvers.push({
                        instruction: `Arrive at ${stopLabel}`,
                        shortInstruction: stopLabel,
                        distanceFromStart: baseDist,
                        triggerCoord: [targetWp.lat, targetWp.lon],
                        icon: 'fa-location-dot',
                        distanceToNext: 0,
                        isStopArrival: true,
                        waypointId: targetWp.id
                    });
                } else {
                    const destLabel = destinationName && destinationName !== 'Destination' ? destinationName : 'your destination';
                    maneuvers.push({
                        instruction: `Arrive at ${destLabel}`,
                        shortInstruction: destinationName || 'Destination',
                        distanceFromStart: baseDist,
                        triggerCoord: built.lastCoord,
                        icon: 'fa-flag-checkered',
                        distanceToNext: 0
                    });
                }
            }
        });

        return maneuvers;
    }

    function checkStopProgression(progress) {
        if (!state.position || state.waypoints.length === 0) return;
        let advanced = false;

        while (state.activeLegIdx < state.waypoints.length) {
            const targetWp = state.waypoints[state.activeLegIdx];
            const boundary = state.legBoundaries[state.activeLegIdx];
            const distToWp = getDistance(state.position.lat, state.position.lng, targetWp.lat, targetWp.lon);
            const passedLegBoundary = boundary && progress.traversed >= Math.max(0, boundary.endMeters - 20);

            if (distToWp <= STOP_PASS_RADIUS_METERS || passedLegBoundary) {
                state.activeLegIdx += 1;
                advanced = true;
                if (targetWp.kind !== 'via') {
                    const nextNamed = state.waypoints.slice(state.activeLegIdx).find(w => w.kind !== 'via');
                    const nextLabel = nextNamed ? (nextNamed.name || 'Next Stop') : (state.destinationName || 'Destination');
                    showToast(`Reached ${targetWp.name || 'stop'} · Next: ${nextLabel}`);
                }
            } else {
                break;
            }
        }

        if (advanced) {
            renderNavStopsUI();
        }
    }

    function checkManeuvers() {
        if (!state.position || state.maneuvers.length === 0) return;

        const progress = getRouteProgressMeters();
        if (!progress) return;

        checkStopProgression(progress);

        const lastIdx = state.maneuvers.length - 1;
        let activeIdx = state.currentManeuverIdx;
        while (
            activeIdx < lastIdx &&
            progress.traversed >= state.maneuvers[activeIdx].distanceFromStart + PASSED_MANEUVER_DIST
        ) {
            activeIdx++;
        }
        state.currentManeuverIdx = activeIdx;

        const maneuver = state.maneuvers[activeIdx];
        const distanceAlongRoute = Math.max(0, maneuver.distanceFromStart - progress.traversed);
        updateManeuverBanner(maneuver, activeIdx === 0 ? null : distanceAlongRoute);

        if (activeIdx === 0) return;

        if (distanceAlongRoute <= PRE_ANNOUNCE_DIST && distanceAlongRoute > CONFIRM_DIST && !ANNOUNCED_PRE.has(activeIdx)) {
            ANNOUNCED_PRE.add(activeIdx);
            const distStr = formatDistanceVoice(distanceAlongRoute);
            speak(`In ${distStr}, ${maneuver.instruction}`);
        }

        if (distanceAlongRoute <= CONFIRM_DIST && !ANNOUNCED_CONFIRM.has(activeIdx)) {
            ANNOUNCED_CONFIRM.add(activeIdx);
            if (maneuver.icon === 'fa-flag-checkered') {
                speak(`You have arrived at ${state.destinationName || 'your destination'}.`);
            } else if (maneuver.isStopArrival) {
                speak(`You have arrived at ${maneuver.shortInstruction}.`);
            } else {
                speak(`${maneuver.instruction}`);
            }
        }
    }

    // --- Rerouting & Active Mid-Ride Stop Mutations ---
    async function triggerReroute(mapInstance, options = {}) {
        if ((state.isRerouting && !options.force) || !state.destination) return;
        const originPos = state.position || (state.routeCoords.length > 0
            ? { lat: state.routeCoords[0][0], lng: state.routeCoords[0][1] }
            : null);
        if (!originPos) return;

        state.isRerouting = true;
        state.offRouteCount = 0;
        if (!options.silentStart) {
            speak('Rerouting.');
        }

        const apiBase = (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1')
            ? 'http://localhost:3001'
            : '';

        const remainingWaypoints = options.overrideWaypoints !== undefined
            ? normalizeNavWaypoints(options.overrideWaypoints)
            : getRemainingWaypoints();
        const dest = options.overrideDestination || state.destination;
        const destName = options.overrideDestinationName || state.destinationName;

        try {
            const response = await fetch(`${apiBase}/api/route`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    start_lat: originPos.lat,
                    start_lon: originPos.lng,
                    end_lat: dest.lat,
                    end_lon: dest.lng,
                    waypoints: toCanonicalApiWaypoints(remainingWaypoints),
                    weights: state.rerouteWeights,
                    offsets: state.rerouteOffsets,
                    region: state.routeRegion || undefined
                })
            });
            const data = await response.json();
            if (data.error || !data.segments || data.segments.length === 0) {
                const msg = typeof data.error === 'string' ? data.error : data.error?.message;
                throw new Error(msg || 'Empty route response');
            }
            applyReroute(data, mapInstance || state.mapInstance, {
                waypoints: remainingWaypoints,
                destination: dest,
                destinationName: destName,
                announcement: options.announcement || 'Route updated.'
            });
            return true;
        } catch (err) {
            console.error('[Navigation] Reroute failed:', err);
            showToast(err.message || 'Unable to update route.');
            state.isRerouting = false;
            return false;
        }
    }

    function applyReroute(routeData, mapInstance, meta = {}) {
        const newSegments = Array.isArray(routeData) ? routeData : (routeData?.segments || []);
        const newLegs = Array.isArray(routeData?.legs) ? routeData.legs : [];
        if (meta.waypoints !== undefined) {
            state.waypoints = normalizeNavWaypoints(meta.waypoints);
            state.activeLegIdx = 0;
        }
        if (meta.destination) {
            state.destination = { lat: Number(meta.destination.lat), lng: Number(meta.destination.lng) };
        }
        if (meta.destinationName) {
            state.destinationName = meta.destinationName;
        }
        state.segments = newSegments;
        state.legs = newLegs;
        state.routeCoords = flattenSegments(newSegments);
        state.legBoundaries = computeLegBoundaries(newSegments, newLegs);
        state.maneuvers = buildManeuvers(newSegments, newLegs, state.waypoints, state.destinationName);
        state.currentManeuverIdx = 0;
        state.offRouteCount = 0;
        state.isRerouting = false;
        ANNOUNCED_PRE.clear();
        ANNOUNCED_CONFIRM.clear();

        if (state.onRouteModified) {
            state.onRouteModified({
                segments: newSegments,
                legs: newLegs,
                waypoints: toCanonicalApiWaypoints(state.waypoints),
                destination: state.destination ? { ...state.destination, name: state.destinationName } : null
            });
        } else if (window.drawRoute) {
            window.drawRoute(newSegments, { skipFitBounds: true });
        }

        if (state.maneuvers.length > 0) {
            updateManeuverBanner(state.maneuvers[0], null);
        }
        updateBottomBar();
        renderNavStopsUI();
        speak(meta.announcement || 'Route updated.');
    }

    // --- Active Navigation Stop Management (Google Maps Style) ---

    async function addNextStopDuringNavigation(stop) {
        if (!state.active || !stop || !Number.isFinite(Number(stop.lat)) || !Number.isFinite(Number(stop.lon))) return false;
        const remaining = getRemainingWaypoints();
        if (remaining.length >= MAX_NAV_WAYPOINTS) {
            showToast(`Maximum of ${MAX_NAV_WAYPOINTS} waypoints reached.`);
            return false;
        }
        // Per Google Maps: adding a stop during active navigation inserts it as the NEXT immediate stop
        const newStop = {
            id: `nav-wp-${Date.now()}-${Math.random().toString(16).slice(2)}`,
            lat: Number(stop.lat),
            lon: Number(stop.lon),
            name: String(stop.name || '').trim().slice(0, 200) || `${Number(stop.lat).toFixed(4)}, ${Number(stop.lon).toFixed(4)}`,
            kind: 'stop'
        };
        const updatedWaypoints = [newStop, ...remaining];
        setMapPickMode(false);
        const ok = await triggerReroute(state.mapInstance, {
            force: true,
            silentStart: true,
            overrideWaypoints: updatedWaypoints,
            announcement: `Added ${newStop.name} as your next stop. Route updated.`
        });
        if (ok) {
            showToast(`Next stop added: ${newStop.name}`);
            setStopsDrawerOpen(false);
        }
        return ok;
    }

    async function removeRemainingStopDuringNavigation(waypointId) {
        if (!state.active) return false;
        const remaining = getRemainingWaypoints();
        const removed = remaining.find(w => w.id === waypointId);
        if (!removed) return false;
        const updatedWaypoints = remaining.filter(w => w.id !== waypointId);
        const ok = await triggerReroute(state.mapInstance, {
            force: true,
            silentStart: true,
            overrideWaypoints: updatedWaypoints,
            announcement: 'Stop skipped. Route updated.'
        });
        if (ok) {
            showToast(`Removed stop: ${removed.name || 'Stop'}`);
        }
        return ok;
    }

    async function reorderRemainingTripSlots(fromIdx, toIdx) {
        if (!state.active || !state.destination) return false;
        // Build slots of visible upcoming named stops + Final Destination.
        // Clearing via shaping points on reorder matches Google Maps behavior.
        const remainingNamed = getRemainingWaypoints().filter(w => w.kind !== 'via');
        const slots = [
            ...remainingNamed.map(w => ({ id: w.id, lat: w.lat, lon: w.lon, name: w.name })),
            { id: '__dest__', lat: state.destination.lat, lon: state.destination.lng, name: state.destinationName }
        ];
        if (fromIdx < 0 || fromIdx >= slots.length || toIdx < 0 || toIdx >= slots.length || fromIdx === toIdx) return false;
        const [moved] = slots.splice(fromIdx, 1);
        slots.splice(toIdx, 0, moved);

        const newDest = slots[slots.length - 1];
        const newWaypoints = slots.slice(0, -1).map(item => ({
            id: item.id === '__dest__' ? `nav-wp-${Date.now()}` : item.id,
            lat: item.lat,
            lon: item.lon,
            name: item.name,
            kind: 'stop'
        }));

        const ok = await triggerReroute(state.mapInstance, {
            force: true,
            silentStart: true,
            overrideWaypoints: newWaypoints,
            overrideDestination: { lat: newDest.lat, lng: newDest.lon },
            overrideDestinationName: newDest.name || 'Destination',
            announcement: 'Stops reordered. Route updated.'
        });
        if (ok) {
            showToast('Trip stops reordered.');
        }
        return ok;
    }

    function setStopsDrawerOpen(open) {
        state.stopsDrawerOpen = Boolean(open);
        const drawer = document.getElementById('nav-stops-drawer');
        if (drawer) {
            drawer.classList.toggle('hidden', !state.stopsDrawerOpen);
        }
        if (state.stopsDrawerOpen) {
            renderNavStopsUI();
        } else {
            hideNavSearchSuggestions();
        }
    }

    function setMapPickMode(active) {
        state.isPickingStopOnMap = Boolean(active);
        const banner = document.getElementById('nav-pick-map-banner');
        if (banner) {
            banner.classList.toggle('hidden', !state.isPickingStopOnMap);
        }
        if (state.isPickingStopOnMap) {
            setStopsDrawerOpen(false);
        }
        renderRecenterButton();
    }

    function handleMapClick(latlng) {
        if (!state.active || !state.isPickingStopOnMap) return false;
        setMapPickMode(false);
        const ctx = typeof window.getNavigationHelperContext === 'function' ? window.getNavigationHelperContext() : null;
        const fallbackLabel = `${latlng.lat.toFixed(4)}, ${latlng.lng.toFixed(4)}`;
        const apiBase = ctx?.apiBase ?? ((window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') ? 'http://localhost:3001' : '');

        fetch(`${apiBase}/api/nearest-place?lat=${latlng.lat}&lng=${latlng.lng}`)
            .then(r => r.ok ? r.json() : null)
            .then(data => {
                const name = data?.display_name || fallbackLabel;
                addNextStopDuringNavigation({ lat: latlng.lat, lon: latlng.lng, name });
            })
            .catch(() => {
                addNextStopDuringNavigation({ lat: latlng.lat, lon: latlng.lng, name: fallbackLabel });
            });
        return true;
    }

    function hideNavSearchSuggestions() {
        const listEl = document.getElementById('nav-add-stop-suggestions');
        if (listEl) {
            listEl.innerHTML = '';
            listEl.classList.add('hidden');
        }
    }

    function renderNavSearchSuggestions(places, query = '') {
        const listEl = document.getElementById('nav-add-stop-suggestions');
        if (!listEl) return;
        listEl.innerHTML = '';
        if (!Array.isArray(places) || places.length === 0) {
            const empty = document.createElement('div');
            empty.className = 'route-place-empty';
            empty.textContent = query ? `0 results for "${query}"` : '0 results found';
            listEl.appendChild(empty);
            listEl.classList.remove('hidden');
            return;
        }
        places.slice(0, 8).forEach(place => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'route-place-suggestion';
            const nameSpan = document.createElement('span');
            nameSpan.className = 'route-place-name';
            nameSpan.textContent = place.name;
            const metaSpan = document.createElement('span');
            metaSpan.className = 'route-place-meta';
            metaSpan.textContent = place.subtitle || place.city || String(place.type || 'Place');
            btn.append(nameSpan, metaSpan);
            btn.addEventListener('click', () => {
                const input = document.getElementById('nav-add-stop-input');
                if (input) input.value = '';
                document.getElementById('btn-nav-add-stop-clear')?.classList.add('hidden');
                hideNavSearchSuggestions();
                addNextStopDuringNavigation({
                    lat: Number(place.lat),
                    lon: Number(place.lng),
                    name: place.name
                });
            });
            listEl.appendChild(btn);
        });
        listEl.classList.remove('hidden');
    }

    async function fetchNavAutocomplete(query) {
        if (state.navSearchAbort) state.navSearchAbort.abort();
        const controller = new AbortController();
        state.navSearchAbort = controller;
        const ctx = typeof window.getNavigationHelperContext === 'function' ? window.getNavigationHelperContext() : null;
        const apiBase = ctx?.apiBase ?? ((window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') ? 'http://localhost:3001' : '');

        try {
            const params = new URLSearchParams({
                q: query,
                limit: '8',
                target: 'waypoint',
                source: 'web'
            });
            const biasPos = state.position || (state.routeCoords[0] ? { lat: state.routeCoords[0][0], lng: state.routeCoords[0][1] } : null);
            if (biasPos) {
                params.set('lat', biasPos.lat.toFixed(5));
                params.set('lng', biasPos.lng.toFixed(5));
            }
            if (state.routeRegion || ctx?.region) {
                params.set('region', state.routeRegion || ctx.region);
            }
            const resp = await fetch(`${apiBase}/api/autocomplete?${params.toString()}`, { signal: controller.signal });
            if (!resp.ok) {
                hideNavSearchSuggestions();
                return;
            }
            const places = await resp.json();
            renderNavSearchSuggestions(Array.isArray(places) ? places : [], query);
        } catch (err) {
            if (err?.name !== 'AbortError') {
                console.warn('[NavSearch] Failed:', err);
            }
        }
    }

    function initNavStopsControls() {
        if (navControlsInitialized) return;
        navControlsInitialized = true;

        document.getElementById('nav-stops-btn')?.addEventListener('click', () => {
            setStopsDrawerOpen(!state.stopsDrawerOpen);
        });
        document.getElementById('btn-nav-close-stops')?.addEventListener('click', () => {
            setStopsDrawerOpen(false);
        });
        document.getElementById('btn-nav-cancel-pick')?.addEventListener('click', () => {
            setMapPickMode(false);
        });
        document.getElementById('btn-nav-skip-next-stop')?.addEventListener('click', () => {
            const nextNamed = getRemainingWaypoints().find(w => w.kind !== 'via');
            if (nextNamed) {
                removeRemainingStopDuringNavigation(nextNamed.id);
            }
        });

        const searchInput = document.getElementById('nav-add-stop-input');
        const clearBtn = document.getElementById('btn-nav-add-stop-clear');
        if (searchInput) {
            searchInput.addEventListener('input', () => {
                const q = searchInput.value.trim();
                clearBtn?.classList.toggle('hidden', !q);
                clearTimeout(state.navSearchTimer);
                if (q.length < 2) {
                    hideNavSearchSuggestions();
                    return;
                }
                state.navSearchTimer = setTimeout(() => fetchNavAutocomplete(q), 200);
            });
        }
        if (clearBtn && searchInput) {
            clearBtn.addEventListener('click', () => {
                searchInput.value = '';
                clearBtn.classList.add('hidden');
                hideNavSearchSuggestions();
                searchInput.focus();
            });
        }

        document.getElementById('btn-nav-add-playground')?.addEventListener('click', async () => {
            const ctx = typeof window.getNavigationHelperContext === 'function' ? window.getNavigationHelperContext() : null;
            if (!ctx || typeof ctx.loadPlaygrounds !== 'function') return;
            const playgrounds = await ctx.loadPlaygrounds();
            const origin = state.position || (state.routeCoords[0] ? { lat: state.routeCoords[0][0], lng: state.routeCoords[0][1] } : null);
            const sorted = [...(playgrounds || [])].sort((a, b) => {
                if (!origin) return 0;
                return getDistance(origin.lat, origin.lng, Number(a.lat), Number(a.lng))
                    - getDistance(origin.lat, origin.lng, Number(b.lat), Number(b.lng));
            });
            renderNavSearchSuggestions(sorted, 'playgrounds');
        });

        document.getElementById('btn-nav-add-home')?.addEventListener('click', () => {
            const ctx = typeof window.getNavigationHelperContext === 'function' ? window.getNavigationHelperContext() : null;
            const home = ctx?.homeLocation;
            if (!home || !Number.isFinite(home.lat) || !Number.isFinite(home.lng)) {
                showToast('Set your Home location in Settings first.');
                return;
            }
            addNextStopDuringNavigation({ lat: home.lat, lon: home.lng, name: 'Home' });
        });

        document.getElementById('btn-nav-pick-on-map')?.addEventListener('click', () => {
            setMapPickMode(true);
            showToast('Tap anywhere on the map to add your next stop.');
        });
    }

    function renderNavStopsUI(progress = null) {
        const remaining = getRemainingWaypoints();
        const remainingNamed = remaining.filter(w => w.kind !== 'via');

        // 1. Update badge count on Stops button
        const badge = document.getElementById('nav-stops-badge');
        if (badge) {
            if (remainingNamed.length > 0) {
                badge.textContent = String(remainingNamed.length);
                badge.classList.remove('hidden');
            } else {
                badge.classList.add('hidden');
            }
        }

        // 2. Update Next Stop floating pill
        const pill = document.getElementById('nav-next-stop-pill');
        const pillText = document.getElementById('nav-next-stop-text');
        if (pill && pillText) {
            if (state.active && remainingNamed.length > 0) {
                const nextStop = remainingNamed[0];
                const nextLegIdx = state.waypoints.findIndex((w, idx) => idx >= state.activeLegIdx && w.id === nextStop.id);
                const boundary = nextLegIdx >= 0 ? state.legBoundaries[nextLegIdx] : null;
                let distSuffix = '';
                if (boundary && progress) {
                    const distToStop = Math.max(0, boundary.endMeters - progress.traversed);
                    const etaMin = Math.max(1, Math.ceil(distToStop / CASUAL_SPEED_MPS / 60));
                    distSuffix = ` · ${formatDistanceShort(distToStop)} (${etaMin} min)`;
                }
                pillText.textContent = `Next stop: ${nextStop.name || 'Stop'}${distSuffix}`;
                pill.classList.remove('hidden');
            } else {
                pill.classList.add('hidden');
            }
        }

        // 3. Render drawer list if open
        if (!state.stopsDrawerOpen) return;
        const listEl = document.getElementById('nav-stops-list');
        if (!listEl) return;
        listEl.innerHTML = '';

        const totalSlots = remainingNamed.length + (state.destination ? 1 : 0);
        remainingNamed.forEach((wp, idx) => {
            const row = document.createElement('div');
            row.className = 'nav-stop-row';
            const legIdx = state.waypoints.findIndex((w, i) => i >= state.activeLegIdx && w.id === wp.id);
            const boundary = legIdx >= 0 ? state.legBoundaries[legIdx] : null;
            let metaText = 'Upcoming stop';
            if (boundary && progress) {
                const distM = Math.max(0, boundary.endMeters - progress.traversed);
                metaText = `${formatDistanceShort(distM)} · ${Math.max(1, Math.ceil(distM / CASUAL_SPEED_MPS / 60))} min`;
            } else if (boundary) {
                metaText = `${formatDistanceShort(boundary.endMeters)} from start`;
            }

            const badgeEl = document.createElement('span');
            badgeEl.className = 'route-stop-badge';
            badgeEl.textContent = String(idx + 1);

            const info = document.createElement('div');
            info.className = 'nav-stop-row-info';
            const nameEl = document.createElement('span');
            nameEl.className = 'nav-stop-row-name';
            nameEl.textContent = wp.name || `Stop ${idx + 1}`;
            const metaEl = document.createElement('span');
            metaEl.className = 'nav-stop-row-meta';
            metaEl.textContent = metaText;
            info.append(nameEl, metaEl);

            const actions = document.createElement('div');
            actions.className = 'nav-stop-row-actions';

            if (idx > 0) {
                const upBtn = document.createElement('button');
                upBtn.type = 'button';
                upBtn.className = 'nav-stop-icon-btn';
                upBtn.title = 'Move stop earlier';
                upBtn.innerHTML = '<i class="fa-solid fa-arrow-up"></i>';
                upBtn.addEventListener('click', () => reorderRemainingTripSlots(idx, idx - 1));
                actions.appendChild(upBtn);
            }
            if (idx < totalSlots - 1) {
                const downBtn = document.createElement('button');
                downBtn.type = 'button';
                downBtn.className = 'nav-stop-icon-btn';
                downBtn.title = 'Move stop later';
                downBtn.innerHTML = '<i class="fa-solid fa-arrow-down"></i>';
                downBtn.addEventListener('click', () => reorderRemainingTripSlots(idx, idx + 1));
                actions.appendChild(downBtn);
            }
            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'nav-stop-icon-btn danger';
            delBtn.title = 'Remove / skip stop';
            delBtn.innerHTML = '<i class="fa-solid fa-trash-can"></i>';
            delBtn.addEventListener('click', () => removeRemainingStopDuringNavigation(wp.id));
            actions.appendChild(delBtn);

            row.append(badgeEl, info, actions);
            listEl.appendChild(row);
        });

        // Final destination row
        if (state.destination) {
            const destRow = document.createElement('div');
            destRow.className = 'nav-stop-row';

            const dot = document.createElement('i');
            dot.className = 'fa-solid fa-square route-point-dot end';

            const info = document.createElement('div');
            info.className = 'nav-stop-row-info';
            const nameEl = document.createElement('span');
            nameEl.className = 'nav-stop-row-name';
            nameEl.textContent = state.destinationName || 'Destination';
            const metaEl = document.createElement('span');
            metaEl.className = 'nav-stop-row-meta';
            metaEl.textContent = 'Final destination';
            info.append(nameEl, metaEl);

            const actions = document.createElement('div');
            actions.className = 'nav-stop-row-actions';
            if (remainingNamed.length > 0) {
                const upBtn = document.createElement('button');
                upBtn.type = 'button';
                upBtn.className = 'nav-stop-icon-btn';
                upBtn.title = 'Move destination earlier';
                upBtn.innerHTML = '<i class="fa-solid fa-arrow-up"></i>';
                upBtn.addEventListener('click', () => reorderRemainingTripSlots(remainingNamed.length, remainingNamed.length - 1));
                actions.appendChild(upBtn);
            }

            destRow.append(dot, info, actions);
            listEl.appendChild(destRow);
        }
    }

    // --- Voice ---
    function speak(text) {
        if (state.muted || !('speechSynthesis' in window)) return;
        window.speechSynthesis.cancel();
        const utterance = new SpeechSynthesisUtterance(text);
        utterance.rate = 1.0;
        utterance.pitch = 1.0;
        utterance.volume = 1.0;
        window.speechSynthesis.speak(utterance);
    }

    // --- Wake Lock ---
    async function requestWakeLock() {
        try {
            if ('wakeLock' in navigator) {
                state.wakeLock = await navigator.wakeLock.request('screen');
                state.wakeLock.addEventListener('release', () => {
                    state.wakeLock = null;
                    updateNavPermissionsPanel();
                });
                updateNavPermissionsPanel();
            }
        } catch (err) {
            console.warn('Wake lock request failed:', err);
            updateNavPermissionsPanel();
        }
    }

    function releaseWakeLock() {
        if (state.wakeLock) {
            state.wakeLock.release();
            state.wakeLock = null;
        }
    }

    // Update navigation permissions panel status
    function updateNavPermissionsPanel() {
        const panel = document.getElementById('nav-permissions-panel');
        if (!panel) return;

        // Keep navigation friction-free: hide the permissions checklist during active GPS or manual fallback
        const urlParams = new URLSearchParams(window.location?.search || '');
        const isDebugOrSim = urlParams.has('debug') || urlParams.has('sim');
        if (state.position || state.manualFallback || !isDebugOrSim) {
            panel.classList.add('hidden');
            return;
        }

        panel.classList.remove('hidden');

        // 1. GPS Status
        const gpsStateEl = document.getElementById('perm-status-gps');
        const gpsBtn = document.getElementById('btn-fix-gps');
        const gpsDenied = localStorage.getItem("geolocation_denied") === "true";
        const gpsGranted = localStorage.getItem("geolocation_granted") === "true";

        if (gpsGranted) {
            gpsStateEl.className = 'perm-state status-granted';
            gpsStateEl.textContent = 'Allowed';
            gpsBtn.classList.add('hidden');
        } else if (gpsDenied) {
            gpsStateEl.className = 'perm-state status-denied';
            gpsStateEl.textContent = 'Blocked';
            gpsBtn.className = 'btn-perm-action';
            gpsBtn.textContent = 'Fix';
        } else {
            gpsStateEl.className = 'perm-state status-pending';
            gpsStateEl.textContent = 'Pending Lock...';
            gpsBtn.className = 'btn-perm-action';
            gpsBtn.textContent = 'Allow';
        }

        // 2. Compass Status
        const compassStateEl = document.getElementById('perm-status-compass');
        const compassBtn = document.getElementById('btn-fix-compass');
        const compassMockState = isDebugOrSim ? (localStorage.getItem("mock_compass_state") || "default") : "default";

        if (state._hasDeviceHeading || compassMockState === 'granted') {
            compassStateEl.className = 'perm-state status-granted';
            compassStateEl.textContent = 'Allowed';
            compassBtn.classList.add('hidden');
        } else if (compassMockState === 'unsupported') {
            compassStateEl.className = 'perm-state status-denied';
            compassStateEl.textContent = 'Unsupported';
            compassBtn.classList.add('hidden');
        } else if (compassMockState === 'denied') {
            compassStateEl.className = 'perm-state status-denied';
            compassStateEl.textContent = 'Blocked';
            compassBtn.className = 'btn-perm-action';
            compassBtn.textContent = 'Allow';
        } else {
            compassStateEl.className = 'perm-state status-pending';
            compassStateEl.textContent = 'Pending...';
            compassBtn.className = 'btn-perm-action';
            compassBtn.textContent = 'Allow';
        }

        // 3. Wake Lock Status
        const wakeStateEl = document.getElementById('perm-status-wakelock');
        const wakeBtn = document.getElementById('btn-fix-wakelock');
        const wakeMockState = isDebugOrSim ? (localStorage.getItem("mock_wakelock_state") || "default") : "default";

        if (state.wakeLock || wakeMockState === 'granted') {
            wakeStateEl.className = 'perm-state status-granted';
            wakeStateEl.textContent = 'Allowed';
            wakeBtn.classList.add('hidden');
        } else if (wakeMockState === 'unsupported' || (!('wakeLock' in navigator) && wakeMockState === 'default')) {
            wakeStateEl.className = 'perm-state status-denied';
            wakeStateEl.textContent = 'Unsupported';
            wakeBtn.classList.add('hidden');
        } else if (wakeMockState === 'denied') {
            wakeStateEl.className = 'perm-state status-denied';
            wakeStateEl.textContent = 'Blocked';
            wakeBtn.className = 'btn-perm-action';
            wakeBtn.textContent = 'Request';
        } else {
            wakeStateEl.className = 'perm-state status-pending';
            wakeStateEl.textContent = 'Ready';
            wakeBtn.className = 'btn-perm-action';
            wakeBtn.textContent = 'Request';
        }
    }

    // --- UI ---
    function showOverlay() {
        if (document.body) {
            document.body.classList.add('nav-session-active');
        }
        const overlay = document.getElementById('nav-overlay');
        if (overlay) {
            overlay.classList.remove('hidden');
            overlay.classList.add('visible');
        }
        // Hide the control panel
        const panel = document.getElementById('control-panel');
        if (panel) panel.classList.add('collapsed');
        const toggle = document.getElementById('panel-toggle');
        if (toggle) toggle.classList.add('hidden');

        // Show permissions checklist (only in debug/sim when awaiting lock)
        updateNavPermissionsPanel();
    }

    function hideOverlay() {
        if (document.body) {
            document.body.classList.remove('nav-session-active');
        }
        const overlay = document.getElementById('nav-overlay');
        if (overlay) {
            overlay.classList.remove('visible');
            overlay.classList.add('hidden');
        }
        const isSharedViewer = typeof window.isSharedRouteViewerActive === 'function' && window.isSharedRouteViewerActive();
        const panel = document.getElementById('control-panel');
        const toggle = document.getElementById('panel-toggle');
        if (isSharedViewer) {
            if (panel) panel.classList.remove('collapsed');
            if (toggle) toggle.classList.add('hidden');
        } else if (toggle) {
            toggle.classList.remove('hidden');
        }
    }

    function updateManeuverBanner(maneuver, distance) {
        const iconEl = document.getElementById('nav-maneuver-icon');
        const textEl = document.getElementById('nav-maneuver-text');
        const distEl = document.getElementById('nav-maneuver-dist');

        if (iconEl) iconEl.className = `fa-solid ${maneuver.icon}`;
        if (textEl) textEl.textContent = maneuver.instruction;
        if (distEl) {
            distEl.textContent = distance !== null ? formatDistanceShort(distance) : '';
        }
    }

    function updateBottomBar() {
        const distEl = document.getElementById('nav-remaining-dist');
        const etaEl = document.getElementById('nav-eta');

        if (!state.position || state.routeCoords.length === 0) return;

        const progress = getRouteProgressMeters();
        if (!progress) return;

        // Sum remaining distance from closest point to end
        let remaining = 0;
        for (let i = progress.closestIdx; i < state.routeCoords.length - 1; i++) {
            remaining += getDistance(
                state.routeCoords[i][0], state.routeCoords[i][1],
                state.routeCoords[i + 1][0], state.routeCoords[i + 1][1]
            );
        }

        const remainingMiles = (remaining / 1609.34).toFixed(1);
        const etaMinutes = Math.ceil(remaining / CASUAL_SPEED_MPS / 60);

        if (distEl) distEl.textContent = `${remainingMiles} mi`;
        if (etaEl) etaEl.textContent = `${etaMinutes} min`;
        renderNavStopsUI(progress);
    }

    function getRouteProgressMeters() {
        if (!state.position || state.routeCoords.length === 0) return null;

        const findClosestInRange = (startIdx, endIdx) => {
            let minD = Infinity;
            let bestI = startIdx;
            const clampedStart = Math.max(0, startIdx);
            const clampedEnd = Math.min(state.routeCoords.length - 1, endIdx);
            for (let i = clampedStart; i <= clampedEnd; i++) {
                const d = getDistance(
                    state.position.lat,
                    state.position.lng,
                    state.routeCoords[i][0],
                    state.routeCoords[i][1]
                );
                if (d < minD) {
                    minD = d;
                    bestI = i;
                }
            }
            return { closestIdx: bestI, distanceFromRoute: minD };
        };

        // Prefer active leg window (activeLegIdx .. activeLegIdx+1) so out-and-back legs don't jump early
        let match = null;
        if (state.legBoundaries.length > 1 && state.activeLegIdx < state.legBoundaries.length) {
            const cur = state.legBoundaries[state.activeLegIdx];
            const next = state.legBoundaries[Math.min(state.legBoundaries.length - 1, state.activeLegIdx + 1)];
            const localMatch = findClosestInRange(cur.coordStart, next.coordEnd);
            if (localMatch.distanceFromRoute <= 60) {
                match = localMatch;
            }
        }
        if (!match) {
            match = findClosestInRange(0, state.routeCoords.length - 1);
        }

        const { closestIdx, distanceFromRoute: minDist } = match;
        let traversed = 0;
        for (let i = 0; i < closestIdx; i++) {
            traversed += getDistance(
                state.routeCoords[i][0], state.routeCoords[i][1],
                state.routeCoords[i + 1][0], state.routeCoords[i + 1][1]
            );
        }

        return { closestIdx, traversed, distanceFromRoute: minDist };
    }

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
        setTimeout(() => toast.classList.remove('visible'), 4000);
    }

    // --- Geometry Helpers ---
    function flattenSegments(segments) {
        const coords = [];
        segments.forEach(seg => {
            if (seg.coords) {
                seg.coords.forEach(c => {
                    // Avoid duplicates at segment joins
                    const last = coords[coords.length - 1];
                    if (!last || last[0] !== c[0] || last[1] !== c[1]) {
                        coords.push(c);
                    }
                });
            }
        });
        return coords;
    }

    function getDistance(lat1, lon1, lat2, lon2) {
        const dy = (lat2 - lat1) * 111000;
        const dx = (lon2 - lon1) * 111000 * Math.cos(lat1 * Math.PI / 180);
        return Math.sqrt(dx * dx + dy * dy);
    }

    function getBearing(pt1, pt2) {
        const lat1 = pt1[0] * Math.PI / 180;
        const lat2 = pt2[0] * Math.PI / 180;
        const dLon = (pt2[1] - pt1[1]) * Math.PI / 180;
        const y = Math.sin(dLon) * Math.cos(lat2);
        const x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dLon);
        return (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
    }

    function formatDistanceShort(meters) {
        const miles = meters / 1609.34;
        if (miles < 0.1) {
            const feet = Math.round(meters * 3.28084);
            return `${Math.round(feet / 10) * 10} ft`;
        }
        return `${miles.toFixed(1)} mi`;
    }

    function formatDistanceVoice(meters) {
        const feet = Math.round(meters * 3.28084);
        if (feet < 528) { // < 0.1 mi
            return `${Math.round(feet / 50) * 50} feet`;
        }
        const miles = (meters / 1609.34).toFixed(1);
        return `${miles} miles`;
    }

    // --- Telemetry Logging API Gateway Calls ---
    function getAuthHeaders() {
        const headers = {
            "Content-Type": "application/json",
            ...(window.getGuestHeaders ? window.getGuestHeaders() : {})
        };
        const storedAuth = localStorage.getItem("pocketbase_auth");
        if (storedAuth) {
            try {
                const authData = JSON.parse(storedAuth);
                if (authData && authData.token) {
                    headers["Authorization"] = `Bearer ${authData.token}`;
                }
            } catch (e) {
                console.error("Error reading auth token", e);
            }
        }
        return headers;
    }

    function isSyncActive() {
        const hasAuth = localStorage.getItem("pocketbase_auth") !== null;
        const syncSetting = localStorage.getItem("cloud_sync_enabled");
        const isSyncEnabled = (syncSetting === null || syncSetting === "true");
        return hasAuth && isSyncEnabled;
    }

    function generateUUID() {
        if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
            return crypto.randomUUID();
        }
        return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function(c) {
            var r = Math.random() * 16 | 0, v = c == 'x' ? r : (r & 0x3 | 0x8);
            return v.toString(16);
        });
    }

    async function startRouteLogging(segments) {
        if (!segments || segments.length === 0) return;
        
        let totalLength = 0;
        segments.forEach(seg => totalLength += seg.length);
        
        const CASUAL_SPEED_MPS = 4.47;
        const totalEstimatedTime = totalLength / CASUAL_SPEED_MPS;
        
        let startName = "Start Point";
        let endName = "Destination";
        const routeTitle = typeof window.currentRouteTitle === "string" ? window.currentRouteTitle.trim() : "";
        if (routeTitle && routeTitle !== "Custom Route") {
            endName = routeTitle;
        }
        
        const activePreset = document.querySelector(".preset-item.active");
        if (activePreset) {
            const nameSpan = activePreset.querySelector(".preset-name");
            if (nameSpan) {
                const text = nameSpan.textContent.trim();
                if (text.includes("➔")) {
                    const parts = text.split("➔");
                    startName = parts[0].trim();
                    endName = parts[1].trim();
                } else {
                    endName = text;
                }
            }
        }
        
        const routeGeojson = {
            type: "FeatureCollection",
            features: segments.map(seg => ({
                type: "Feature",
                geometry: {
                    type: "LineString",
                    coordinates: seg.coords.map(c => [c[1], c[0]])
                },
                properties: {
                    name: seg.name,
                    type: seg.type,
                    length: seg.length
                }
            }))
        };
        
        const weights = {};
        if (typeof getWeightsFromSliders === "function") {
            Object.assign(weights, getWeightsFromSliders());
        } else if (typeof DEFAULT_WEIGHTS !== "undefined") {
            Object.assign(weights, DEFAULT_WEIGHTS);
        }
        
        const startLat = segments[0].coords[0][0];
        const startLon = segments[0].coords[0][1];
        const endLat = segments[segments.length - 1].coords[segments[segments.length - 1].coords.length - 1][0];
        const endLon = segments[segments.length - 1].coords[segments[segments.length - 1].coords.length - 1][1];
        const persistableNearName = (value) => {
            const trimmed = String(value || "").trim();
            if (!trimmed || /^near -?\d+(\.\d+)?,\s*-?\d+(\.\d+)?$/i.test(trimmed)) return null;
            return trimmed.toLowerCase().startsWith("near ") ? trimmed : `near ${trimmed}`;
        };
        const startNearName = persistableNearName(document.getElementById("route-start-input")?.value);
        const endNearName = persistableNearName(document.getElementById("route-end-input")?.value);
        
        const tempId = generateUUID();
        state.routeId = tempId;
        state.lastLoggedTime = Date.now();
        state.localTicksCache = [];
        state.routeGeojson = routeGeojson;
        state.idleAnchorPosition = {
            lat: startLat,
            lon: startLon,
            timestampMs: Date.now()
        };
        
        state.localStartRequest = {
            local_id: tempId,
            server_id: null,
            display_name: "",
            notes: "",
            start_lat: startLat,
            start_lon: startLon,
            end_lat: endLat,
            end_lon: endLon,
            start_point_name: startName,
            end_point_name: endName,
            start_near_name: startNearName,
            end_near_name: endNearName,
            waypoints: toCanonicalApiWaypoints(state.waypoints),
            total_length_meters: totalLength,
            total_estimated_time_seconds: totalEstimatedTime,
            started_at: new Date().toISOString(),
            weights: weights
        };

        if (isSyncActive()) {
            const payload = {
                start_lat: startLat,
                start_lon: startLon,
                end_lat: endLat,
                end_lon: endLon,
                start_point_name: startName,
                end_point_name: endName,
                start_near_name: startNearName,
                end_near_name: endNearName,
                route_geojson: routeGeojson,
                total_length_meters: totalLength,
                total_estimated_time_seconds: totalEstimatedTime,
                device_type: "web",
                weights: weights,
                client_session_id: window.analyticsSessionId
            };
            
            try {
                const base = typeof API_BASE !== "undefined" ? API_BASE : "";
                const response = await fetch(`${base}/api/navigation/start`, {
                    method: "POST",
                    headers: getAuthHeaders(),
                    body: JSON.stringify(payload)
                });
                if (response.ok) {
                    const data = await response.json();
                    state.routeId = data.route_id;
                    state.localStartRequest.local_id = data.route_id; // match IDs
                    state.localStartRequest.server_id = data.route_id;
                    console.log("[Navigation] Telemetry route created remotely:", state.routeId);
                }
            } catch (err) {
                console.error("[Navigation] Failed to start route recording remotely:", err);
            }
        } else {
            console.log("[Navigation] Guest or Sync Disabled: session running locally:", state.routeId);
        }
        if (window.sendAnalyticsEvent) {
            window.sendAnalyticsEvent("/api/analytics/route-event", {
                event_type: "navigation_started",
                route_id: state.routeId,
                route_type: "dynamic",
                start_lat: startLat,
                start_lon: startLon,
                end_lat: endLat,
                end_lon: endLon,
                start_point_name: startName,
                end_point_name: endName,
                total_length_meters: totalLength,
                segment_count: segments.length,
                weights,
                metadata: {
                    sync_active: isSyncActive(),
                    total_estimated_time_seconds: totalEstimatedTime
                }
            });
        }
    }

    async function logTick(lat, lng, accuracy, speed) {
        if (!state.routeId) return;
        
        const now = Date.now();
        const timeElapsed = (now - state.lastLoggedTime) / 1000;
        
        let shouldLog = false;
        if (!state.lastLoggedPosition) {
            shouldLog = true;
        } else {
            const dist = getDistance(
                state.lastLoggedPosition.lat, state.lastLoggedPosition.lng,
                lat, lng
            );
            if (dist >= 2.0 || timeElapsed >= 3.0) {
                shouldLog = true;
            }
        }
        
        if (!shouldLog) return;
        
        state.lastLoggedPosition = { lat, lng };
        state.lastLoggedTime = now;
        
        const tick = {
            lat: lat,
            lon: lng,
            speed: speed || 0,
            direction: state.heading || 0,
            accuracy: accuracy || 0,
            altitude: 0,
            timestamp: new Date().toISOString()
        };
        
        state.localTicksCache.push(tick);
        
        // Keep ticks local during active navigation. They are uploaded in one
        // batch when the route ends to avoid frequent radio wakeups.
    }

    async function endRouteLogging() {
        if (!state.routeId) return;

        const routeId = state.routeId;
        state.routeId = null;

        // Avoid polluting ride history with empty 0-GPS manual step-through sessions
        if (
            state.manualFallback &&
            !state.position &&
            !state.localStartRequest?.server_id &&
            (!Array.isArray(state.localTicksCache) || state.localTicksCache.length === 0)
        ) {
            state.localStartRequest = null;
            return;
        }
        
        let status = "cancelled";
        let finalLat = null;
        let finalLon = null;
        
        if (state.position && state.routeCoords.length > 0) {
            finalLat = state.position.lat;
            finalLon = state.position.lng;
            const dest = state.routeCoords[state.routeCoords.length - 1];
            const distToDest = getDistance(finalLat, finalLon, dest[0], dest[1]);
            if (distToDest <= 50.0) {
                status = "completed";
            }
        }
        
        // 1. Calculate stats locally with the shared navigation metric filter.
        const metricSummary = window.NavigationMetricFilter
            ? window.NavigationMetricFilter.summarizeTicks(state.localTicksCache)
            : { distanceMeters: 0, durationSeconds: 0 };
        let actualDistance = metricSummary.distanceMeters || 0.0;
        let actualDuration = metricSummary.durationSeconds || 0.0;
        
        const avgSpeed = actualDuration > 0 ? (actualDistance / actualDuration) : 0.0;
        const startReq = state.localStartRequest;
        
        // 2. Save locally to localStorage
        const currentAuth = localStorage.getItem("pocketbase_auth");
        let currentUserId = null;
        if (currentAuth) {
            try {
                currentUserId = JSON.parse(currentAuth).record.id;
            } catch (e) {}
        }
        
        if (startReq) {
            const localRoute = {
                local_id: routeId,
                id: routeId,
                server_id: startReq.server_id,
                display_name: startReq.display_name,
                notes: startReq.notes,
                start_lat: startReq.start_lat,
                start_lon: startReq.start_lon,
                end_lat: startReq.end_lat,
                end_lon: startReq.end_lon,
                start_point_name: startReq.start_point_name,
                end_point_name: startReq.end_point_name,
                start_near_name: startReq.start_near_name,
                end_near_name: startReq.end_near_name,
                route_geojson: state.routeGeojson,
                total_length_meters: startReq.total_length_meters,
                total_estimated_time_seconds: startReq.total_estimated_time_seconds,
                status: status,
                started_at: startReq.started_at,
                ended_at: new Date().toISOString(),
                ended_lat: finalLat,
                ended_lon: finalLon,
                actual_distance_meters: actualDistance,
                actual_duration_seconds: actualDuration,
                average_speed: avgSpeed,
                device_type: "web",
                weights: startReq.weights,
                userId: currentUserId,
                synced: isSyncActive(),
                ticks: state.localTicksCache
            };
            
            let localRoutes = [];
            try {
                localRoutes = JSON.parse(localStorage.getItem("colorado_bike_map_local_routes") || "[]");
            } catch (e) {}
            localRoutes.unshift(localRoute);
            localStorage.setItem("colorado_bike_map_local_routes", JSON.stringify(localRoutes));
            console.log("[Navigation] Saved route locally to localStorage.");
        }
        
        // 3. Complete remote logging if sync was active
        if (isSyncActive()) {
            const endPayload = {
                status: status,
                ended_lat: finalLat,
                ended_lon: finalLon,
                ended_at: new Date().toISOString(),
                ticks: state.localTicksCache,
                client_session_id: window.analyticsSessionId
            };
            
            try {
                const base = typeof API_BASE !== "undefined" ? API_BASE : "";
                const response = await fetch(`${base}/api/navigation/${routeId}/end`, {
                    method: "POST",
                    headers: getAuthHeaders(),
                    body: JSON.stringify(endPayload)
                });
                
                if (response.ok) {
                    console.log("[Navigation] Telemetry ended remotely successfully.");
                }
            } catch (err) {
                console.error("[Navigation] Failed to stop route recording remotely:", err);
            }
        }
        if (window.sendAnalyticsEvent) {
            window.sendAnalyticsEvent("/api/analytics/route-event", {
                event_type: "navigation_ended",
                route_id: routeId,
                route_type: "dynamic",
                start_lat: startReq?.start_lat,
                start_lon: startReq?.start_lon,
                end_lat: startReq?.end_lat,
                end_lon: startReq?.end_lon,
                start_point_name: startReq?.start_point_name,
                end_point_name: startReq?.end_point_name,
                total_length_meters: startReq?.total_length_meters,
                weights: startReq?.weights,
                metadata: {
                    status,
                    ended_lat: finalLat,
                    ended_lon: finalLon,
                    actual_distance_meters: actualDistance,
                    actual_duration_seconds: actualDuration,
                    tick_count: state.localTicksCache.length,
                    sync_active: isSyncActive()
                }
            });
        }
        
        if (window.openCompletedRouteHistory) {
            await window.openCompletedRouteHistory(routeId);
        } else if (window.loadHistory) {
            await window.loadHistory();
        }
        
        // Auto-trigger background sync if logged in
        if (window.syncPendingRoutes) {
            window.syncPendingRoutes();
        }
        
        state.lastLoggedPosition = null;
        state.lastLoggedTime = 0;
        state.localStartRequest = null;
        state.routeGeojson = null;
        state.localTicksCache = [];
        state.idleAnchorPosition = null;
    }

    function updateIdleAnchor(lat, lon, accuracy) {
        const filter = window.NavigationMetricFilter;
        if (!filter) return false;

        const accuracyNumber = Number(accuracy);
        if (Number.isFinite(accuracyNumber) && accuracyNumber > filter.CONFIG.maxAccuracyMeters) {
            return false;
        }

        const now = Date.now();
        const current = { lat, lon, timestampMs: now };
        if (!state.idleAnchorPosition) {
            state.idleAnchorPosition = current;
            return false;
        }

        const distanceFromAnchor = filter.distanceMeters(state.idleAnchorPosition, current);
        if (distanceFromAnchor > filter.CONFIG.stationaryRadiusMeters) {
            state.idleAnchorPosition = current;
            return false;
        }

        return filter.shouldAutoEndForIdle(state.idleAnchorPosition, current, now);
    }

    // --- Expose public API ---
    return {
        start,
        stop,
        toggleMute,
        recenter: recenterCamera,
        stepManeuver: (delta) => focusManualStep(state.currentManeuverIdx + delta, { announce: true, userStep: true }),
        retryGps: () => retryGpsWatch(state.sessionToken, { explicitRetry: true }),
        handleMapClick,
        addNextStop: addNextStopDuringNavigation,
        removeStop: removeRemainingStopDuringNavigation,
        reorderStops: reorderRemainingTripSlots,
        state
    };
})();
