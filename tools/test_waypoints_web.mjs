import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const navSource = readFileSync(new URL('../frontend/navigation.js', import.meta.url), 'utf8');
const htmlSource = readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
const appSource = readFileSync(new URL('../frontend/app.js', import.meta.url), 'utf8');
const cssSource = readFileSync(new URL('../frontend/style.css', import.meta.url), 'utf8');

function makeElement(id = '') {
    const classes = new Set();
    const listeners = new Map();
    const children = [];
    return {
        id,
        value: '',
        textContent: '',
        innerHTML: '',
        dataset: {},
        style: {},
        children,
        classList: {
            add: (...cls) => cls.forEach(c => classes.add(c)),
            remove: (...cls) => cls.forEach(c => classes.delete(c)),
            toggle: (c, force) => {
                if (force === undefined) {
                    if (classes.has(c)) classes.delete(c);
                    else classes.add(c);
                } else if (force) classes.add(c);
                else classes.delete(c);
            },
            contains: (c) => classes.has(c),
        },
        addEventListener: (ev, fn) => listeners.set(ev, fn),
        removeEventListener: (ev) => listeners.delete(ev),
        append: (...nodes) => children.push(...nodes),
        appendChild: (node) => { children.push(node); return node; },
        querySelector: () => null,
        focus: () => {},
        click: () => listeners.get('click')?.(),
    };
}

function createNavHarness({ fetchImpl } = {}) {
    const elements = new Map();
    const getEl = (id) => {
        if (!elements.has(id)) elements.set(id, makeElement(id));
        return elements.get(id);
    };
    const storage = new Map();
    const spoken = [];
    const mapInstance = {
        getCenter: () => ({ lng: -105.27, lat: 40.015 }),
        getZoom: () => 14,
        getBearing: () => 0,
        getPitch: () => 0,
        easeTo: () => {},
    };
    const documentObj = {
        getElementById: getEl,
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: () => makeElement(),
        body: makeElement('body'),
    };
    const windowObj = {
        location: { hostname: 'localhost', search: '' },
        isSecureContext: true,
        speechSynthesis: {
            cancel: () => {},
            speak: (u) => spoken.push(u.text),
        },
        addEventListener: () => {},
        removeEventListener: () => {},
        drawRoute: () => {},
    };
    const sandbox = {
        window: windowObj,
        document: documentObj,
        navigator: {
            geolocation: {
                watchPosition: () => 1,
                clearWatch: () => {},
            },
        },
        localStorage: {
            getItem: (k) => (storage.has(k) ? storage.get(k) : null),
            setItem: (k, v) => storage.set(k, String(v)),
            removeItem: (k) => storage.delete(k),
        },
        SpeechSynthesisUtterance: class {
            constructor(text) { this.text = text; }
        },
        URLSearchParams,
        AbortController,
        fetch: fetchImpl || (async () => ({ ok: true, json: async () => ({}) })),
        console: { log() {}, warn() {}, error() {} },
        setTimeout,
        clearTimeout,
        Date,
        Math,
    };
    vm.runInNewContext(`${navSource}\nthis.Navigation = Navigation;`, sandbox);
    return { Navigation: sandbox.Navigation, mapInstance, spoken, elements };
}

test('index.html includes multi-stop planner controls, context menu, and nav stops drawer', () => {
    assert.ok(htmlSource.includes('id="route-waypoints-container"'));
    assert.ok(htmlSource.includes('id="btn-add-stop"'));
    assert.ok(htmlSource.includes('id="btn-reverse-route"'));
    assert.ok(htmlSource.includes('id="btn-loop-route"'));
    assert.ok(htmlSource.includes('id="route-legs-summary"'));
    assert.ok(htmlSource.includes('id="map-context-menu"'));
    assert.ok(htmlSource.includes('id="nav-stops-drawer"'));
    assert.ok(htmlSource.includes('id="nav-next-stop-pill"'));
    assert.ok(htmlSource.includes('id="nav-pick-map-banner"'));
});

