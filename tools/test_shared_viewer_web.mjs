import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const indexHtml = readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
const styleCss = readFileSync(new URL('../frontend/style.css', import.meta.url), 'utf8');
const appSource = readFileSync(new URL('../frontend/app.js', import.meta.url), 'utf8');
const navSource = readFileSync(new URL('../frontend/navigation.js', import.meta.url), 'utf8');

function makeClassList(initial = []) {
    const set = new Set(initial);
    return {
        add(...names) { names.forEach(n => set.add(n)); },
        remove(...names) { names.forEach(n => set.delete(n)); },
        contains(name) { return set.has(name); },
        toggle(name, force) {
            if (force === undefined) {
                if (set.has(name)) { set.delete(name); return false; }
                set.add(name); return true;
            }
            if (force) set.add(name);
            else set.delete(name);
            return Boolean(force);
        }
    };
}

function makeElement(id = '', initialClasses = []) {
    const listeners = new Map();
    const attrs = new Map();
    const el = {
        id,
        className: initialClasses.join(' '),
        classList: makeClassList(initialClasses),
        style: {},
        textContent: '',
        innerHTML: '',
        value: '',
        disabled: false,
        offsetHeight: 180,
        onclick: null,
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        dispatch(type) {
            if (type === 'click' && typeof el.onclick === 'function') el.onclick();
            for (const fn of listeners.get(type) || []) fn({ stopPropagation() {}, preventDefault() {} });
        },
        setAttribute(k, v) { attrs.set(k, String(v)); },
        getAttribute(k) { return attrs.get(k) ?? null; },
        querySelector() { return null; },
        appendChild() {},
        remove() {}
    };
    return el;
}

function makeStorage(initial = {}) {
    const map = new Map(Object.entries(initial));
    return {
        getItem: (k) => (map.has(k) ? map.get(k) : null),
        setItem: (k, v) => map.set(k, String(v)),
        removeItem: (k) => map.delete(k)
    };
}

const SAMPLE_SEGMENTS = [
    {
        name: 'Boulder Creek Path',
        type: 'separated_path',
        length: 800,
        coords: [[40.0150, -105.2700], [40.0150, -105.2600]]
    },
    {
        name: '13th Street',
        type: 'residential',
        length: 600,
        coords: [[40.0150, -105.2600], [40.0204, -105.2600]]
    }
];

function createNavHarness({ geolocation, isSecureContext = true, isSharedViewer = false } = {}) {
    const elements = new Map();
    const ids = [
        'nav-overlay', 'control-panel', 'panel-toggle',
        'nav-maneuver-icon', 'nav-maneuver-text', 'nav-maneuver-dist',
        'nav-permissions-panel', 'perm-status-gps', 'btn-fix-gps',
        'perm-status-compass', 'btn-fix-compass',
        'perm-status-wakelock', 'btn-fix-wakelock',
        'nav-fallback-bar', 'nav-fallback-reason', 'btn-nav-retry-gps',
        'btn-nav-gps-help', 'btn-nav-prev-step', 'btn-nav-next-step',
        'nav-fallback-step-counter', 'nav-remaining-dist', 'nav-eta',
        'nav-stops-drawer', 'nav-pick-map-banner', 'nav-next-stop-pill',
        'nav-stops-badge', 'nav-stops-list', 'nav-mute-btn'
    ];
    for (const id of ids) {
        const initial = ['nav-overlay', 'nav-permissions-panel', 'nav-fallback-bar', 'btn-nav-gps-help', 'nav-stops-drawer', 'nav-pick-map-banner'].includes(id)
            ? ['hidden']
            : [];
        elements.set(id, makeElement(id, initial));
    }

    const body = makeElement('body');
    const scheduled = [];
    const easeCalls = [];
    const markers = [];
    let settingsModalCalls = 0;

    const mapInstance = {
        getCenter: () => ({ lng: -105.27, lat: 40.015 }),
        getZoom: () => 14,
        getBearing: () => 0,
        getPitch: () => 0,
        easeTo(opts) { easeCalls.push(opts); }
    };

    class MockMarker {
        constructor() {
            this.lngLat = null;
            this.removed = false;
            markers.push(this);
        }
        setLngLat(ll) { this.lngLat = ll; return this; }
        setRotation() { return this; }
        addTo() { return this; }
        remove() { this.removed = true; }
    }

    const navigatorObj = {};
    if (geolocation !== undefined) {
        navigatorObj.geolocation = geolocation;
    }

    const storage = makeStorage();
    const windowObj = {
        location: { search: '' },
        isSecureContext,
        isSharedRouteViewerActive: () => isSharedViewer,
        showLocationSettingsModal: () => { settingsModalCalls += 1; },
        speechSynthesis: { speak() {}, cancel() {} },
        addEventListener() {},
        removeEventListener() {}
    };

    const documentObj = {
        body,
        getElementById: (id) => elements.get(id) || null,
        querySelector: () => null,
        createElement: () => makeElement()
    };

    const sandbox = {
        window: windowObj,
        document: documentObj,
        navigator: navigatorObj,
        localStorage: storage,
        URLSearchParams,
        Date,
        Math,
        console: { log() {}, warn() {}, error() {} },
        maplibregl: { Marker: MockMarker },
        SpeechSynthesisUtterance: class { constructor(text) { this.text = text; } },
        setTimeout(fn, ms) {
            const id = scheduled.length + 1;
            scheduled.push({ id, fn, ms, cleared: false });
            return id;
        },
        clearTimeout(id) {
            const item = scheduled.find(t => t.id === id);
            if (item) item.cleared = true;
        },
        fetch: async () => ({ ok: false })
    };

    vm.runInNewContext(`${navSource}\nthis.__Navigation = Navigation;`, sandbox);
    return {
        Navigation: sandbox.__Navigation,
        elements,
        body,
        mapInstance,
        easeCalls,
        markers,
        scheduled,
        getSettingsModalCalls: () => settingsModalCalls
    };
}

