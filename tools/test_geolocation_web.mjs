import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const mockSource = readFileSync(new URL('../frontend/mock-permissions.js', import.meta.url), 'utf8');
const appSource = readFileSync(new URL('../frontend/app.js', import.meta.url), 'utf8');

function makeStorage(initial = {}) {
    const map = new Map(Object.entries(initial));
    return {
        getItem: (k) => (map.has(k) ? map.get(k) : null),
        setItem: (k, v) => map.set(k, String(v)),
        removeItem: (k) => map.delete(k),
    };
}

test('mock-permissions.js stays completely inert outside ?debug/?sim mode', async () => {
    const storage = makeStorage({ mock_geolocation_state: 'denied' });
    let nativeQueries = 0;
    let nativeGetCurrentCalls = 0;
    const nativeGeo = {
        getCurrentPosition(success) {
            nativeGetCurrentCalls += 1;
            success({ coords: { latitude: 40.015, longitude: -105.270 } });
        },
        watchPosition() { return 1; },
        clearWatch() {},
    };
    const nativeQuery = async (q) => {
        nativeQueries += 1;
        return { state: 'granted', name: q.name, onchange: null };
    };
    const navigatorObj = {
        geolocation: nativeGeo,
        permissions: { query: nativeQuery },
        wakeLock: {
            async request() { return { released: false, release: async () => {} }; },
        },
    };
    const sandbox = {
        navigator: navigatorObj,
        localStorage: storage,
        URLSearchParams,
        window: {
            location: { search: '' },
            addEventListener() {},
            removeEventListener() {},
        },
        console: { log() {}, warn() {}, error() {} },
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        Event: class {},
        DeviceOrientationEvent: {
            requestPermission: async () => 'native-prompt',
        },
    };
    vm.runInNewContext(mockSource, sandbox);

    // Native objects remain untouched even though localStorage has a stale mock_geolocation_state
    assert.equal(navigatorObj.geolocation, nativeGeo);
    assert.equal(navigatorObj.permissions.query, nativeQuery);

    const status = await navigatorObj.permissions.query({ name: 'geolocation' });
    assert.equal(status.state, 'granted');
    assert.equal(nativeQueries, 1);

    let gotPos = null;
    navigatorObj.geolocation.getCurrentPosition((p) => { gotPos = p; });
    assert.equal(nativeGetCurrentCalls, 1);
    assert.equal(gotPos.coords.latitude, 40.015);
});

test('mock-permissions.js passes through navigator.permissions.query in default mode when ?debug=1', async () => {
    const storage = makeStorage();
    let nativeQueries = 0;
    const navigatorObj = {
        geolocation: {
            getCurrentPosition() {},
            watchPosition() { return 1; },
            clearWatch() {},
        },
        permissions: {
            async query(q) {
                nativeQueries += 1;
                return { state: 'granted', name: q.name, onchange: null };
            },
        },
        wakeLock: {
            async request() { return { released: false, release: async () => {} }; },
        },
    };
    const sandbox = {
        navigator: navigatorObj,
        localStorage: storage,
        URLSearchParams,
        window: {
            location: { search: '?debug=1' },
            addEventListener() {},
            removeEventListener() {},
        },
        console: { log() {}, warn() {}, error() {} },
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        Event: class {},
        DeviceOrientationEvent: {
            requestPermission: async () => 'native-prompt',
        },
    };
    vm.runInNewContext(mockSource, sandbox);

    const status = await navigatorObj.permissions.query({ name: 'geolocation' });
    assert.equal(status.state, 'granted');
    assert.equal(nativeQueries, 1);

    const compass = await sandbox.DeviceOrientationEvent.requestPermission();
    assert.equal(compass, 'native-prompt');

    // Explicit mock override still works when set in debug settings
    storage.setItem('mock_geolocation_state', 'denied');
    const mockedStatus = await navigatorObj.permissions.query({ name: 'geolocation' });
    assert.equal(mockedStatus.state, 'denied');
    assert.equal(nativeQueries, 1);
});