test('Navigation emits stop-arrival cues for named stops and skips via shaping points', () => {
    const { Navigation, mapInstance } = createNavHarness();
    const segments = [
        { leg_index: 0, name: 'Pearl St', type: 'residential', length: 300, coords: [[40.015, -105.27], [40.017, -105.27]] },
        { leg_index: 1, name: 'Boulder Creek Path', type: 'separated_path', length: 400, coords: [[40.017, -105.27], [40.017, -105.265]] },
        { leg_index: 2, name: 'Folsom St', type: 'busy_with_lane', length: 500, coords: [[40.017, -105.265], [40.022, -105.265]] },
    ];
    const legs = [
        { leg_index: 0, segment_start: 0, segment_end: 1, distance_meters: 300 },
        { leg_index: 1, segment_start: 1, segment_end: 2, distance_meters: 400 },
        { leg_index: 2, segment_start: 2, segment_end: 3, distance_meters: 500 },
    ];
    const waypoints = [
        { lat: 40.017, lon: -105.27, name: '', kind: 'via' },
        { lat: 40.017, lon: -105.265, name: 'Coffee Shop', kind: 'stop' },
    ];

    Navigation.start(segments, mapInstance, {
        waypoints,
        legs,
        destinationName: 'Valmont Bike Park',
        destination: { lat: 40.022, lng: -105.265 },
    });

    const stopManeuvers = Navigation.state.maneuvers.filter(m => m.isStopArrival);
    assert.equal(stopManeuvers.length, 1, 'via shaping point should not create a stop-arrival maneuver');
    assert.match(stopManeuvers[0].instruction, /Stop 1: Coffee Shop/);

    const finalManeuver = Navigation.state.maneuvers[Navigation.state.maneuvers.length - 1];
    assert.equal(finalManeuver.icon, 'fa-flag-checkered');
    assert.match(finalManeuver.instruction, /Valmont Bike Park/);
    Navigation.stop(mapInstance);
});

test('Navigation addNextStop inserts immediately next and reorderStops clears via points', async () => {
    const routeCalls = [];
    const fetchImpl = async (url, init) => {
        if (String(url).includes('/api/route')) {
            const body = JSON.parse(init.body);
            routeCalls.push(body);
            const segs = [];
            const legs = [];
            const legCount = (body.waypoints?.length || 0) + 1;
            for (let i = 0; i < legCount; i++) {
                segs.push({
                    leg_index: i,
                    name: `Leg ${i}`,
                    type: 'separated_path',
                    length: 250,
                    coords: [[40.015 + i * 0.001, -105.27], [40.016 + i * 0.001, -105.27]],
                });
                legs.push({ leg_index: i, segment_start: i, segment_end: i + 1, distance_meters: 250 });
            }
            return { ok: true, json: async () => ({ segments: segs, legs, total_length_meters: 250 * legCount, total_weight: 250 }) };
        }
        return { ok: true, json: async () => ({}) };
    };

    const { Navigation, mapInstance } = createNavHarness({ fetchImpl });
    let lastModified = null;
    Navigation.start(
        [{ leg_index: 0, name: 'Start Path', type: 'separated_path', length: 500, coords: [[40.015, -105.27], [40.02, -105.27]] }],
        mapInstance,
        {
            waypoints: [
                { lat: 40.017, lon: -105.268, name: '', kind: 'via' },
                { lat: 40.018, lon: -105.266, name: 'Playground', kind: 'stop' },
            ],
            legs: [
                { leg_index: 0, segment_start: 0, segment_end: 1, distance_meters: 500 },
            ],
            destinationName: 'Home',
            destination: { lat: 40.02, lng: -105.27 },
            onRouteModified: (u) => { lastModified = u; },
        }
    );

    // 1. Add stop during active nav -> inserts as NEXT immediate stop (index 0)
    const added = await Navigation.addNextStop({ lat: 40.016, lon: -105.269, name: 'Bakery' });
    assert.equal(added, true);
    assert.equal(routeCalls.length, 1);
    assert.deepEqual(
        routeCalls[0].waypoints.map(w => ({ name: w.name, kind: w.kind })),
        [
            { name: 'Bakery', kind: 'stop' },
            { name: '', kind: 'via' },
            { name: 'Playground', kind: 'stop' },
        ]
    );
    assert.equal(lastModified.waypoints[0].name, 'Bakery');

    // 2. Reordering stops clears via shaping points like Google Maps
    const reordered = await Navigation.reorderStops(0, 1);
    assert.equal(reordered, true);
    assert.equal(routeCalls.length, 2);
    assert.deepEqual(
        routeCalls[1].waypoints.map(w => ({ name: w.name, kind: w.kind })),
        [
            { name: 'Playground', kind: 'stop' },
            { name: 'Bakery', kind: 'stop' },
        ]
    );

    // 3. Removing next stop preserves the remaining stop
    const removed = await Navigation.removeStop(Navigation.state.waypoints[0].id);
    assert.equal(removed, true);
    assert.equal(routeCalls.length, 3);
    assert.deepEqual(
        routeCalls[2].waypoints.map(w => ({ name: w.name, kind: w.kind })),
        [{ name: 'Bakery', kind: 'stop' }]
    );

    Navigation.stop(mapInstance);
});

