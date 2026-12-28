import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const navSource = readFileSync(new URL('../frontend/navigation.js', import.meta.url), 'utf8');
const htmlSource = readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');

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