test('requestBrowserPosition retries with enableHighAccuracy: false on timeout, unavailable, or silent stall', async () => {
    const start = appSource.indexOf('function isGeolocationPermissionDenied(error)');
    const end = appSource.indexOf('// Automatically locate the user in the background', start);
    assert.ok(start > 0 && end > start, 'Expected geolocation helper block in frontend/app.js');

    const calls = [];
    let visualsUpdated = 0;
    const storage = makeStorage({ geolocation_denied: 'true', mock_geolocation_state: 'denied' });
    const sandbox = {
        localStorage: storage,
        URLSearchParams,
        setTimeout,
        clearTimeout,
        Date,
        window: { location: { search: '' } },
        updateLocateButtonVisuals() { visualsUpdated += 1; },
        console: { warn() {} },
        navigator: {
            geolocation: {
                getCurrentPosition(success, error, opts) {
                    calls.push(opts);
                    if (opts.enableHighAccuracy) {
                        error({ code: 3, message: 'Timeout expired', PERMISSION_DENIED: 1, POSITION_UNAVAILABLE: 2, TIMEOUT: 3 });
                    } else {
                        success({ coords: { latitude: 40.015, longitude: -105.270 } });
                    }
                },
            },
            permissions: {
                async query() { return { state: 'granted' }; },
            },
        },
    };
    vm.runInNewContext(appSource.slice(start, end), sandbox);

    // Even with stale mock_geolocation_state='denied' in localStorage, normal URL ignores it and falls back cleanly
    const pos = await new Promise((resolve, reject) => {
        sandbox.requestBrowserPosition(resolve, reject);
    });
    assert.equal(calls.length, 2);
    assert.equal(calls[0].enableHighAccuracy, true);
    assert.equal(calls[1].enableHighAccuracy, false);
    assert.equal(pos.coords.latitude, 40.015);

    // checkExistingPermission syncs granted state, clears stale geolocation_denied, and updates visuals
    const shouldShow = await sandbox.checkExistingPermission();
    assert.equal(shouldShow, false);
    assert.equal(storage.getItem('geolocation_granted'), 'true');
    assert.equal(storage.getItem('geolocation_denied'), null);
    assert.ok(visualsUpdated >= 1);

    // When browser permission returns to 'prompt', stale localStorage flags are cleared and modal is shown
    sandbox.navigator.permissions.query = async () => ({ state: 'prompt' });
    const shouldShowPrompt = await sandbox.checkExistingPermission();
    assert.equal(shouldShowPrompt, true);
    assert.equal(storage.getItem('geolocation_granted'), null);
    assert.equal(storage.getItem('geolocation_denied'), null);
});

test('requestBrowserPosition recovers via stall guard when granted, and does NOT prematurely abort during prompt', async () => {
    const start = appSource.indexOf('function isGeolocationPermissionDenied(error)');
    const end = appSource.indexOf('// Automatically locate the user in the background', start);

    // Case 1: permission already granted -> watchdog arms and falls back cleanly on silent stall
    const calls = [];
    const scheduled = [];
    const sandbox = {
        localStorage: makeStorage({ geolocation_granted: 'true' }),
        URLSearchParams,
        Date,
        window: { location: { search: '' } },
        setTimeout(fn, ms) {
            const id = scheduled.length + 1;
            scheduled.push({ id, fn, ms, cleared: false });
            return id;
        },
        clearTimeout(id) {
            const entry = scheduled.find((item) => item.id === id);
            if (entry) entry.cleared = true;
        },
        console: { warn() {} },
        navigator: {
            permissions: {
                async query() { return { state: 'granted' }; },
            },
            geolocation: {
                getCurrentPosition(success, _error, opts) {
                    calls.push(opts);
                    if (!opts.enableHighAccuracy) {
                        success({ coords: { latitude: 40.02, longitude: -105.28, accuracy: 20 }, timestamp: Date.now() });
                    }
                    // High-accuracy intentionally hangs without calling success or error
                },
            },
        },
    };
    vm.runInNewContext(appSource.slice(start, end), sandbox);

    let resolvedPos = null;
    sandbox.requestBrowserPosition((pos) => { resolvedPos = pos; }, () => {}, { timeout: 500 });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].enableHighAccuracy, true);
    // Allow microtask for permissions.query to arm watchdog
    await Promise.resolve();
    assert.equal(scheduled.length, 1);
    assert.equal(scheduled[0].ms, 3000);

    // Trigger stall guard timer -> triggers low-accuracy fallback
    scheduled[0].fn();
    assert.equal(calls.length, 2);
    assert.equal(calls[1].enableHighAccuracy, false);
    assert.equal(resolvedPos.coords.latitude, 40.02);

    // Case 2: permission is 'prompt' -> watchdog does NOT arm prematurely while user decides
    const promptScheduled = [];
    const promptSandbox = {
        localStorage: makeStorage(),
        URLSearchParams,
        Date,
        window: { location: { search: '' } },
        setTimeout(fn, ms) {
            promptScheduled.push({ fn, ms });
            return promptScheduled.length;
        },
        clearTimeout() {},
        console: { warn() {} },
        navigator: {
            permissions: {
                async query() { return { state: 'prompt' }; },
            },
            geolocation: {
                getCurrentPosition() {},
            },
        },
    };
    vm.runInNewContext(appSource.slice(start, end), promptSandbox);
    promptSandbox.requestBrowserPosition(() => {}, () => {}, { timeout: 500 });
    await Promise.resolve();
    assert.equal(promptScheduled.length, 0);
});