function createRouteDragSandbox() {
    const hoverStart = appSource.indexOf('function clearHoverFeedback()');
    const hoverEnd = appSource.indexOf('function showBikeRouteInspectPopup(', hoverStart);
    assert.ok(hoverStart > 0 && hoverEnd > hoverStart, 'Hover/drag-handle helpers should exist in app.js');

    const dragStart = appSource.indexOf('// --- Live Throttled Drag Rerouting');
    const dragEnd = appSource.indexOf('// --- Pointer Drag-to-Reorder', dragStart);
    assert.ok(dragStart > 0 && dragEnd > dragStart, 'Live drag rerouting block should exist in app.js');

    const windowListeners = new Map();
    const addedStops = [];
    const overlayUpdates = [];
    const redrawnSegments = [];
    let dragPanEnabled = true;

    const canvasEl = {
        style: { cursor: '' },
        getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 600 }),
    };

    const routeFeature = {
        type: 'Feature',
        geometry: {
            type: 'LineString',
            coordinates: [[-105.28, 40.015], [-105.26, 40.015]],
        },
        properties: {
            featureId: 'seg-0',
            leg_index: 0,
            color: '#64ffda',
            name: 'Boulder Creek Path',
            tooltipHtml: '<strong>Boulder Creek Path</strong>',
        },
    };

    const mapMock = {
        isStyleLoaded: () => true,
        getCanvas: () => canvasEl,
        getLayer: (id) => id === 'active-route-segments-layer' || id === 'active-route-crossings-layer',
        getLayoutProperty: () => 'visible',
        queryRenderedFeatures: (box, { layers } = {}) => {
            if (Array.isArray(layers) && layers.includes('active-route-segments-layer')) {
                const cx = (box[0][0] + box[1][0]) / 2;
                const cy = (box[0][1] + box[1][1]) / 2;
                if (cx >= 100 && cx <= 300 && Math.abs(cy - 200) <= 12) {
                    return [routeFeature];
                }
            }
            return [];
        },
        project: ([lng, lat]) => ({
            x: 100 + ((lng + 105.28) / 0.02) * 200,
            y: 200 - (lat - 40.015) * 10000,
        }),
        unproject: ([x, y]) => ({
            lng: -105.28 + ((x - 100) / 200) * 0.02,
            lat: 40.015 - (y - 200) / 10000,
        }),
        dragPan: {
            disable: () => { dragPanEnabled = false; },
            enable: () => { dragPanEnabled = true; },
            isEnabled: () => dragPanEnabled,
        },
    };

    const markersCreated = [];
    const popupsCreated = [];

    const sandbox = {
        map: mapMock,
        maplibregl: {
            Marker: class {
                constructor({ element }) {
                    this._el = element;
                    this._lngLat = null;
                    this.removed = false;
                    markersCreated.push(this);
                }
                setLngLat(ll) { this._lngLat = ll; return this; }
                addTo() { return this; }
                remove() { this.removed = true; }
                getElement() { return this._el; }
            },
            Popup: class {
                constructor(opts) {
                    this.opts = opts;
                    this.removed = false;
                    popupsCreated.push(this);
                }
                setLngLat() { return this; }
                setHTML() { return this; }
                addTo() { return this; }
                remove() { this.removed = true; }
            },
        },
        EMPTY_FEATURE_COLLECTION: { type: 'FeatureCollection', features: [] },
        OFFICIAL_BIKE_ROUTE_LAYER_IDS: [],
        MAX_ROUTE_WAYPOINTS: 25,
        API_BASE: '',
        analyticsSessionId: 'test-session',
        activeRegionId: 'boulder',
        activeSharedWeightsOverride: null,
        activeSharedOffsetsOverride: null,
        activeOfficialRouteType: null,
        isSharedRouteViewerActive: false,
        mapNonPlanMode: false,
        inspectModeActive: false,
        homeSelectionActive: false,
        routeSelectionTarget: null,
        startMarker: { lat: 40.015, lng: -105.28 },
        endMarker: { lat: 40.015, lng: -105.26 },
        activeHoverPopup: null,
        hoveredRouteFeatureId: null,
        routeDragHandleMarker: null,
        hoveredRouteDragContext: null,
        routeLineDragState: null,
        suppressNextMapClickUntil: 0,
        liveDragAbortController: null,
        liveDragThrottleTimer: null,
        lastLiveDragRequestAt: 0,
        getInteractiveQueryLayers: (ids) => ids.filter(id => mapMock.getLayer(id)),
        getActiveWaypointObjects: () => [],
        getActiveCanonicalWaypoints: () => [],
        getMarkerLatLng: (m) => m,
        getWeightsFromSliders: () => ({}),
        getRouteOffsetsFromEditor: () => ({}),
        escapeHtml: (s) => String(s),
        formatBikeRouteTooltipHtml: () => '',
        updateDynamicOverlaySource: (key, sourceId, data) => {
            overlayUpdates.push({ key, sourceId, data });
        },
        activeLegIndexToWaypointInsertIndex: (legIndex) => legIndex,
        addStopAtCoordinate: (ll, opts) => {
            addedStops.push({ ll, opts });
        },
        drawRoute: (segments) => {
            redrawnSegments.push(segments);
        },
        document: {
            getElementById: () => null,
            createElement: () => {
                const el = makeElement();
                el.setAttribute = () => {};
                return el;
            },
        },
        window: {
            lastRouteSegments: [{ leg_index: 0, coords: [[40.015, -105.28], [40.015, -105.26]] }],
            addEventListener: (ev, fn) => {
                if (!windowListeners.has(ev)) windowListeners.set(ev, new Set());
                windowListeners.get(ev).add(fn);
            },
            removeEventListener: (ev, fn) => {
                windowListeners.get(ev)?.delete(fn);
            },
        },
        fetch: async () => ({ ok: true, json: async () => ({ segments: [] }) }),
        AbortController,
        setTimeout,
        clearTimeout,
        Date,
        Math,
        Number,
        Array,
        console: { log() {}, warn() {}, error() {} },
    };

    const code = `${appSource.slice(hoverStart, hoverEnd)}\n${appSource.slice(dragStart, dragEnd)}`;
    vm.runInNewContext(code, sandbox);
    return {
        sandbox,
        canvasEl,
        windowListeners,
        addedStops,
        overlayUpdates,
        redrawnSegments,
        markersCreated,
        popupsCreated,
        isDragPanEnabled: () => dragPanEnabled,
    };
}