test('index.html and style.css include simplified shared-route viewer and nav fallback markup', () => {
    const requiredIds = [
        'shared-viewer-top-pill',
        'btn-shared-explore',
        'shared-route-loading-card',
        'btn-shared-toggle-details',
        'shared-route-quick-stats',
        'shared-route-stops-card',
        'shared-viewer-footer',
        'btn-shared-edit-route',
        'nav-fallback-bar',
        'nav-fallback-reason',
        'btn-nav-retry-gps',
        'btn-nav-gps-help',
        'btn-nav-prev-step',
        'btn-nav-next-step',
        'nav-fallback-step-counter'
    ];
    for (const id of requiredIds) {
        assert.ok(indexHtml.includes(`id="${id}"`), `Expected #${id} in frontend/index.html`);
    }
    assert.ok(
        indexHtml.includes('id="nav-permissions-panel" class="nav-permissions-panel hidden"'),
        'Permissions panel should start hidden for zero-friction navigation'
    );
    assert.ok(styleCss.includes('body.shared-route-viewer .app-tab-bar'), 'Shared viewer should hide app tabs');
    assert.ok(styleCss.includes('body.shared-route-viewer #route-info .info-grid'), 'Shared viewer should hide Weighted Cost grid');
    assert.ok(styleCss.includes('body.shared-route-viewer:not(.shared-viewer-expanded)'), 'Mobile shared viewer should collapse secondary details in peek state');
});

test('Navigation stays active in manual turn-by-turn fallback when geolocation is unsupported', () => {
    const h = createNavHarness({ geolocation: undefined, isSharedViewer: true });
    h.Navigation.start(SAMPLE_SEGMENTS, h.mapInstance, { destinationName: 'Pearl St' });

    assert.equal(h.Navigation.state.active, true);
    assert.equal(h.Navigation.state.manualFallback, true);
    assert.equal(h.Navigation.state.fallbackReason, 'unsupported');
    assert.equal(h.elements.get('nav-fallback-bar').classList.contains('hidden'), false);
    assert.equal(h.elements.get('btn-nav-retry-gps').classList.contains('hidden'), true);
    assert.equal(h.elements.get('btn-nav-gps-help').classList.contains('hidden'), true);
    assert.equal(h.elements.get('nav-maneuver-text').textContent, 'Head onto Boulder Creek Path');
    assert.equal(h.elements.get('nav-fallback-step-counter').textContent, '1 / 3');
    assert.equal(h.elements.get('nav-remaining-dist').textContent, '0.9 mi');

    // Step forward through turns cleanly
    h.elements.get('btn-nav-next-step').dispatch('click');
    assert.equal(h.Navigation.state.currentManeuverIdx, 1);
    assert.equal(h.elements.get('nav-fallback-step-counter').textContent, '2 / 3');
    assert.ok(h.elements.get('nav-maneuver-text').textContent.includes('13th Street'));
    assert.equal(h.elements.get('nav-remaining-dist').textContent, '0.4 mi');

    // Exiting navigation while in shared viewer restores control panel cleanly (no hamburger trap)
    h.Navigation.stop(h.mapInstance);
    assert.equal(h.Navigation.state.active, false);
    assert.equal(h.elements.get('control-panel').classList.contains('collapsed'), false);
    assert.equal(h.elements.get('panel-toggle').classList.contains('hidden'), true);
});

