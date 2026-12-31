import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const appSource = fs.readFileSync(path.join(repoRoot, 'frontend/app.js'), 'utf8');

function createRegionSandbox(overrides = {}) {
    const startIdx = appSource.indexOf('// Multi-Region helper functions');
    const endIdx = appSource.indexOf('function switchRegion(', startIdx);
    assert.ok(startIdx > 0 && endIdx > startIdx, 'Region helper block should exist in app.js');

    const switched = [];
    const storageMap = new Map();
    const sandbox = {
        regionsConfig: {
            boulder: { name: 'Boulder', display_order: 0, bbox: [39.96, -105.30, 40.09, -105.18], center: [40.015, -105.24] },
            broomfield: { name: 'Broomfield', display_order: 1, bbox: [39.88, -105.17, 40.03, -104.98], center: [39.94, -105.075] },
            louisville_lafayette: { name: 'Louisville & Lafayette', display_order: 2, bbox: [39.96, -105.17, 40.02, -105.07], center: [39.985, -105.115] },
            superior: { name: 'Superior', display_order: 3, bbox: [39.915, -105.195, 39.962, -105.125], center: [39.946, -105.162] },
            erie: { name: 'Erie', display_order: 4, bbox: [40.02, -105.095, 40.085, -104.995], center: [40.050, -105.050] },
            westminster: { name: 'Westminster', display_order: 5, bbox: [39.85, -105.12, 39.91, -104.99], center: [39.885, -105.055] },
            arvada: { name: 'Arvada', display_order: 6, bbox: [39.77, -105.19, 39.86, -105.03], center: [39.810, -105.100] },
            golden: { name: 'Golden', display_order: 7, bbox: [39.71, -105.26, 39.79, -105.15], center: [39.755, -105.221] },
            lakewood: { name: 'Lakewood & Wheat Ridge', display_order: 8, bbox: [39.66, -105.17, 39.79, -105.04], center: [39.725, -105.095] },
            denver: { name: 'Denver', display_order: 9, bbox: [39.65, -105.06, 39.80, -104.88], center: [39.745, -104.990] },
            englewood: { name: 'Englewood & Sheridan', display_order: 10, bbox: [39.62, -105.05, 39.675, -104.96], center: [39.648, -104.995] },
            littleton: { name: 'Littleton', display_order: 11, bbox: [39.565, -105.08, 39.635, -104.96], center: [39.608, -105.017] },
            greenwood_village: { name: 'Greenwood Village & Cherry Creek', display_order: 12, bbox: [39.595, -104.97, 39.665, -104.80], center: [39.622, -104.890] },
            centennial: { name: 'Centennial', display_order: 13, bbox: [39.555, -105.00, 39.605, -104.80], center: [39.580, -104.895] },
            highlands_ranch: { name: 'Highlands Ranch', display_order: 14, bbox: [39.52, -105.06, 39.575, -104.88], center: [39.550, -104.970] },
            aurora: { name: 'Aurora', display_order: 15, bbox: [39.595, -104.88, 39.775, -104.70], center: [39.710, -104.810] },
            thornton_northglenn: { name: 'Thornton & Northglenn', display_order: 16, bbox: [39.85, -105.01, 39.99, -104.87], center: [39.905, -104.965] },
            brighton_commerce_city: { name: 'Brighton & Commerce City', display_order: 17, bbox: [39.775, -104.96, 40.04, -104.70], center: [39.885, -104.845] },
            longmont: { name: 'Longmont & Lyons', display_order: 18, bbox: [40.10, -105.30, 40.25, -104.96], center: [40.167, -105.102] },
            loveland_berthoud: { name: 'Loveland & Berthoud', display_order: 19, bbox: [40.27, -105.26, 40.42, -104.93], center: [40.380, -105.075] }
        },
        unifiedRoutingEnabled: true,
        unifiedGraphId: 'front_range',
        serviceBbox: [39.52, -105.30, 40.42, -104.70],
        activeRegionId: 'boulder',
        defaultRegionId: 'boulder',
        AUTO_REGION_OPTION_VALUE: '__auto__',
        regionSelectionMode: 'auto',
        autoRegionSource: 'default',
        lastKnownUserLocation: null,
        lastRouteRegionAnchor: 'start',
        regionSwitchGeneration: 0,
        hasIncomingSharedRoute: false,
        isViewingSharedRoute: false,
        startMarker: null,
        endMarker: null,
        activePlanMapSource: 'planner',
        getActiveWaypointObjects: () => [],
        getMarkerLatLng: (marker) => marker,
        map: { getCenter: () => ({ lat: 40.015, lng: -105.24 }) },
        document: { getElementById: () => null },
        window: {},
        sessionStorage: {
            getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
            setItem: (k, v) => storageMap.set(k, String(v)),
            removeItem: (k) => storageMap.delete(k)
        },
        switchRegion: (id, opts = {}) => {
            sandbox.activeRegionId = id;
            sandbox.regionSelectionMode = opts.manual ? 'manual' : 'auto';
            switched.push({ id, opts });
        },
        ...overrides
    };

    vm.runInNewContext(appSource.slice(startIdx, endIdx), sandbox);
    return { sandbox, switched, storageMap };
}

