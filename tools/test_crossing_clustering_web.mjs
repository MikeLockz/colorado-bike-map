import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const clusterSource = readFileSync(new URL('../frontend/crossingClustering.js', import.meta.url), 'utf8');
const appSource = readFileSync(new URL('../frontend/app.js', import.meta.url), 'utf8');
const htmlSource = readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');

function loadCrossingClustering() {
    const sandbox = { window: {}, globalThis: {} };
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;
    vm.runInNewContext(clusterSource, sandbox);
    return sandbox.CrossingClustering;
}

const CC = loadCrossingClustering();

// Helper: offset a Boulder coordinate by (dxMeters east, dyMeters north)
function offsetLatLon(lat, lon, dxMeters, dyMeters) {
    const dLat = dyMeters / 111000;
    const dLon = dxMeters / (111000 * Math.cos((lat * Math.PI) / 180));
    return { lat: lat + dLat, lon: lon + dLon };
}

function makeControl(id, dxMeters, dyMeters, crossingType = 'stop_light', description = 'Signalized Crossing (Stop Light)') {
    const pos = offsetLatLon(40.015, -105.2705, dxMeters, dyMeters);
    return {
        id,
        lat: pos.lat,
        lon: pos.lon,
        crossing_type: crossingType,
        description,
        tags: { highway: 'traffic_signals' }
    };
}

test('effective clustering threshold in meters decreases monotonically with zoom and always respects min screen px', () => {
    const lat = 40.015;
    let prevMeters = Infinity;
    for (let z = 11; z <= 20; z += 0.25) {
        const px = CC.getEffectiveClusterThresholdPx(lat, z);
        const minPx = CC.getMinScreenPx(z);
        assert.ok(px + 1e-9 >= minPx, `threshold px ${px} should be >= minScreenPx ${minPx} at z=${z}`);
        const meters = px * CC.metersPerPixelAt(lat, z);
        assert.ok(
            meters <= prevMeters + 1e-6,
            `effective radius in meters must not increase with zoom: z=${z} had ${meters.toFixed(2)}m > ${prevMeters.toFixed(2)}m`
        );
        prevMeters = meters;
    }
});

test('divided-boulevard 3-light intersection stays a single cluster until zoomed in closely and spread out', () => {
    // Mirrors three traffic_signals nodes ~11-12m apart across a divided boulevard intersection
    const controls = [
        makeControl(101, 0, 0),
        makeControl(102, 11, 4),
        makeControl(103, 22, 7)
    ];

    for (const z of [12, 13, 14, 15, 16, 16.5, 17]) {
        const clusters = CC.clusterCrossings(controls, z);
        assert.equal(clusters.length, 1, `expected 1 cluster at z=${z}, got ${clusters.length}`);
        assert.equal(clusters[0].count, 3);
        assert.equal(clusters[0].isCluster, true);
        assert.equal(clusters[0].crossing_type, 'stop_light');
    }

    // At high zoom where each light is > 38px apart, all three render individually
    const highZoomClusters = CC.clusterCrossings(controls, 18.5);
    assert.equal(highZoomClusters.length, 3, `expected 3 individual lights at z=18.5, got ${highZoomClusters.length}`);
    assert.ok(highZoomClusters.every(c => c.count === 1 && !c.isCluster));
});

test('wide 42m divided arterial intersection stays collapsed at z=16 and separates at high zoom', () => {
    const controls = [
        makeControl(201, 0, 0),
        makeControl(202, 42, 0)
    ];

    const z16 = CC.clusterCrossings(controls, 16);
    assert.equal(z16.length, 1, 'wide intersection should remain 1 icon at z=16');

    const z175 = CC.clusterCrossings(controls, 17.5);
    assert.equal(z175.length, 2, 'wide 42m intersection should separate cleanly at z=17.5');
});

