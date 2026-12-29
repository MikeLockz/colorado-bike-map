import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const navSource = readFileSync(new URL('../frontend/navigation.js', import.meta.url), 'utf8');
const htmlSource = readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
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

function createNavCameraHarness() {
    const elements = new Map();
    const getEl = (id) => {
        if (!elements.has(id)) elements.set(id, makeElement(id));
        return elements.get(id);
    };
    const recenterRow = getEl('nav-recenter-row');
    recenterRow.classList.add('hidden');
    const recenterBtn = getEl('btn-nav-recenter');
    recenterBtn.classList.add('hidden');

    const storage = new Map();
    const easeCalls = [];
    const mapListeners = new Map();
    let watchSuccess = null;
    const windowListeners = new Map();
    const markers = [];

    const mapInstance = {
        getCenter: () => ({ lng: -105.27, lat: 40.015 }),
        getZoom: () => 14,
        getBearing: () => 0,
        getPitch: () => 0,
        easeTo: (opts, eventData) => {
            easeCalls.push({ opts, eventData });
            // Simulate MapLibre emitting movestart with the provided eventData (no originalEvent)
            for (const fn of mapListeners.get('movestart') || []) {
                fn({ type: 'movestart', ...(eventData || {}) });
            }
        },
        on: (ev, fn) => {
            if (!mapListeners.has(ev)) mapListeners.set(ev, new Set());
            mapListeners.get(ev).add(fn);
        },
        off: (ev, fn) => {
            mapListeners.get(ev)?.delete(fn);
        },
        emit: (ev, payload) => {
            for (const fn of mapListeners.get(ev) || []) {
                fn(payload);
            }
        },
        listenerCount: (ev) => mapListeners.get(ev)?.size || 0,
    };

    class FakeMarker {
        constructor(options) {
            this.options = options;
            this.lngLat = null;
            this.rotation = 0;
            this.removed = false;
            markers.push(this);
        }
        setLngLat(ll) { this.lngLat = ll; return this; }
        setRotation(r) { this.rotation = r; return this; }
        addTo() { return this; }
        remove() { this.removed = true; }
    }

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
        DeviceOrientationEvent: function DeviceOrientationEvent() {},
        speechSynthesis: {
            cancel: () => {},
            speak: () => {},
        },
        addEventListener: (ev, fn) => {
            if (!windowListeners.has(ev)) windowListeners.set(ev, new Set());
            windowListeners.get(ev).add(fn);
        },
        removeEventListener: (ev, fn) => {
            windowListeners.get(ev)?.delete(fn);
        },
        emitWindow: (ev, payload) => {
            for (const fn of windowListeners.get(ev) || []) {
                fn(payload);
            }
        },
        drawRoute: () => {},
    };

    const sandbox = {
        window: windowObj,
        document: documentObj,
        maplibregl: { Marker: FakeMarker },
        DeviceOrientationEvent: windowObj.DeviceOrientationEvent,
        navigator: {
            geolocation: {
                watchPosition: (ok) => {
                    watchSuccess = ok;
                    return 1;
                },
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
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        console: { log() {}, warn() {}, error() {} },
        setTimeout: () => 1,
        clearTimeout: () => {},
        Date,
        Math,
    };

    vm.runInNewContext(`${navSource}\nthis.Navigation = Navigation;`, sandbox);
    return {
        Navigation: sandbox.Navigation,
        mapInstance,
        easeCalls,
        recenterRow,
        recenterBtn,
        getEl,
        markers,
        emitGps: (lat, lng, ts) => watchSuccess?.({
            coords: { latitude: lat, longitude: lng, accuracy: 5, speed: 4.5 },
            timestamp: ts,
        }),
        emitHeading: (deg) => windowObj.emitWindow('deviceorientation', { webkitCompassHeading: deg }),
    };
}

test('index.html and style.css include the active-navigation Re-center control', () => {
    assert.ok(htmlSource.includes('id="btn-nav-recenter"'));
    assert.ok(htmlSource.includes('Re-center'));
    assert.ok(cssSource.includes('.nav-recenter-btn'));
    assert.ok(cssSource.includes('.nav-recenter-row'));
});

test('active navigation pauses camera follow on user drag/zoom and resumes on Re-center click', () => {
    const { Navigation, mapInstance, easeCalls, recenterRow, recenterBtn, getEl, emitGps, emitHeading } = createNavCameraHarness();
    const segments = [
        { name: 'Boulder Creek Path', type: 'separated_path', length: 600, coords: [[40.015, -105.27], [40.019, -105.265]] },
    ];

    Navigation.start(segments, mapInstance, {
        destinationName: 'Central Park',
        destination: { lat: 40.019, lng: -105.265 },
    });

    // Starts in follow mode with Re-center (and its row wrapper) hidden and programmatic initial zoom
    assert.equal(Navigation.state.isFollowingCamera, true);
    assert.equal(recenterRow.classList.contains('hidden'), true);
    assert.equal(recenterBtn.classList.contains('hidden'), true);
    assert.equal(easeCalls.length, 1);
    assert.equal(easeCalls[0].eventData?.navProgrammatic, true);

    // Live GPS fix moves camera while following
    emitGps(40.0152, -105.2698, 1000);
    assert.equal(Navigation.state.isFollowingCamera, true);
    assert.equal(recenterRow.classList.contains('hidden'), true);
    assert.equal(recenterBtn.classList.contains('hidden'), true);
    assert.equal(easeCalls.length, 2);

    // User drags the map -> follow pauses immediately and Re-center pill & row appear
    mapInstance.emit('dragstart', { type: 'dragstart', originalEvent: { type: 'pointerdown' } });
    assert.equal(Navigation.state.isFollowingCamera, false);
    assert.equal(recenterRow.classList.contains('hidden'), false);
    assert.equal(recenterBtn.classList.contains('hidden'), false);

    // Further GPS ticks & compass rotations must NOT snap the camera back while user explores
    const callsBeforeExplore = easeCalls.length;
    emitGps(40.0160, -105.2690, 2000);
    emitHeading(135);
    assert.equal(easeCalls.length, callsBeforeExplore, 'camera should remain unlocked while exploring');
    assert.equal(Navigation.state.heading, 135, 'heading still tracks compass while unlocked');
    assert.ok(Navigation.state.position.lat > 40.0155, 'GPS position still updates while unlocked');

    // Entering map stop-pick hides Re-center & row, cancelling pick reveals them again while unlocked
    getEl('btn-nav-pick-on-map').click();
    assert.equal(recenterRow.classList.contains('hidden'), true);
    assert.equal(recenterBtn.classList.contains('hidden'), true);
    getEl('btn-nav-cancel-pick').click();
    assert.equal(recenterRow.classList.contains('hidden'), false);
    assert.equal(recenterBtn.classList.contains('hidden'), false);

    // Clicking Re-center smoothly snaps back to current location, zoom 16.5, and current heading
    recenterBtn.click();
    assert.equal(Navigation.state.isFollowingCamera, true);
    assert.equal(recenterRow.classList.contains('hidden'), true);
    assert.equal(recenterBtn.classList.contains('hidden'), true);
    assert.equal(easeCalls.length, callsBeforeExplore + 1);
    const recenterCall = easeCalls[easeCalls.length - 1];
    assert.equal(recenterCall.opts.zoom, 16.5);
    assert.equal(recenterCall.opts.bearing, 135);
    assert.equal(recenterCall.opts.pitch, 0);
    assert.equal(recenterCall.eventData?.navProgrammatic, true);

    // User-triggered easeTo (e.g., crossing-cluster "Zoom in" button with originalEvent) also unlocks camera
    mapInstance.easeTo({ center: [-105.268, 40.017], zoom: 17.5, duration: 450 }, { originalEvent: { type: 'click' } });
    assert.equal(Navigation.state.isFollowingCamera, false);
    assert.equal(recenterRow.classList.contains('hidden'), false);
    assert.equal(recenterBtn.classList.contains('hidden'), false);

    // Stopping navigation unbinds gesture listeners and resets follow/button/row state
    Navigation.stop(mapInstance);
    assert.equal(Navigation.state.isFollowingCamera, true);
    assert.equal(recenterRow.classList.contains('hidden'), true);
    assert.equal(recenterBtn.classList.contains('hidden'), true);
    assert.equal(mapInstance.listenerCount('movestart'), 0);
    assert.equal(mapInstance.listenerCount('dragstart'), 0);
    assert.equal(mapInstance.listenerCount('zoomstart'), 0);
    assert.equal(mapInstance.listenerCount('rotatestart'), 0);
});