test('Navigation enters non-blocking manual fallback on insecure context without aborting', () => {
    const h = createNavHarness({
        geolocation: { watchPosition() { return 1; }, clearWatch() {} },
        isSecureContext: false
    });
    h.Navigation.start(SAMPLE_SEGMENTS, h.mapInstance, { destinationName: 'Pearl St' });

    assert.equal(h.Navigation.state.active, true);
    assert.equal(h.Navigation.state.manualFallback, true);
    assert.equal(h.Navigation.state.fallbackReason, 'insecure');
    assert.equal(h.elements.get('nav-fallback-bar').classList.contains('hidden'), false);
    assert.equal(h.elements.get('btn-nav-retry-gps').classList.contains('hidden'), true);
});

test('Navigation enters manual fallback on permission denied and opens Help only on demand', () => {
    let watchErrCb = null;
    let clearedId = null;
    const h = createNavHarness({
        geolocation: {
            watchPosition(_ok, err) { watchErrCb = err; return 42; },
            clearWatch(id) { clearedId = id; }
        },
        isSecureContext: true
    });

    h.Navigation.start(SAMPLE_SEGMENTS, h.mapInstance, { destinationName: 'Pearl St' });
    assert.equal(h.Navigation.state.active, true);
    assert.equal(h.Navigation.state.manualFallback, false);

    // Simulate PERMISSION_DENIED
    watchErrCb({ code: 1, message: 'User denied Geolocation' });
    assert.equal(h.Navigation.state.active, true, 'Navigation must stay open instead of aborting');
    assert.equal(h.Navigation.state.manualFallback, true);
    assert.equal(h.Navigation.state.fallbackReason, 'denied');
    assert.equal(clearedId, 42);
    assert.equal(h.getSettingsModalCalls(), 0, 'Must not hijack screen with settings modal automatically');
    assert.equal(h.elements.get('btn-nav-retry-gps').classList.contains('hidden'), false);
    assert.equal(h.elements.get('btn-nav-gps-help').classList.contains('hidden'), false);

    // User clicks Help explicitly -> opens location settings modal
    h.elements.get('btn-nav-gps-help').dispatch('click');
    assert.equal(h.getSettingsModalCalls(), 1);
});

test('Navigation falls back gracefully after slow GPS lock and seamlessly recovers when GPS arrives', () => {
    let watchSuccessCb = null;
    const h = createNavHarness({
        geolocation: {
            watchPosition(ok) { watchSuccessCb = ok; return 7; },
            clearWatch() {}
        },
        isSecureContext: true
    });

    h.Navigation.start(SAMPLE_SEGMENTS, h.mapInstance, { destinationName: 'Pearl St' });
    assert.equal(h.Navigation.state.manualFallback, false);

    // Fire the 6000ms initial-lock grace timer
    const graceTimer = h.scheduled.find(t => t.ms === 6000 && !t.cleared);
    assert.ok(graceTimer, 'Expected initial GPS lock grace timer');
    graceTimer.fn();

    assert.equal(h.Navigation.state.manualFallback, true);
    assert.equal(h.Navigation.state.fallbackReason, 'timeout');
    assert.equal(h.elements.get('nav-fallback-bar').classList.contains('hidden'), false);

    // Later GPS lock arrives -> exits manual fallback seamlessly, resets maneuver cursor, and starts logging lazily
    h.Navigation.stepManeuver(1);
    assert.equal(h.Navigation.state.currentManeuverIdx, 1);
    assert.equal(h.Navigation.state.routeId, null, 'No empty route record should be created before first GPS fix');

    watchSuccessCb({
        coords: { latitude: 40.015, longitude: -105.268, accuracy: 8, speed: 4.5 },
        timestamp: Date.now()
    });

    assert.equal(h.Navigation.state.manualFallback, false);
    assert.equal(h.elements.get('nav-fallback-bar').classList.contains('hidden'), true);
    assert.ok(h.Navigation.state.position !== null);
    assert.equal(h.Navigation.state.currentManeuverIdx, 0, 'Maneuver cursor resets on GPS recovery so earlier turns are not skipped');
    assert.ok(h.Navigation.state.routeId !== null, 'Route logging starts lazily on first real GPS fix');
});