test('getRegionForCoords and resolveNamedRegionForCoords prefer most-specific overlapping bbox', () => {
    const { sandbox } = createRegionSandbox();

    assert.equal(sandbox.getRegionForCoords(40.015, -105.24), 'boulder');
    assert.equal(sandbox.getRegionForCoords(39.94, -105.075), 'broomfield');
    assert.equal(sandbox.getRegionForCoords(39.978, -105.132), 'louisville_lafayette');
    assert.equal(sandbox.getRegionForCoords(39.952, -105.168), 'superior');
    assert.equal(sandbox.getRegionForCoords(40.025, -105.050), 'erie');
    assert.equal(sandbox.getRegionForCoords(39.895, -105.055), 'westminster');
    assert.equal(sandbox.getRegionForCoords(39.810, -105.100), 'arvada');
    assert.equal(sandbox.getRegionForCoords(39.755, -105.221), 'golden');
    assert.equal(sandbox.getRegionForCoords(39.725, -105.095), 'lakewood');
    assert.equal(sandbox.getRegionForCoords(39.745, -104.990), 'denver');
    assert.equal(sandbox.getRegionForCoords(39.648, -104.995), 'englewood');
    assert.equal(sandbox.getRegionForCoords(39.608, -105.017), 'littleton');
    assert.equal(sandbox.getRegionForCoords(39.622, -104.890), 'greenwood_village');
    assert.equal(sandbox.getRegionForCoords(39.580, -104.895), 'centennial');
    assert.equal(sandbox.getRegionForCoords(39.550, -104.970), 'highlands_ranch');
    assert.equal(sandbox.getRegionForCoords(39.710, -104.810), 'aurora');
    assert.equal(sandbox.getRegionForCoords(39.905, -104.965), 'thornton_northglenn');
    assert.equal(sandbox.getRegionForCoords(39.985, -104.820), 'brighton_commerce_city');
    assert.equal(sandbox.getRegionForCoords(40.167, -105.102), 'longmont');
    assert.equal(sandbox.getRegionForCoords(40.380, -105.075), 'loveland_berthoud');

    // Corridor point resolves to unified graph strictly and nearest named region for UI
    assert.equal(sandbox.getRegionForCoords(39.970, -105.175), 'front_range');
    assert.ok(sandbox.resolveNamedRegionForCoords(39.970, -105.175));

    // Outside Front Range returns null
    assert.equal(sandbox.getRegionForCoords(0, 0), null);
    assert.equal(sandbox.resolveNamedRegionForCoords(0, 0), null);
});

test('syncAutoRegion reacts to user location, route location, manual override, and navigation GPS', () => {
    const { sandbox, switched } = createRegionSandbox();

    // User location updates active region without hijacking camera
    sandbox.recordUserLocationForRegion(39.978, -105.132);
    assert.equal(sandbox.activeRegionId, 'louisville_lafayette');
    assert.equal(sandbox.autoRegionSource, 'location');
    assert.equal(switched.at(-1).opts.preserveCamera, true);

    // Manual override holds against ambient user location updates
    sandbox.switchRegion('erie', { manual: true });
    sandbox.recordUserLocationForRegion(39.978, -105.132);
    assert.equal(sandbox.activeRegionId, 'erie');
    assert.equal(sandbox.regionSelectionMode, 'manual');

    // Planning a route re-engages Auto and follows the route location
    sandbox.startMarker = { lat: 40.015, lng: -105.24 };
    sandbox.syncAutoRegion({ force: true, preferTarget: 'start', preserveCamera: true });
    assert.equal(sandbox.activeRegionId, 'boulder');
    assert.equal(sandbox.regionSelectionMode, 'auto');
    assert.equal(sandbox.autoRegionSource, 'route');

    // Setting a destination in Superior reactively switches to Superior
    sandbox.endMarker = { lat: 39.946, lng: -105.162 };
    sandbox.syncAutoRegion({ force: true, preferTarget: 'end', preserveCamera: true });
    assert.equal(sandbox.activeRegionId, 'superior');
    assert.equal(sandbox.autoRegionSource, 'route');

    // Clearing destination falls back to start; clearing start falls back to user location
    sandbox.endMarker = null;
    sandbox.syncAutoRegion({ preserveCamera: true });
    assert.equal(sandbox.activeRegionId, 'boulder');

    sandbox.startMarker = null;
    sandbox.syncAutoRegion({ preserveCamera: true });
    assert.equal(sandbox.activeRegionId, 'louisville_lafayette');
    assert.equal(sandbox.autoRegionSource, 'location');

    // Active navigation follows live GPS across municipal boundaries even with a route active
    sandbox.startMarker = { lat: 40.015, lng: -105.24 };
    sandbox.syncAutoRegion({ force: true, preferTarget: 'start', preserveCamera: true });
    sandbox.window.onNavigationLocationUpdate(40.050, -105.050);
    assert.equal(sandbox.activeRegionId, 'erie');
    assert.equal(sandbox.autoRegionSource, 'location');

    // Explicit Locate Me prioritizes fresh user location even before stale startMarker is replaced
    // and does not bypass isolated-graph cleanup (preserveRouteState is false for location switches)
    sandbox.startMarker = { lat: 40.015, lng: -105.24 };
    sandbox.recordUserLocationForRegion(39.885, -105.055, { forceAuto: true, preserveCamera: true });
    assert.equal(sandbox.activeRegionId, 'westminster');
    assert.equal(sandbox.autoRegionSource, 'location');
    assert.equal(switched.at(-1).opts.preserveRouteState, false);
});