test('route-drag handle and hover tooltip styles never steal pointer events or lag transforms', () => {
    const handleRuleMatch = cssSource.match(/\.route-drag-handle-marker\s*\{[\s\S]*?\}/);
    assert.ok(handleRuleMatch, '.route-drag-handle-marker rule should exist');
    assert.match(handleRuleMatch[0], /pointer-events:\s*none;/);
    assert.doesNotMatch(handleRuleMatch[0], /transition:[^;]*transform/);

    const popupRuleMatch = cssSource.match(/\.map-hover-tooltip-popup[\s\S]*?\{[\s\S]*?\}/);
    assert.ok(popupRuleMatch, '.map-hover-tooltip-popup rule should exist');
    assert.match(popupRuleMatch[0], /\.map-hover-tooltip-popup\s+\.maplibregl-popup-content/);
    assert.match(popupRuleMatch[0], /pointer-events:\s*none;/);

    assert.match(appSource, /map\.on\("mousedown",\s*onRouteLineMapMouseDown\)/);
});

test('route-line mouse drag blocks map dragPan, previews, and commits a via waypoint on mouseup', () => {
    const {
        sandbox,
        canvasEl,
        windowListeners,
        addedStops,
        overlayUpdates,
        markersCreated,
        popupsCreated,
        isDragPanEnabled,
    } = createRouteDragSandbox();

    // 1. Hovering the route segment shows the handle, grab cursor, and non-interactive tooltip
    sandbox.handleMapMouseMove({
        point: { x: 200, y: 200 },
        lngLat: { lng: -105.27, lat: 40.015 },
        originalEvent: { target: canvasEl },
    });
    assert.equal(canvasEl.style.cursor, 'grab');
    assert.equal(markersCreated.length, 1);
    assert.equal(popupsCreated[0].opts.className, 'map-hover-tooltip-popup');

    // 2. Left mousedown on the route segment prevents MapLibre map dragPan and enters drag state
    let mapPrevented = false;
    let domPrevented = false;
    sandbox.onRouteLineMapMouseDown({
        point: { x: 200, y: 200 },
        lngLat: { lng: -105.27, lat: 40.015 },
        preventDefault: () => { mapPrevented = true; },
        originalEvent: {
            button: 0,
            clientX: 200,
            clientY: 200,
            target: canvasEl,
            preventDefault: () => { domPrevented = true; },
        },
    });
    assert.equal(mapPrevented, true, 'must call e.preventDefault() so MapLibre DragPanHandler does not pan');
    assert.equal(domPrevented, true);
    assert.equal(isDragPanEnabled(), false, 'dragPan must be disabled during route-line drag');
    assert.equal(canvasEl.style.cursor, 'grabbing');

    // 3. Dragging updates handle position and dashed preview overlay
    for (const fn of [...(windowListeners.get('mousemove') || [])]) {
        fn({ clientX: 200, clientY: 160, buttons: 1, isTrusted: true });
    }
    const previewUpdate = overlayUpdates.find(u => u.key === 'routeDragPreview' && u.data.features.length === 1);
    assert.ok(previewUpdate, 'should publish instant dashed route-drag-preview line');
    assert.ok(Math.abs(markersCreated[0]._lngLat[1] - 40.019) < 1e-6);

    // 4. Mouseup re-enables dragPan, suppresses stray map click, and commits via waypoint
    for (const fn of [...(windowListeners.get('mouseup') || [])]) {
        fn({});
    }
    assert.equal(isDragPanEnabled(), true, 'dragPan must be re-enabled after mouseup');
    assert.equal(addedStops.length, 1);
    assert.equal(addedStops[0].opts.kind, 'via');
    assert.equal(addedStops[0].opts.insertIndex, 0);
    assert.ok(Math.abs(addedStops[0].ll.lat - 40.019) < 1e-6);
    assert.ok(sandbox.suppressNextMapClickUntil > Date.now() - 100);
});