test('zero-overlap guarantee holds across a dense corridor at every zoom level', () => {
    // 4 intersections 140m apart, each with 3-4 clustered signal nodes 8-20m apart
    const controls = [];
    let id = 1;
    for (let inter = 0; inter < 4; inter++) {
        const baseX = inter * 140;
        controls.push(makeControl(id++, baseX, 0, 'stop_light'));
        controls.push(makeControl(id++, baseX + 10, 4, 'stop_light'));
        controls.push(makeControl(id++, baseX + 18, -6, 'bike_signal', 'Dedicated Bike Signal'));
        if (inter % 2 === 0) {
            controls.push(makeControl(id++, baseX - 8, 8, 'crosswalk', 'Unsignalized Crosswalk'));
        }
    }

    for (let z = 12; z <= 20; z += 0.5) {
        const clusters = CC.clusterCrossings(controls, z);
        const minScreenPx = CC.getMinScreenPx(z);

        // Total members preserved across all clusters
        const totalMembers = clusters.reduce((acc, c) => acc + c.count, 0);
        assert.equal(totalMembers, controls.length, `member count mismatch at z=${z}`);

        // Every pair of rendered clusters must be >= minScreenPx apart in world CSS pixels
        const projected = clusters.map(c => CC.projectToWorldPixels(c.lat, c.lon, z));
        for (let i = 0; i < projected.length; i++) {
            for (let j = i + 1; j < projected.length; j++) {
                const distPx = Math.hypot(projected[i].x - projected[j].x, projected[i].y - projected[j].y);
                assert.ok(
                    distPx + 1e-6 >= minScreenPx,
                    `clusters overlap at z=${z}: distPx=${distPx.toFixed(2)} < minScreenPx=${minScreenPx}`
                );
            }
        }
    }

    // At z=15.5, the 4 intersections (140m apart) should each be 1 clean cluster (no chaining!)
    const z155 = CC.clusterCrossings(controls, 15.5);
    assert.equal(z155.length, 4, `expected 4 intersection clusters at z=15.5, got ${z155.length}`);
});

test('dominant crossing type selection uses majority count with bike_signal > stop_light > crosswalk tie-breaking', () => {
    const mostlyBike = [
        makeControl(1, 0, 0, 'bike_signal'),
        makeControl(2, 5, 0, 'bike_signal'),
        makeControl(3, 8, 0, 'stop_light')
    ];
    const bikeCluster = CC.clusterCrossings(mostlyBike, 15)[0];
    assert.equal(bikeCluster.crossing_type, 'bike_signal');
    assert.deepEqual({ ...bikeCluster.counts }, { bike_signal: 2, stop_light: 1, crosswalk: 0 });

    const tieBikeVsStop = [
        makeControl(10, 0, 0, 'stop_light'),
        makeControl(11, 5, 0, 'bike_signal')
    ];
    assert.equal(CC.clusterCrossings(tieBikeVsStop, 15)[0].crossing_type, 'bike_signal');

    const tieStopVsCrosswalk = [
        makeControl(20, 0, 0, 'crosswalk'),
        makeControl(21, 5, 0, 'stop_light')
    ];
    assert.equal(CC.clusterCrossings(tieStopVsCrosswalk, 15)[0].crossing_type, 'stop_light');
});

test('computeExpansionZoom returns a zoom that splits separable clusters and null for coincident nodes', () => {
    const spreadCluster = [
        makeControl(301, 0, 0),
        makeControl(302, 12, 0),
        makeControl(303, 24, 0)
    ];
    const expansionZoom = CC.computeExpansionZoom(spreadCluster, 15);
    assert.ok(Number.isFinite(expansionZoom) && expansionZoom > 15, `expected expansion zoom > 15, got ${expansionZoom}`);
    assert.ok(
        CC.clusterCrossings(spreadCluster, expansionZoom).length > 1,
        `expected cluster to split at expansion zoom ${expansionZoom}`
    );

    const coincident = [
        makeControl(401, 0, 0),
        makeControl(402, 0.3, 0.2)
    ];
    assert.equal(CC.computeExpansionZoom(coincident, 15), null);
    assert.equal(CC.computeExpansionZoom([spreadCluster[0]], 15), null);
});

