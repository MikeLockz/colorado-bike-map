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

test('mock-permissions.js passes through navigator.permissions.query in default mode', async () => {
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
        window: {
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

test('requestBrowserPosition retries with enableHighAccuracy: false on timeout or unavailable', async () => {
    const start = appSource.indexOf('function isGeolocationPermissionDenied(error)');
    const end = appSource.indexOf('// Automatically locate the user in the background', start);
    assert.ok(start > 0 && end > start, 'Expected geolocation helper block in frontend/app.js');

    const calls = [];
    const storage = makeStorage({ geolocation_denied: 'true' });
    const sandbox = {
        localStorage: storage,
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

    const pos = await new Promise((resolve, reject) => {
        sandbox.requestBrowserPosition(resolve, reject);
    });
    assert.equal(calls.length, 2);
    assert.equal(calls[0].enableHighAccuracy, true);
    assert.equal(calls[1].enableHighAccuracy, false);
    assert.equal(pos.coords.latitude, 40.015);

    // checkExistingPermission syncs granted state and clears stale geolocation_denied
    const shouldShow = await sandbox.checkExistingPermission();
    assert.equal(shouldShow, false);
    assert.equal(storage.getItem('geolocation_granted'), 'true');
    assert.equal(storage.getItem('geolocation_denied'), null);

    // When browser permission returns to 'prompt', stale localStorage flags are cleared and modal is shown
    sandbox.navigator.permissions.query = async () => ({ state: 'prompt' });
    const shouldShowPrompt = await sandbox.checkExistingPermission();
    assert.equal(shouldShowPrompt, true);
    assert.equal(storage.getItem('geolocation_granted'), null);
    assert.equal(storage.getItem('geolocation_denied'), null);
});

test('requestBrowserPosition does NOT retry on PERMISSION_DENIED', async () => {
    const start = appSource.indexOf('function isGeolocationPermissionDenied(error)');
    const end = appSource.indexOf('// Automatically locate the user in the background', start);

    const calls = [];
    const sandbox = {
        localStorage: makeStorage(),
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