test('route-line drag Escape cancels cleanly and restores dragPan and original segments', () => {
    const {
        sandbox,
        canvasEl,
        windowListeners,
        addedStops,
        redrawnSegments,
        isDragPanEnabled,
    } = createRouteDragSandbox();

    sandbox.onRouteLineMapMouseDown({
        point: { x: 200, y: 200 },
        lngLat: { lng: -105.27, lat: 40.015 },
        preventDefault: () => {},
        originalEvent: {
            button: 0,
            clientX: 200,
            clientY: 200,
            target: canvasEl,
            preventDefault: () => {},
        },
    });
    assert.equal(isDragPanEnabled(), false);

    for (const fn of [...(windowListeners.get('mousemove') || [])]) {
        fn({ clientX: 220, clientY: 160, buttons: 1, isTrusted: true });
    }
    for (const fn of [...(windowListeners.get('keydown') || [])]) {
        fn({ key: 'Escape' });
    }

    assert.equal(isDragPanEnabled(), true);
    assert.equal(addedStops.length, 0);
    assert.equal(redrawnSegments.length, 1);
});

test('projectLngLatOntoLineCoords handles MultiLineString tile-clipped geometries without NaN', () => {
    const { sandbox } = createRouteDragSandbox();
    const projected = sandbox.projectLngLatOntoLineCoords(
        { lng: -105.265, lat: 40.016 },
        {
            type: 'MultiLineString',
            coordinates: [
                [[-105.28, 40.015], [-105.27, 40.015]],
                [[-105.27, 40.015], [-105.26, 40.015]],
            ],
        }
    );
    assert.ok(Number.isFinite(projected.lng) && Number.isFinite(projected.lat));
    assert.ok(Math.abs(projected.lng - (-105.265)) < 1e-6);
    assert.ok(Math.abs(projected.lat - 40.015) < 1e-6);
});