test('Stale GPS error from an earlier watch cannot cancel a newer retryGps attempt', () => {
    const watchErrorCbs = [];
    const h = createNavHarness({
        geolocation: {
            watchPosition(_ok, err) {
                watchErrorCbs.push(err);
                return watchErrorCbs.length;
            },
            getCurrentPosition() {},
            clearWatch() {}
        },
        isSecureContext: true
    });

    h.Navigation.start(SAMPLE_SEGMENTS, h.mapInstance, { destinationName: 'Pearl St' });
    assert.equal(watchErrorCbs.length, 1);

    // Retry GPS -> bumps gpsAttemptToken and registers watch #2
    h.Navigation.retryGps();
    assert.equal(watchErrorCbs.length, 2);

    // Stale PERMISSION_DENIED firing from watch #1 must be ignored
    watchErrorCbs[0]({ code: 1, message: 'Stale denied error' });
    assert.equal(h.Navigation.state.manualFallback, false);
    assert.equal(h.Navigation.state.watchId, 2);
});

test('openShareRouteModal does not rebind shared-viewer click listeners', () => {
    const modalStart = appSource.indexOf('async function openShareRouteModal(');
    const modalEnd = appSource.indexOf('function initShareRouteControls()', modalStart);
    assert.ok(modalStart > 0 && modalEnd > modalStart);
    const modalBody = appSource.slice(modalStart, modalEnd);
    assert.equal(modalBody.includes('btn-shared-toggle-details'), false);
    assert.equal(modalBody.includes('btn-shared-edit-route'), false);
    assert.equal(modalBody.includes('btn-shared-explore'), false);
});