test('requestBrowserPosition does NOT retry on PERMISSION_DENIED', async () => {
    const start = appSource.indexOf('function isGeolocationPermissionDenied(error)');
    const end = appSource.indexOf('// Automatically locate the user in the background', start);

    const calls = [];
    const sandbox = {
        localStorage: makeStorage(),
        URLSearchParams,
        setTimeout,
        clearTimeout,
        Date,
        window: { location: { search: '' } },
        console: { warn() {} },
        navigator: {
            geolocation: {
                getCurrentPosition(_success, error, opts) {
                    calls.push(opts);
                    error({ code: 1, message: 'User denied Geolocation', PERMISSION_DENIED: 1, POSITION_UNAVAILABLE: 2, TIMEOUT: 3 });
                },
            },
        },
    };
    vm.runInNewContext(appSource.slice(start, end), sandbox);

    const err = await new Promise((resolve) => {
        sandbox.requestBrowserPosition(() => {}, resolve);
    });
    assert.equal(calls.length, 1);
    assert.equal(err.code, 1);
});

test('getCurrentStartCoords only opens location settings modal on PERMISSION_DENIED', async () => {
    const helperStart = appSource.indexOf('function isGeolocationPermissionDenied(error)');
    const helperEnd = appSource.indexOf('// Automatically locate the user in the background', helperStart);
    const fnStart = appSource.indexOf('async function getCurrentStartCoords()');
    const fnEnd = appSource.indexOf('function setHomeAsRoutePoint(target)', fnStart);
    assert.ok(fnStart > 0 && fnEnd > fnStart, 'Expected getCurrentStartCoords in frontend/app.js');

    let modalCalls = 0;
    const toasts = [];
    let nextErr = { code: 3, message: 'Timeout expired', PERMISSION_DENIED: 1, POSITION_UNAVAILABLE: 2, TIMEOUT: 3 };
    const sandbox = {
        localStorage: makeStorage(),
        URLSearchParams,
        setTimeout,
        clearTimeout,
        Date,
        window: { location: { search: '' } },
        console: { warn() {} },
        showToast(msg) { toasts.push(msg); },
        showLocationSettingsModal() { modalCalls += 1; },
        getCurrentPositionCoords: async () => { throw nextErr; },
        getRegionForCoords: () => null,
        activeRegionId: 'boulder',
        switchRegion() {},
    };
    vm.runInNewContext(appSource.slice(helperStart, helperEnd) + '\n' + appSource.slice(fnStart, fnEnd), sandbox);

    // Timeout should NOT open the blocked-permissions modal
    await sandbox.getCurrentStartCoords();
    assert.equal(modalCalls, 0);
    assert.match(toasts[0], /timed out/i);

    // Permission denied SHOULD open the modal
    nextErr = { code: 1, message: 'User denied Geolocation', PERMISSION_DENIED: 1, POSITION_UNAVAILABLE: 2, TIMEOUT: 3 };
    await sandbox.getCurrentStartCoords();
    assert.equal(modalCalls, 1);
});