test('clustering and signatures are deterministic regardless of input order', () => {
    const a = [
        makeControl(1, 0, 0),
        makeControl(2, 12, 5),
        makeControl(3, 180, 10),
        makeControl(4, 190, 14)
    ];
    const b = [a[3], a[1], a[0], a[2]];
    const clustersA = CC.clusterCrossings(a, 15);
    const clustersB = CC.clusterCrossings(b, 15);
    assert.equal(CC.computeClustersSignature(clustersA), CC.computeClustersSignature(clustersB));
    assert.equal(clustersA.length, 2);
});

test('quantizeZoom floors zoom steps so fractional zooms never under-cluster', () => {
    assert.equal(CC.quantizeZoom(17.99), 17.75);
    assert.equal(CC.quantizeZoom(17.75), 17.75);
    assert.equal(CC.quantizeZoom(17.74), 17.5);
    assert.equal(CC.quantizeZoom(18.0), 18.0);
});

test('cluster severity picks worst intersection severity and aggregates road names & speed', () => {
    const members = [
        { ...makeControl(501, 0, 0, 'stop_light'), severity: 'fair', major_road_count: 1, max_speed_mph: 35, road_names: ['East Midway Boulevard'] },
        { ...makeControl(502, 8, 4, 'stop_light'), severity: 'poor', major_road_count: 2, max_speed_mph: 50, road_names: ['Sheridan Boulevard', 'West 120th Avenue'] }
    ];
    const cluster = CC.clusterCrossings(members, 15)[0];
    assert.equal(cluster.severity, 'poor');
    assert.equal(cluster.quality_color, '#ff1744');
    assert.equal(cluster.major_road_count, 2);
    assert.equal(cluster.max_speed_mph, 50);
    assert.deepEqual([...cluster.road_names], ['East Midway Boulevard', 'Sheridan Boulevard', 'West 120th Avenue']);
});

test('index.html and app.js wire CrossingClustering cleanly without signal count badges', () => {
    const clusterScriptPos = htmlSource.indexOf('crossingClustering.js');
    const appScriptPos = htmlSource.indexOf('app.js');
    assert.ok(clusterScriptPos > 0, 'index.html should include crossingClustering.js');
    assert.ok(clusterScriptPos < appScriptPos, 'crossingClustering.js must load before app.js');
    assert.ok(appSource.includes('map.on("zoom", () => renderActiveCrossingsForCurrentZoom())'));
    assert.ok(appSource.includes('map.on("zoomend", () => renderActiveCrossingsForCurrentZoom())'));
    assert.ok(appSource.includes('activeCrossingMarkers.forEach(marker =>'));
    assert.ok(!appSource.includes('crossing-cluster-badge'), 'intersection icons should not render numeric count badges');
    assert.ok(appSource.includes('resolveCrossingSeverityMeta'));
    assert.ok(appSource.includes('resolveSegmentQuality'));
});

test('flashing_beacon ranks between bike_signal and stop_light with safe severity', () => {
    const tieBeaconVsStop = [
        makeControl(601, 0, 0, 'stop_light'),
        makeControl(602, 4, 0, 'flashing_beacon', 'Flashing Beacon Crossing (RRFB · Type D)')
    ];
    const cluster = CC.clusterCrossings(tieBeaconVsStop, 15)[0];
    assert.equal(cluster.crossing_type, 'flashing_beacon');
    assert.equal(CC.inferMemberSeverity({ crossing_type: 'flashing_beacon', major_road_count: 1 }), 'fair');
    assert.equal(CC.inferMemberSeverity({ crossing_type: 'flashing_beacon', major_road_count: 0 }), 'great');
    const tieBikeVsBeacon = [
        makeControl(603, 0, 0, 'flashing_beacon'),
        makeControl(604, 4, 0, 'bike_signal')
    ];
    assert.equal(CC.clusterCrossings(tieBikeVsBeacon, 15)[0].crossing_type, 'bike_signal');
});