test('Shared route viewer helpers toggle read-only markers and compact stats cleanly', () => {
    const start = appSource.indexOf('function clearSharedRouteViewState()');
    const end = appSource.indexOf('function hasSharedRouteQueryParams()', start);
    assert.ok(start > 0 && end > start, 'Expected shared route viewer helper block in frontend/app.js');

    const elements = new Map();
    const ids = [
        'shared-route-banner', 'control-panel', 'panel-toggle',
        'shared-viewer-top-pill', 'shared-route-loading-card', 'route-info',
        'btn-shared-toggle-details', 'shared-viewer-footer',
        'shared-route-quick-stats', 'shared-info-time', 'shared-info-distance',
        'shared-info-elev-sep', 'shared-info-ascent', 'shared-route-stops-card',
        'turn-by-turn-container', 'route-legend-box', 'sec-plan',
        'route-start-input', 'route-end-input'
    ];
    for (const id of ids) elements.set(id, makeElement(id));
    elements.get('route-start-input').value = 'Valmont Bike Park';
    elements.get('route-end-input').value = 'Pearl St';

    let startDraggable = true;
    let endDraggable = true;
    let switchedSection = null;
    const body = makeElement('body');

    const sandbox = {
        isViewingSharedRoute: true,
        isSharedRouteViewerActive: false,
        activeSharedWeightsOverride: null,
        activeSharedOffsetsOverride: null,
        activeOfficialRouteType: null,
        activeRouteBoundsPoints: [],
        startMarker: { setDraggable(v) { startDraggable = v; } },
        endMarker: { setDraggable(v) { endDraggable = v; } },
        waypointMarkers: [],
        map: { resize() {} },
        window: { innerWidth: 390 },
        document: {
            body,
            getElementById: (id) => elements.get(id) || null
        },
        setTimeout() {},
        escapeHtml: (s) => String(s),
        getActiveWaypointObjects: () => [],
        hideMapContextMenu() {},
        hideRouteDragHandle() {},
        switchAppSection(sec) { switchedSection = sec; },
        setControlPanelCollapsed() {},
        fitMapToLatLngs() {},
        getFitBoundsOptions: () => ({})
    };

    vm.runInNewContext(appSource.slice(start, end), sandbox);

    // Enter viewer mode
    sandbox.enterSharedRouteViewerMode({ loading: true });
    assert.equal(sandbox.isSharedRouteViewerActive, true);
    assert.equal(body.classList.contains('shared-route-viewer'), true);
    assert.equal(startDraggable, false);
    assert.equal(endDraggable, false);
    assert.equal(elements.get('shared-route-loading-card').classList.contains('hidden'), false);
    assert.equal(elements.get('shared-viewer-top-pill').classList.contains('hidden'), false);

    // Render compact stats & stops
    sandbox.renderSharedRouteQuickStats(4828, 43.3);
    assert.equal(elements.get('shared-route-quick-stats').classList.contains('hidden'), false);
    assert.equal(elements.get('shared-info-time').textContent, '18 min');
    assert.equal(elements.get('shared-info-distance').textContent, '3.0 mi');
    assert.equal(elements.get('shared-info-ascent').textContent, '↑ 142 ft');

    sandbox.renderSharedRouteStopsCard();
    assert.equal(elements.get('shared-route-stops-card').classList.contains('hidden'), false);
    assert.ok(elements.get('shared-route-stops-card').innerHTML.includes('Valmont Bike Park'));
    assert.ok(elements.get('shared-route-stops-card').innerHTML.includes('Pearl St'));

    // Exit viewer mode -> restores editable markers & opens Plan
    sandbox.exitSharedRouteViewerMode({ openPlanner: true });
    assert.equal(sandbox.isSharedRouteViewerActive, false);
    assert.equal(body.classList.contains('shared-route-viewer'), false);
    assert.equal(startDraggable, true);
    assert.equal(endDraggable, true);
    assert.equal(switchedSection, 'plan');
});

test('applySharedRoutePayload exits viewer on route failure and respects user Explore during load', async () => {
    const fnStart = appSource.indexOf('async function applySharedRoutePayload(');
    const fnEnd = appSource.indexOf('async function loadIncomingSharedRouteFromUrl()', fnStart);
    assert.ok(fnStart > 0 && fnEnd > fnStart);

    const makeSandbox = (loadPresetImpl) => {
        const calls = { enter: [], exit: [], autoRegion: [] };
        const sandbox = {
            unifiedRoutingEnabled: true,
            regionsConfig: {},
            activeRegionId: 'front_range',
            activeSavedRouteId: null,
            activeOfficialRouteType: null,
            isViewingSharedRoute: false,
            isSharedRouteViewerActive: false,
            activeSharedWeightsOverride: null,
            activeSharedOffsetsOverride: null,
            lastRouteLengthMeters: 3000,
            lastRouteElevationGainMeters: 50,
            activeRouteBoundsPoints: [],
            map: {},
            document: { querySelectorAll: () => [] },
            syncAutoRegion(opts) {
                calls.autoRegion.push(opts);
            },
            switchAppSection() {},
            enterSharedRouteViewerMode(opts) {
                sandbox.isSharedRouteViewerActive = true;
                calls.enter.push(opts);
            },
            exitSharedRouteViewerMode(opts) {
                sandbox.isSharedRouteViewerActive = false;
                calls.exit.push(opts);
            },
            setSharedRouteBannerVisible() {},
            renderSharedRouteStopsCard() {},
            renderSharedRouteQuickStats() {},
            updateSaveRouteButtonState() {},
            fitMapToLatLngs() {},
            getFitBoundsOptions: () => ({}),
            setTimeout() {},
            loadPresetRoute: loadPresetImpl
        };
        vm.runInNewContext(appSource.slice(fnStart, fnEnd), sandbox);
        return { sandbox, calls };
    };

    const routePayload = { start_lat: 40.01, start_lon: -105.27, end_lat: 40.02, end_lon: -105.26, name: 'Test' };

    // Case 1: route calculation fails -> exits viewer cleanly instead of showing blank card
    const failed = makeSandbox(async () => false);
    await failed.sandbox.applySharedRoutePayload(routePayload);
    assert.equal(failed.sandbox.isSharedRouteViewerActive, false);
    assert.equal(failed.calls.exit.length, 1);

    // Case 2: user taps Explore while loadPresetRoute is awaiting -> does not trap back in viewer mode
    let exitDuringLoad = null;
    const escaped = makeSandbox(async () => {
        exitDuringLoad();
        return true;
    });
    exitDuringLoad = () => escaped.sandbox.exitSharedRouteViewerMode({ openPlanner: true });
    await escaped.sandbox.applySharedRoutePayload(routePayload);
    assert.equal(escaped.sandbox.isSharedRouteViewerActive, false);
    assert.equal(escaped.calls.enter.length, 1);
    assert.equal(escaped.calls.enter[0].loading, true);
});

