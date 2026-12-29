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

    def _build_both_python_and_rust(self, osm_payload, stress_features=None, offstreet_features=None, elev_path=None):
        osm_path = os.path.join(self.tmpdir.name, "qc_fix_osm.json")
        stress_path = os.path.join(self.tmpdir.name, "qc_fix_stress.json")
        off_path = os.path.join(self.tmpdir.name, "qc_fix_offstreet.json")
        _write_json(osm_path, osm_payload)
        _write_json(stress_path, {"type": "FeatureCollection", "features": stress_features or []})
        _write_json(off_path, {"type": "FeatureCollection", "features": offstreet_features or []})

        rust_g = router._rust_routing.RustRoutingGraph.build_from_files(
            [osm_path],
            [stress_path],
            [off_path],
            dict(graph_cache.DEFAULT_WEIGHTS),
            elev_path,
        )

        old_env = os.environ.get("USE_RUST_ROUTING")
        old_cache = os.environ.get("GRAPH_CACHE_DIR")
        os.environ["USE_RUST_ROUTING"] = "0"
        os.environ["GRAPH_CACHE_DIR"] = os.path.join(self.tmpdir.name, "py_qc_cache")
        orig_unified = dict(router.UNIFIED_GRAPH_CONFIG)
        try:
            router.UNIFIED_GRAPH_CONFIG.update({
                "osm_cache_files": [osm_path],
                "stress_cache_files": [stress_path],
                "offstreet_cache_files": [off_path],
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

        return rust_g, py_g

    def test_illegal_edges_blocked_and_scc_prunes_oneway_traps_in_python_and_rust(self):
        # Main bidirectional loop (1-2-3-4-1) plus:
        # - illegal busway (bicycle=no)
        # - illegal stairs (highway=steps, even with bicycle=yes)
        # - illegal path (bicycle=no)
        # - allowed busway (bicycle=designated) -> kept
        # - dead-end one-way sink trap (2 -> 9 -> 10) -> pruned by SCC
        osm = {
            "elements": [
                {"type": "node", "id": 1, "lat": 40.0100, "lon": -105.2700},
                {"type": "node", "id": 2, "lat": 40.0100, "lon": -105.2680},
                {"type": "node", "id": 3, "lat": 40.0120, "lon": -105.2680},
                {"type": "node", "id": 4, "lat": 40.0120, "lon": -105.2700},
                {"type": "node", "id": 5, "lat": 40.0100, "lon": -105.2660},
                {"type": "node", "id": 6, "lat": 40.0120, "lon": -105.2660},
                {"type": "node", "id": 7, "lat": 40.0140, "lon": -105.2680},
                {"type": "node", "id": 8, "lat": 40.0140, "lon": -105.2700},
                {"type": "node", "id": 9, "lat": 40.0080, "lon": -105.2680},
                {"type": "node", "id": 10, "lat": 40.0060, "lon": -105.2680},
                {"type": "way", "id": 100, "nodes": [1, 2, 3, 4, 1], "tags": {"highway": "residential", "name": "Main Loop"}},
                {"type": "way", "id": 101, "nodes": [2, 5], "tags": {"highway": "busway", "bicycle": "no", "name": "No-Bike Busway"}},
                {"type": "way", "id": 102, "nodes": [3, 6], "tags": {"highway": "steps", "bicycle": "yes", "name": "Park Stairs"}},
                {"type": "way", "id": 103, "nodes": [3, 7], "tags": {"highway": "path", "bicycle": "no", "name": "Hiking Only"}},
                {"type": "way", "id": 104, "nodes": [4, 8], "tags": {"highway": "busway", "bicycle": "designated", "name": "Bike-Allowed Busway"}},
                {"type": "way", "id": 105, "nodes": [2, 9, 10], "tags": {"highway": "primary_link", "oneway": "yes", "name": "Dead-End Ramp"}},
            ]
        }
        rust_g, py_g = self._build_both_python_and_rust(osm)
        # Main Loop (4 nodes) + Bike-Allowed Busway (node 8) = 5 nodes, 10 directed edges.
        # No-Bike Busway, Stairs, Hiking Only, and Dead-End Ramp are all excluded!
        self.assertEqual(rust_g.number_of_nodes(), 5)
        self.assertEqual(py_g.number_of_nodes(), 5)
        self.assertEqual(rust_g.number_of_edges(), 10)
        self.assertEqual(py_g.number_of_edges(), 10)
        names = {d.get("name") for _, _, d in py_g.edges(data=True)}
        self.assertEqual(names, {"Main Loop", "Bike-Allowed Busway"})

    def test_grade_separated_underpass_isolated_from_overhead_arterial_in_python_and_rust(self):
        # Overhead 4-lane secondary arterial (10 - 20 - 30, layer 0) shares OSM node 20
        # with a bike underpass tunnel (40 - 20 - 50, tunnel=yes).
        # A parallel street connects 10 -> 40 so both components remain in the single SCC,
        # while node 20 MUST NOT allow jumping directly between tunnel and arterial!
        osm = {
            "elements": [
                {"type": "node", "id": 10, "lat": 40.0100, "lon": -105.2720},
                {"type": "node", "id": 20, "lat": 40.0100, "lon": -105.2700},
                {"type": "node", "id": 30, "lat": 40.0100, "lon": -105.2680},
                {"type": "node", "id": 40, "lat": 40.0080, "lon": -105.2700},
                {"type": "node", "id": 50, "lat": 40.0120, "lon": -105.2700},
                {
                    "type": "way",
                    "id": 200,
                    "nodes": [10, 20, 30],
                    "tags": {"highway": "secondary", "lanes": "4", "sidewalk": "both", "name": "Sheridan Pkwy"},
                },
                {
                    "type": "way",
                    "id": 201,
                    "nodes": [40, 20, 50],
                    "tags": {"highway": "path", "bicycle": "designated", "tunnel": "yes", "name": "Creek Underpass"},
                },
                {
                    "type": "way",
                    "id": 202,
                    "nodes": [10, 40],
                    "tags": {"highway": "residential", "name": "Access St"},
                },
            ]
        }
        rust_g, py_g = self._build_both_python_and_rust(osm)
        self.assertEqual(rust_g.number_of_nodes(), py_g.number_of_nodes())
        self.assertEqual(rust_g.number_of_edges(), py_g.number_of_edges())
        # In Python graph, underpass must use isolated node '20_L-1', NOT '20_side1'/'20_side2'
        self.assertIn("20_L-1", py_g.nodes())
        underpass_neighbors = set(py_g.neighbors("20_L-1"))
        self.assertEqual(underpass_neighbors, {40, 50})
        # Routing from 40 to 50 goes straight through the underpass without touching Sheridan Pkwy
        pts = [(40.0080, -105.2700), (40.0120, -105.2700)]
        r_res = router._compute_route_for_graph(rust_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        p_res = router._compute_route_for_graph(py_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        self.assertEqual([s["name"] for s in r_res["segments"]], ["Creek Underpass", "Creek Underpass"])
        self.assertEqual([s["name"] for s in p_res["segments"]], ["Creek Underpass", "Creek Underpass"])

    def test_elevation_grade_clamping_for_bridges_and_paths_in_python_and_rust(self):
        from array import array
        from elevation_grid import ElevationGrid, quantize_elevation_m

        # Construct a 15 m elevation cliff over a 30 m span (50% raw DEM slope!)
        elev_path = os.path.join(self.tmpdir.name, "cliff_elev.bin")
        rows, cols = 4, 4
        min_lat, min_lon = 40.009, -105.271
        dlat, dlon = 0.0003, 0.0003
        vals = []
        for r in range(rows):
            for c in range(cols):
                vals.append(quantize_elevation_m(1620.0 if c >= 2 else 1600.0))
        ElevationGrid(rows, cols, min_lat, min_lon, dlat, dlon, 1000.0, 0.1, array("H", vals)).save(elev_path)

        osm = {
            "elements": [
                {"type": "node", "id": 1, "lat": 40.0093, "lon": -105.2707},
                {"type": "node", "id": 2, "lat": 40.0093, "lon": -105.2704},  # ~25 m east across DEM cliff
                {"type": "node", "id": 3, "lat": 40.0096, "lon": -105.2707},
                {"type": "node", "id": 4, "lat": 40.0096, "lon": -105.2704},
                {"type": "way", "id": 300, "nodes": [1, 2], "tags": {"highway": "cycleway", "bridge": "yes", "name": "Creek Bridge"}},
                {"type": "way", "id": 301, "nodes": [3, 4], "tags": {"highway": "cycleway", "name": "Creek Path"}},
                {"type": "way", "id": 302, "nodes": [1, 3], "tags": {"highway": "cycleway", "name": "West Link"}},
                {"type": "way", "id": 303, "nodes": [2, 4], "tags": {"highway": "cycleway", "name": "East Link"}},
            ]
        }
        rust_g, py_g = self._build_both_python_and_rust(osm, elev_path=elev_path)
        self.assertEqual(rust_g.number_of_nodes(), py_g.number_of_nodes())
        self.assertEqual(rust_g.number_of_edges(), py_g.number_of_edges())
        # Bridge grade must be clamped to <= 5.0%, separated path grade <= 10.0%
        self.assertLessEqual(abs(py_g[1][2]["grade_pct"]), 5.01)
        self.assertLessEqual(abs(py_g[3][4]["grade_pct"]), 10.01)
        # Rust matches Python grade summary on route across bridge
        pts = [(40.0093, -105.2707), (40.0093, -105.2704)]
        r_res = router._compute_route_for_graph(rust_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        p_res = router._compute_route_for_graph(py_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        self.assertLessEqual(r_res["segments"][0]["grade_pct"], 5.01)
        self.assertEqual(r_res["segments"][0]["grade_pct"], p_res["segments"][0]["grade_pct"])

    def test_detached_sidepath_conflates_and_sidewalk_does_not_shadow_trail_in_python_and_rust(self):
        # Broomfield detached sidewalk + nearby city pedestrian sidewalk must NOT shadow a DRCOG Multi-Use Path
        osm = {
            "elements": [
                {"type": "node", "id": 1, "lat": 39.9500, "lon": -105.0800},
                {"type": "node", "id": 2, "lat": 39.9500, "lon": -105.0785},
                {"type": "node", "id": 3, "lat": 39.9500, "lon": -105.0770},
                {"type": "way", "id": 400, "nodes": [1, 2], "tags": {"highway": "footway", "footway": "sidewalk", "name": "Broomfield Sidepath"}},
                {"type": "way", "id": 401, "nodes": [2, 3], "tags": {"highway": "footway", "footway": "sidewalk", "name": "Shadowed Trail"}},
            ]
        }
        offstreet = [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[-105.0800, 39.9500], [-105.0785, 39.9500]]},
                "properties": {
                    "FACILITYTYPE": "Sidewalk",
                    "SOURCE_TRAIL_TYPE": "Detached Sidewalk",
                    "SOURCE_BAT_TRAILTYPE": "Trail",
                    "BICYCLES": "Yes",
                    "SOURCE_PRIORITY": 10,
                },
            },
            # City pedestrian-only sidewalk (priority 10) right next to a DRCOG Multi-Use Path (priority 30)
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[-105.0785, 39.95001], [-105.0770, 39.95001]]},
                "properties": {
                    "FACILITYTYPE": "Sidewalk",
                    "BICYCLES": "No",
                    "SOURCE_PRIORITY": 10,
                },
            },
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[-105.0785, 39.95002], [-105.0770, 39.95002]]},
                "properties": {
                    "FACILITYTYPE": "Multi-Use Path",
                    "BICYCLES": "Yes",
                    "SOURCE_PRIORITY": 30,
                },
            },
        ]
        rust_g, py_g = self._build_both_python_and_rust(osm, offstreet_features=offstreet)
        self.assertEqual(py_g[1][2]["type"], "separated_path")
        self.assertEqual(py_g[1][2]["bikestress"], "Low")
        self.assertEqual(py_g[2][3]["type"], "separated_path")
        self.assertEqual(py_g[2][3]["bikestress"], "Low")
        pts = [(39.9500, -105.0800), (39.9500, -105.0770)]
        r_res = router._compute_route_for_graph(rust_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        p_res = router._compute_route_for_graph(py_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        self.assertEqual([s["type"] for s in r_res["segments"]], ["separated_path", "separated_path"])
        self.assertEqual([s["type"] for s in p_res["segments"]], ["separated_path", "separated_path"])

    def test_layer_isolation_distinguishes_differently_named_crossings_and_keeps_bridge_junctions(self):
        # 1. Two differently named secondary roads crossing at different layers MUST stay isolated.
        # 2. A residential bridge (layer=1) terminating at a ground-level arterial junction MUST stay connected.
        osm = {
            "elements": [
                # Ground-level arterial: Arterial Ave (secondary, layer=0) running W->E through nodes 1-2-3-4
                {"type": "node", "id": 1, "lat": 40.0100, "lon": -105.2620},
                {"type": "node", "id": 2, "lat": 40.0100, "lon": -105.2600},  # overpass crossing node
                {"type": "node", "id": 3, "lat": 40.0100, "lon": -105.2580},  # local bridge T-junction node
                {"type": "node", "id": 4, "lat": 40.0100, "lon": -105.2560},
                # Overpass road: Overpass Blvd (secondary, layer=1) running S->N through nodes 5-2-6
                {"type": "node", "id": 5, "lat": 40.0090, "lon": -105.2600},
                {"type": "node", "id": 6, "lat": 40.0110, "lon": -105.2600},
                # Local bridge ending at node 3 on Arterial Ave
                {"type": "node", "id": 7, "lat": 40.0090, "lon": -105.2580},
                # Ground connector closing loop so Overpass Blvd stays in the main SCC
                {"type": "node", "id": 8, "lat": 40.0090, "lon": -105.2560},
                {"type": "way", "id": 100, "nodes": [1, 2, 3, 4], "tags": {"highway": "secondary", "name": "Arterial Ave", "lanes": "2"}},
                {"type": "way", "id": 101, "nodes": [5, 2, 6], "tags": {"highway": "secondary", "name": "Overpass Blvd", "bridge": "yes", "layer": "1", "lanes": "2"}},
                {"type": "way", "id": 102, "nodes": [7, 3], "tags": {"highway": "residential", "name": "Creek Bridge St", "bridge": "yes", "layer": "1"}},
                {"type": "way", "id": 103, "nodes": [5, 7, 8, 4], "tags": {"highway": "residential", "name": "South Connector"}},
            ]
        }
        rust_g, py_g = self._build_both_python_and_rust(osm)
        self.assertEqual(rust_g.number_of_nodes(), py_g.number_of_nodes())
        self.assertEqual(rust_g.number_of_edges(), py_g.number_of_edges())
        # Overpass Blvd must be isolated onto node "2_L1" rather than sharing ground node 2 with Arterial Ave
        self.assertIn("2_L1", py_g.nodes)
        self.assertNotIn(2, py_g.neighbors(5))
        self.assertIn("2_L1", py_g.neighbors(5))
        # Creek Bridge St terminates at node 3 on Arterial Ave, so it MUST connect directly to node 3
        self.assertIn(3, py_g.neighbors(7))
        self.assertNotIn("3_L1", py_g.nodes)

    def test_unpaved_steep_singletrack_preserves_true_grade_while_paved_mup_caps_at_10pct(self):
        from array import array
        from elevation_grid import ElevationGrid, quantize_elevation_m

        elev_path = os.path.join(self.tmpdir.name, "steep_singletrack.bin")
        rows, cols = 4, 4
        min_lat, min_lon = 40.0090, -105.2710
        dlat, dlon = 0.0005, 0.0005
        vals = []
        for r in range(rows):
            for c in range(cols):
                # Steep rise (~4.8 m interpolated across 25.5 m edge -> ~18% grade on dirt, clamped to 10% on paved)
                elev = 1600.0 if c < 2 else 1624.0
                vals.append(quantize_elevation_m(elev))
        ElevationGrid(rows, cols, min_lat, min_lon, dlat, dlon, 1000.0, 0.1, array("H", vals)).save(elev_path)

        osm = {
            "elements": [
                {"type": "node", "id": 1, "lat": 40.0093, "lon": -105.2707},
                {"type": "node", "id": 2, "lat": 40.0093, "lon": -105.2704},
                {"type": "node", "id": 3, "lat": 40.0096, "lon": -105.2707},
                {"type": "node", "id": 4, "lat": 40.0096, "lon": -105.2704},
                {"type": "way", "id": 500, "nodes": [1, 2], "tags": {"highway": "path", "bicycle": "yes", "surface": "dirt", "name": "Steep Foothill Singletrack"}},
                {"type": "way", "id": 501, "nodes": [3, 4], "tags": {"highway": "cycleway", "surface": "asphalt", "name": "Paved Creek Path"}},
                {"type": "way", "id": 502, "nodes": [1, 3], "tags": {"highway": "cycleway", "name": "West Link"}},
                {"type": "way", "id": 503, "nodes": [2, 4], "tags": {"highway": "cycleway", "name": "East Link"}},
            ]
        }
        rust_g, py_g = self._build_both_python_and_rust(osm, elev_path=elev_path)
        self.assertEqual(rust_g.number_of_nodes(), py_g.number_of_nodes())
        self.assertEqual(rust_g.number_of_edges(), py_g.number_of_edges())
        # Steep dirt singletrack preserves > 10% true mountain grade, while paved MUP clamps <= 10%
        self.assertGreater(abs(py_g[1][2]["grade_pct"]), 11.0)
        self.assertLessEqual(abs(py_g[3][4]["grade_pct"]), 10.01)
        pts = [(40.0093, -105.2707), (40.0093, -105.2704)]
        r_res = router._compute_route_for_graph(rust_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        p_res = router._compute_route_for_graph(py_g, pts, dict(graph_cache.DEFAULT_WEIGHTS), router.UNIFIED_GRAPH_ID)
        self.assertEqual(r_res["segments"][0]["grade_pct"], p_res["segments"][0]["grade_pct"])

    def test_scc_pruned_crossings_are_excluded_from_rust_crossings(self):
        osm = {
            "elements": [
                {"type": "node", "id": 1, "lat": 40.0100, "lon": -105.2700},
                {"type": "node", "id": 2, "lat": 40.0100, "lon": -105.2690, "tags": {"highway": "traffic_signals"}},
                {"type": "node", "id": 3, "lat": 40.0100, "lon": -105.2680},
                {"type": "node", "id": 4, "lat": 40.0100, "lon": -105.2670, "tags": {"highway": "traffic_signals"}},
                {"type": "way", "id": 600, "nodes": [1, 2, 3], "tags": {"highway": "residential", "name": "Main St"}},
                # One-way dead-end sink stub leading to crossing node 4 (pruned by SCC filter)
                {"type": "way", "id": 601, "nodes": [3, 4], "tags": {"highway": "residential", "oneway": "yes", "name": "One-Way Trap"}},
            ]
        }
        rust_g, _py_g = self._build_both_python_and_rust(osm)
        crossing_ids = {c["id"] for c in rust_g.crossings()}
        self.assertIn(2, crossing_ids)
        self.assertNotIn(4, crossing_ids)

    def test_python_rust_parity_arterial_sidewalk_and_2x_major_intersection(self):
        # Sheridan (N-S, 45 mph primary) intersecting 120th (E-W, 50 mph primary),
        # plus a parallel sidewalk 10m east of Sheridan.
        osm = {
            "elements": [
                {"type": "node", "id": 1, "lat": 39.9140, "lon": -105.0530},
                {"type": "node", "id": 2, "lat": 39.9150, "lon": -105.0530, "tags": {"highway": "traffic_signals"}},
                {"type": "node", "id": 3, "lat": 39.9160, "lon": -105.0530},
                {"type": "node", "id": 4, "lat": 39.9150, "lon": -105.0545},
                {"type": "node", "id": 5, "lat": 39.9150, "lon": -105.0515},
                # Parallel sidewalk 10m east of Sheridan (~0.00012 deg lon)
                {"type": "node", "id": 10, "lat": 39.9140, "lon": -105.05288},
                {"type": "node", "id": 11, "lat": 39.9150, "lon": -105.05288},
                {"type": "node", "id": 12, "lat": 39.9160, "lon": -105.05288},
                {
                    "type": "way",
                    "id": 200,
                    "nodes": [1, 2, 3],
                    "tags": {
                        "highway": "primary",
                        "name": "Sheridan Boulevard",
                        "lanes": "4",
                        "maxspeed": "45 mph",
                        "cycleway:right": "lane",
                    },
                },
                {
                    "type": "way",
                    "id": 201,
                    "nodes": [4, 2, 5],
                    "tags": {
                        "highway": "primary",
                        "name": "West 120th Avenue",
                        "lanes": "4",
                        "maxspeed": "50 mph",
                        "cycleway:right": "lane",
                    },
                },
                {
                    "type": "way",
                    "id": 202,
                    "nodes": [10, 11, 12],
                    "tags": {
                        "highway": "footway",
                        "footway": "sidewalk",
                        "name": "Sheridan Sidewalk",
                    },
                },
                {
                    "type": "way",
                    "id": 203,
                    "nodes": [2, 11],
                    "tags": {"highway": "footway", "footway": "crossing"},
                },
            ]
        }
        rust_g, py_g = self._build_both_python_and_rust(osm)

        # Verify crossing icon at Sheridan & 120th is 2x major -> poor (red)
        rust_crossings = rust_g.crossings()
        self.assertEqual(len(rust_crossings), 1)
        self.assertEqual(rust_crossings[0]["severity"], "poor")
        self.assertEqual(rust_crossings[0]["quality_color"], "#ff1744")
        self.assertEqual(rust_crossings[0]["major_road_count"], 2)
        self.assertEqual(rust_crossings[0]["max_speed_mph"], 50)

        # Verify arterial-adjacent sidewalk gets caution (orange) and speed_mph=45 in BOTH engines
        rust_sw = rust_g.inspect_edge(39.9145, -105.05288, dict(graph_cache.DEFAULT_WEIGHTS))
        self.assertIsNotNone(rust_sw)
        self.assertEqual(rust_sw["type"], "sidewalk")
        self.assertTrue(rust_sw["arterial_adjacent"])
        self.assertEqual(rust_sw["speed_mph"], 45)
        self.assertEqual(rust_sw["quality"], "caution")
        self.assertEqual(rust_sw["quality_color"], "#ff7a00")

        # Verify Python graph matches Rust on the sidewalk edge
        py_sw_edge = py_g.get_edge_data(10, 11)
        self.assertIsNotNone(py_sw_edge)
        self.assertTrue(py_sw_edge["arterial_adjacent"])
        self.assertEqual(py_sw_edge["speed_mph"], 45)
        py_mult, _ = router.edge_cost_components(py_sw_edge, graph_cache.DEFAULT_WEIGHTS)
        self.assertAlmostEqual(py_mult, rust_sw["multiplier"], places=5)
        self.assertEqual(router.compute_edge_quality(py_sw_edge), ("caution", "#ff7a00"))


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
