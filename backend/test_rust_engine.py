import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app as router
import graph_cache


def _write_json(path, payload):
    with open(path, "w") as f:
        json.dump(payload, f)


@unittest.skipUnless(
    router._rust_routing is not None,
    "bike_routing_core PyO3 extension is not installed in this Python environment",
)
class RustRoutingEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.osm_path = os.path.join(self.tmpdir.name, "sample_osm.json")
        self.stress_path = os.path.join(self.tmpdir.name, "sample_stress.json")
        self.offstreet_path = os.path.join(self.tmpdir.name, "sample_offstreet.json")

        # Small synthetic Boulder corridor:
        # Node 1 -> 2 -> 3 along a separated cycleway, plus a signalized crossing node at 2
        _write_json(
            self.osm_path,
            {
                "elements": [
                    {"type": "node", "id": 1, "lat": 40.0150, "lon": -105.2700},
                    {
                        "type": "node",
                        "id": 2,
                        "lat": 40.0150,
                        "lon": -105.2650,
                        "tags": {"highway": "traffic_signals"},
                    },
                    {"type": "node", "id": 3, "lat": 40.0150, "lon": -105.2600},
                    {
                        "type": "way",
                        "id": 100,
                        "nodes": [1, 2, 3],
                        "tags": {
                            "highway": "cycleway",
                            "name": "Boulder Creek Path",
                        },
                    },
                ]
            },
        )
        _write_json(self.stress_path, {"type": "FeatureCollection", "features": []})
        _write_json(
            self.offstreet_path,
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[-105.2700, 40.0150], [-105.2600, 40.0150]],
                        },
                        "properties": {
                            "FACILITYTYPE": "Multi-Use Path",
                            "BICYCLES": "Yes",
                            "EBIKE": "Yes",
                            "SOURCE_PRIORITY": 10,
                        },
                    }
                ],
            },
        )

        self.rust_graph = router._rust_routing.RustRoutingGraph.build_from_files(
            [self.osm_path],
            [self.stress_path],
            [self.offstreet_path],
            dict(graph_cache.DEFAULT_WEIGHTS),
        )

        self.original_graphs = dict(router.graphs_by_region)
        self.original_statuses = dict(router.graph_build_statuses)
        router.graphs_by_region.clear()
        for r in (router.UNIFIED_GRAPH_ID, *router.REGIONS.keys()):
            router.graphs_by_region[r] = self.rust_graph
        self.client = router.app.test_client()

    def tearDown(self):
        router.graphs_by_region.clear()
        router.graphs_by_region.update(self.original_graphs)
        router.graph_build_statuses.clear()
        router.graph_build_statuses.update(self.original_statuses)
        self.tmpdir.cleanup()

    def test_graph_counts_and_route_endpoint(self):
        self.assertEqual(self.rust_graph.number_of_nodes(), 3)
        self.assertEqual(self.rust_graph.number_of_edges(), 4)

        resp = self.client.post(
            "/api/route",
            json={
                "start_lat": 40.0150,
                "start_lon": -105.2700,
                "end_lat": 40.0150,
                "end_lon": -105.2600,
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(len(data["segments"]), 2)
        self.assertEqual(data["segments"][0]["name"], "Boulder Creek Path")
        self.assertEqual(data["segments"][0]["type"], "separated_path")
        self.assertEqual(data["segments"][0]["offstreet_type"], "Multi-Use Path")
        self.assertGreater(data["total_length_meters"], 800.0)

    def test_snap_too_far_rejected(self):
        # Broomfield point is >1500m from our 3-node Boulder test graph
        resp = self.client.post(
            "/api/route",
            json={
                "start_lat": 39.9270,
                "start_lon": -105.0800,
                "end_lat": 40.0150,
                "end_lon": -105.2600,
            },
        )
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data["error"]["code"], "unsupported_coordinate")

    def test_inspect_edge_and_crossings_endpoints(self):
        resp = self.client.get("/api/inspect-edge?lat=40.0150&lon=-105.2675")
        self.assertEqual(resp.status_code, 200)
        edge = resp.get_json()
        self.assertEqual(edge["name"], "Boulder Creek Path")
        self.assertEqual(edge["way_id"], 100)
        self.assertEqual(edge["tags"].get("highway"), "cycleway")

        c_resp = self.client.get("/api/crossings")
        self.assertEqual(c_resp.status_code, 200)
        crossings = c_resp.get_json()
        self.assertEqual(len(crossings), 1)
        self.assertEqual(crossings[0]["id"], 2)
        self.assertEqual(crossings[0]["crossing_type"], "stop_light")

    def test_binary_cache_round_trip_and_invalidation(self):
        cache_path = os.path.join(self.tmpdir.name, "test.graph-cache.bin")
        self.rust_graph.save_cache(
            cache_path,
            graph_cache.GRAPH_BUILD_VERSION,
            "boulder",
            "2026-12-15T20:00:00Z",
            "fp123",
            '{"osm":"abc"}',
            '{"type":"FeatureCollection","features":[]}',
        )
        loaded, created_at, routes_json, status = router._rust_routing.RustRoutingGraph.load_cache(
            cache_path,
            graph_cache.GRAPH_BUILD_VERSION,
            "boulder",
            "fp123",
            '{"osm":"abc"}',
        )
        self.assertEqual(status, "hit")
        self.assertIsNotNone(loaded)
        self.assertEqual(created_at, "2026-12-15T20:00:00Z")
        self.assertEqual(routes_json, '{"type":"FeatureCollection","features":[]}')
        self.assertEqual(loaded.number_of_nodes(), 3)
        self.assertEqual(loaded.number_of_edges(), 4)

        # Mismatched source hash causes fast cache miss
        miss_g, _, _, miss_reason = router._rust_routing.RustRoutingGraph.load_cache(
            cache_path,
            graph_cache.GRAPH_BUILD_VERSION,
            "boulder",
            "fp123",
            '{"osm":"changed"}',
        )
        self.assertIsNone(miss_g)
        self.assertEqual(miss_reason, "source_hashes_mismatch")

        # invalidate_graph_cache removes .graph-cache.bin
        old_dir = os.environ.get("GRAPH_CACHE_DIR")
        os.environ["GRAPH_CACHE_DIR"] = self.tmpdir.name
        try:
            bin_path = graph_cache.get_rust_cache_path("sample_region")
            with open(bin_path, "wb") as f:
                f.write(b"dummy")
            ok, reason = graph_cache.invalidate_graph_cache("sample_region")
            self.assertTrue(ok)
            self.assertEqual(reason, "invalidated")
            self.assertFalse(os.path.exists(bin_path))
        finally:
            if old_dir is None:
                os.environ.pop("GRAPH_CACHE_DIR", None)
            else:
                os.environ["GRAPH_CACHE_DIR"] = old_dir

    def test_python_rust_parity_elevation_hills_and_signed_routes(self):
        from array import array
        from elevation_grid import ElevationGrid, quantize_elevation_m

        # Synthetic 2-path diamond:
        #   Start (1: 40.010, -105.270, 1600m) -> End (4: 40.010, -105.260, 1600m)
        #   North branch (1 -> 2 -> 4): shorter (~855m) but climbs to 1665m (~15% grade!)
        #   South branch (1 -> 3 -> 4): slightly longer (~910m), completely flat (1600m), signed RCN bike route
        osm_path = os.path.join(self.tmpdir.name, "parity_osm.json")
        elev_path = os.path.join(self.tmpdir.name, "parity_elev.bin")
        empty_gis = os.path.join(self.tmpdir.name, "empty_gis.json")
        _write_json(empty_gis, {"type": "FeatureCollection", "features": []})
        _write_json(
            osm_path,
            {
                "elements": [
                    {"type": "node", "id": 1, "lat": 40.0100, "lon": -105.2700},
                    {"type": "node", "id": 2, "lat": 40.0108, "lon": -105.2650},
                    {"type": "node", "id": 3, "lat": 40.0082, "lon": -105.2650},
                    {"type": "node", "id": 4, "lat": 40.0100, "lon": -105.2600},
                    {
                        "type": "way",
                        "id": 201,
                        "nodes": [1, 2, 4],
                        "tags": {"highway": "residential", "name": "Steep Hill Rd"},
                    },
                    {
                        "type": "way",
                        "id": 202,
                        "nodes": [1, 3, 4],
                        "tags": {
                            "highway": "residential",
                            "name": "Flat Greenway St",
                            "bike_route_network": "rcn",
                            "bike_route_name": "Front Range Bikeway",
                        },
                    },
                ]
            },
        )

        # Build a small elevation grid where lat >= 40.0105 peaks at 1665m and lat <= 40.0100 is 1600m
        rows, cols = 5, 5
        min_lat, min_lon = 40.007, -105.272
        dlat, dlon = 0.001, 0.004
        vals = []
        for r in range(rows):
            lat = min_lat + r * dlat
            for c in range(cols):
                lon = min_lon + c * dlon
                # Hill peak near (40.0108, -105.265)
                if lat >= 40.0105 and -105.268 <= lon <= -105.262:
                    elev = 1665.0
                else:
                    elev = 1600.0
                vals.append(quantize_elevation_m(elev))
        grid = ElevationGrid(rows, cols, min_lat, min_lon, dlat, dlon, 1000.0, 0.1, array("H", vals))
        grid.save(elev_path)

        # 1. Build Rust graph
        rust_g = router._rust_routing.RustRoutingGraph.build_from_files(
            [osm_path],
            [empty_gis],
            [empty_gis],
            dict(graph_cache.DEFAULT_WEIGHTS),
            elev_path,
        )

        # 2. Build Python NetworkX graph via router.build_graph with Rust disabled
        old_env = os.environ.get("USE_RUST_ROUTING")
        old_cache = os.environ.get("GRAPH_CACHE_DIR")
        os.environ["USE_RUST_ROUTING"] = "0"
        os.environ["GRAPH_CACHE_DIR"] = os.path.join(self.tmpdir.name, "py_cache")
        orig_unified = dict(router.UNIFIED_GRAPH_CONFIG)
        try:
            router.UNIFIED_GRAPH_CONFIG.update({
                "osm_cache_files": [osm_path],
                "stress_cache_files": [empty_gis],
                "offstreet_cache_files": [empty_gis],
                "elevation_grid_file": elev_path,
            })
            router.build_graph(router.UNIFIED_GRAPH_ID, dict(graph_cache.DEFAULT_WEIGHTS))
            py_g = router.region_graphs.graph_for(router.UNIFIED_GRAPH_ID)
        finally:
            router.UNIFIED_GRAPH_CONFIG.clear()
            router.UNIFIED_GRAPH_CONFIG.update(orig_unified)
            if old_env is None:
                os.environ.pop("USE_RUST_ROUTING", None)
            else:
                os.environ["USE_RUST_ROUTING"] = old_env
            if old_cache is None:
                os.environ.pop("GRAPH_CACHE_DIR", None)
            else:
                os.environ["GRAPH_CACHE_DIR"] = old_cache

        self.assertEqual(rust_g.number_of_nodes(), py_g.number_of_nodes())
        self.assertEqual(rust_g.number_of_edges(), py_g.number_of_edges())

        pts = [(40.0100, -105.2700), (40.0100, -105.2600)]

        # With default hill_penalty=1.0 & signed_bike_route=0.90: BOTH should choose Flat Greenway St
        w_default = dict(graph_cache.DEFAULT_WEIGHTS)
        r_res = router._compute_route_for_graph(rust_g, pts, w_default, router.UNIFIED_GRAPH_ID)
        p_res = router._compute_route_for_graph(py_g, pts, w_default, router.UNIFIED_GRAPH_ID)

        self.assertEqual([s["name"] for s in r_res["segments"]], ["Flat Greenway St", "Flat Greenway St"])
        self.assertEqual([s["name"] for s in p_res["segments"]], ["Flat Greenway St", "Flat Greenway St"])
        self.assertAlmostEqual(r_res["total_length_meters"], p_res["total_length_meters"], places=3)
        self.assertAlmostEqual(r_res["total_weight"], p_res["total_weight"], places=2)
        self.assertEqual(r_res["segments"][0].get("bike_route_network"), "rcn")
        self.assertEqual(p_res["segments"][0].get("bike_route_network"), "rcn")
        self.assertEqual(r_res["segments"][0].get("bike_route_name"), "Front Range Bikeway")
        self.assertEqual(p_res["segments"][0].get("bike_route_name"), "Front Range Bikeway")
        self.assertEqual(r_res["elevation_summary"], p_res["elevation_summary"])

        # With hill_penalty=0.0 and signed_bike_route=1.0: BOTH should take the shorter Steep Hill Rd
        w_no_hill = dict(graph_cache.DEFAULT_WEIGHTS, hill_penalty=0.0, signed_bike_route=1.0)
        r_hill = router._compute_route_for_graph(rust_g, pts, w_no_hill, router.UNIFIED_GRAPH_ID)
        p_hill = router._compute_route_for_graph(py_g, pts, w_no_hill, router.UNIFIED_GRAPH_ID)

        self.assertEqual([s["name"] for s in r_hill["segments"]], ["Steep Hill Rd", "Steep Hill Rd"])
        self.assertEqual([s["name"] for s in p_hill["segments"]], ["Steep Hill Rd", "Steep Hill Rd"])
        self.assertAlmostEqual(r_hill["total_length_meters"], p_hill["total_length_meters"], places=3)
        self.assertAlmostEqual(r_hill["total_weight"], p_hill["total_weight"], places=2)
        self.assertGreater(r_hill["elevation_summary"]["total_ascent_meters"], 20.0)
        self.assertGreater(r_hill["elevation_summary"]["max_grade_pct"], 5.0)
        self.assertEqual(r_hill["elevation_summary"], p_hill["elevation_summary"])
        self.assertGreaterEqual(len(r_hill["elevation_profile"]), 2)

    def test_rust_and_python_exclude_golf_cart_paths_from_graph(self):
        osm_path = os.path.join(self.tmpdir.name, "golf_osm.json")
        empty_gis = os.path.join(self.tmpdir.name, "golf_empty.json")
        _write_json(empty_gis, {"type": "FeatureCollection", "features": []})
        _write_json(
            osm_path,
            {
                "elements": [
                    {"type": "node", "id": 1, "lat": 39.9340, "lon": -105.0665},
                    {"type": "node", "id": 2, "lat": 39.9340, "lon": -105.0675},
                    {"type": "node", "id": 3, "lat": 39.9300, "lon": -105.0680},
                    {
                        "type": "way",
                        "id": 10,
                        "nodes": [1, 2],
                        "tags": {"highway": "residential", "name": "Golf Club Drive"},
                    },
                    {
                        "type": "way",
                        "id": 11,
                        "nodes": [2, 3],
                        "tags": {
                            "highway": "service",
                            "golf": "cartpath",
                            "golf_cart": "designated",
                            "note": "Golf Cart path",
                        },
                    },
                ]
            },
        )

        rust_g = router._rust_routing.RustRoutingGraph.build_from_files(
            [osm_path],
            [empty_gis],
            [empty_gis],
            dict(graph_cache.DEFAULT_WEIGHTS),
            None,
        )
        # Only Golf Club Drive (nodes 1 and 2) should be in the routing graph; cartpath node 3 is excluded.
        self.assertEqual(rust_g.number_of_nodes(), 2)
        self.assertEqual(rust_g.number_of_edges(), 2)


class GolfPathAndPresetRegressionTests(unittest.TestCase):
    def test_python_classifier_blocks_golf_paths_and_allows_golf_club_drive(self):
        weights = dict(graph_cache.DEFAULT_WEIGHTS)
        for tags in [
            {"highway": "service", "golf": "cartpath", "golf_cart": "designated"},
            {"highway": "path", "golf": "cartpath", "bicycle": "yes", "surface": "paved"},
            {"highway": "path", "golf_cart": "designated"},
            {"highway": "track", "note": "Golf Cart path"},
            {"highway": "path", "golf": "path"},
        ]:
            infra, mult = router.get_way_class_and_multiplier(tags, weights)
            self.assertEqual(infra, "blocked", f"Expected blocked for {tags}")
            self.assertGreaterEqual(mult, 100000.0)

        infra, _ = router.get_way_class_and_multiplier(
            {"highway": "residential", "name": "Golf Club Drive"}, weights
        )
        self.assertEqual(infra, "residential")

        for allowed_tags, expected_infra in [
            ({"highway": "residential", "golf_cart": "designated"}, "residential"),
            ({"highway": "cycleway", "note": "No golf carts"}, "separated_path"),
            (
                {"highway": "path", "surface": "paved", "note": "No golf carts allowed"},
                "separated_path",
            ),
            (
                {"highway": "path", "surface": "paved", "note": "Watch for golf cart crossing"},
                "separated_path",
            ),
        ]:
            got_infra, _ = router.get_way_class_and_multiplier(allowed_tags, weights)
            self.assertEqual(got_infra, expected_infra, f"Expected {expected_infra} for {allowed_tags}")

    def test_broomfield_commons_tour_preset_is_loop_in_commons_park(self):
        preset = next(
            p for p in router.ROUTE_PRESETS if p["name"] == "Broomfield Commons Tour"
        )
        # Loop starts and ends at Broomfield County Commons Park (not Eagle Trace Golf Club)
        self.assertEqual(preset["start"], preset["end"])
        for lat, lon in [preset["start"], *[(wp["lat"], wp["lon"]) for wp in preset["waypoints"]]]:
            self.assertGreaterEqual(lat, 39.928)
            self.assertLessEqual(lat, 39.937)
            self.assertGreaterEqual(lon, -105.053)
            self.assertLessEqual(lon, -105.033)


if __name__ == "__main__":
    unittest.main()