test('floating light/dark and locate buttons are buried in Settings → Map Layers instead of cluttering map canvas', () => {
    assert.equal(indexHtml.includes('id="btn-toggle-map-theme"'), false, 'Floating theme toggle should be removed from map canvas');
    assert.equal(indexHtml.includes('class="map-floating-btn"'), false, 'No floating Locate button should clutter the map canvas');
    assert.ok(indexHtml.includes('data-map-theme="daylight"'), 'Daylight switcher should remain in Settings → Map Layers');
    assert.ok(indexHtml.includes('id="btn-locate-map" class="btn btn-secondary map-locate-menu-btn"'), 'Locate button should live inside Settings → Map Layers');
    assert.ok(
        appSource.includes('preserveCamera: Boolean(initialUrlMapView || hasIncomingSharedRoute)'),
        'Initial region switch must preserve camera for incoming shared routes to prevent zoom stutter'
    );
    assert.ok(
        appSource.includes('skipFitBounds: true'),
        'Shared route load should defer camera framing until route card height is settled'
    );
});

test('getFitBoundsOptions provides pin-safe margins on mobile and desktop', () => {
    const fnStart = appSource.indexOf('function getFitBoundsOptions()');
    const fnEnd = appSource.indexOf('// ====================================', fnStart);
    assert.ok(fnStart > 0 && fnEnd > fnStart);

    const makeFitSandbox = ({ innerWidth, innerHeight, isShared, collapsed, offsetHeight = 190 }) => {
        const panel = makeElement('control-panel', collapsed ? ['collapsed'] : []);
        panel.offsetHeight = offsetHeight;
        const sandbox = {
            isSharedRouteViewerActive: isShared,
            window: { innerWidth, innerHeight },
            document: { getElementById: (id) => (id === 'control-panel' ? panel : null) }
        };
        vm.runInNewContext(appSource.slice(fnStart, fnEnd), sandbox);
        return sandbox.getFitBoundsOptions();
    };

    const mobileShared = makeFitSandbox({ innerWidth: 390, innerHeight: 844, isShared: true, collapsed: false, offsetHeight: 195 });
    assert.ok(mobileShared.padding.left >= 48 && mobileShared.padding.right >= 48, 'Mobile shared view needs horizontal pin margins');
    assert.ok(mobileShared.padding.top >= 96, 'Mobile shared view needs top margin clear of pill + pin height');
    assert.ok(mobileShared.padding.bottom >= 230, 'Mobile shared view needs bottom margin above peek card');

    const mobileCollapsed = makeFitSandbox({ innerWidth: 390, innerHeight: 844, isShared: false, collapsed: true });
    assert.ok(mobileCollapsed.padding.left >= 48 && mobileCollapsed.padding.right >= 48);
    assert.ok(mobileCollapsed.padding.bottom >= 112, 'Collapsed mobile view must clear bottom header bar');

    const desktopShared = makeFitSandbox({ innerWidth: 1280, innerHeight: 800, isShared: true, collapsed: false });
    assert.ok(desktopShared.padding.left >= 400 && desktopShared.padding.right >= 72);
});
