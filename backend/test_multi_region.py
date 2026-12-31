import unittest

import networkx as nx

import app as router
import sync_gis_data


class MultiRegionContractTests(unittest.TestCase):
    def setUp(self):
        self.client = router.app.test_client()
        self.original_graphs = dict(router.graphs_by_region)
        self.original_statuses = dict(router.graph_build_statuses)
        router.graphs_by_region.clear()
        router.graph_build_statuses.clear()

        # Build a single connected unified graph spanning Boulder -> corridor -> Broomfield
        graph = nx.DiGraph()
        graph.add_node("boulder_start", lat=40.015, lon=-105.24)
        graph.add_node("boulder_end", lat=40.016, lon=-105.239)
        graph.add_node("corridor_mid", lat=39.970, lon=-105.175)
        graph.add_node("broomfield_start", lat=39.94, lon=-105.075)
        graph.add_node("broomfield_end", lat=39.941, lon=-105.074)
        for u, v, length in [
            ("boulder_start", "boulder_end", 100.0),
            ("boulder_end", "corridor_mid", 6000.0),
            ("corridor_mid", "broomfield_start", 8000.0),
            ("broomfield_start", "broomfield_end", 100.0),
        ]:
            graph.add_edge(u, v, length=length, type="residential", is_major=False, tags={})
            graph.add_edge(v, u, length=length, type="residential", is_major=False, tags={})
        router.region_graphs.register_node_index(graph)
        for region_id in [router.UNIFIED_GRAPH_ID, "boulder", "broomfield"]:
            router.graphs_by_region[region_id] = graph
            router.graph_build_statuses[region_id] = {**router.get_default_build_status(), "state": "ready"}

    def tearDown(self):
        router.graphs_by_region.clear()
        router.graphs_by_region.update(self.original_graphs)
        router.graph_build_statuses.clear()
        router.graph_build_statuses.update(self.original_statuses)

    def route(self, start, end, region=None, waypoints=None, weights=None):
        payload = {
            "start_lat": start[0], "start_lon": start[1],
            "end_lat": end[0], "end_lon": end[1],
            "waypoints": waypoints or [],
            "weights": weights or router.DEFAULT_WEIGHTS,
        }
        if region is not None:
            payload["region"] = region
        return self.client.post("/api/route", json=payload)

    def test_outside_coordinate_has_no_fallback(self):
        self.assertIsNone(router.find_region_for_coordinate(0, 0))

    def test_corridor_coordinate_resolves_to_unified_region(self):
        # Davidson Mesa / US-36 Bikeway corridor between Boulder and Broomfield
        self.assertEqual(router.find_region_for_coordinate(39.970, -105.175), router.UNIFIED_GRAPH_ID)

    def test_overlapping_region_bboxes_resolve_to_most_specific_region(self):
        # Louisville & Lafayette, Superior, Erie, and Westminster overlap Broomfield's larger bbox.
        self.assertEqual(router.find_region_for_coordinate(40.015, -105.24), "boulder")
        self.assertEqual(router.find_region_for_coordinate(39.94, -105.075), "broomfield")
        self.assertEqual(router.find_region_for_coordinate(39.978, -105.132), "louisville_lafayette")
        self.assertEqual(router.find_region_for_coordinate(39.994, -105.090), "louisville_lafayette")
        self.assertEqual(router.find_region_for_coordinate(39.952, -105.168), "superior")
        self.assertEqual(router.find_region_for_coordinate(40.025, -105.050), "erie")
        self.assertEqual(router.find_region_for_coordinate(39.895, -105.055), "westminster")
        # East Denver Metro and North Front Range named regions
        self.assertEqual(router.find_region_for_coordinate(39.7294, -104.8319), "aurora")
        self.assertEqual(router.find_region_for_coordinate(39.8855, -104.9811), "thornton_northglenn")
        self.assertEqual(router.find_region_for_coordinate(39.9853, -104.8206), "brighton_commerce_city")
        self.assertEqual(router.find_region_for_coordinate(40.1672, -105.1019), "longmont")
        self.assertEqual(router.find_region_for_coordinate(40.3978, -105.0750), "loveland_berthoud")
        self.assertEqual(router.find_region_for_coordinate(40.3083, -105.0811), "loveland_berthoud")
        # Existing overlapping south/west neighbors stay intact
        self.assertEqual(router.find_region_for_coordinate(39.617, -104.915), "greenwood_village")
        self.assertEqual(router.find_region_for_coordinate(39.745, -104.990), "denver")

    def test_east_denver_and_north_front_range_gis_normalizers(self):
        geom = {"type": "LineString", "coordinates": [[-104.83, 39.73], [-104.82, 39.73]]}
        # Aurora trail + sidewalk rule + hard surface
        aurora_trail = sync_gis_data.normalize_aurora_trail({
            "geometry": geom,
            "properties": {"NAME": "High Line Canal Trail", "SURFACE": "CONC", "TYPE": "TRAIL", "STATUS": "Existing"},
        })
        self.assertEqual(aurora_trail["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(aurora_trail["properties"]["SOURCE_REGION"], "aurora")
        self.assertIsNone(sync_gis_data.normalize_aurora_trail({
            "geometry": geom,
            "properties": {"NAME": "Future Trail", "SURFACE": "CONC", "TYPE": "TRAIL", "STATUS": "Proposed"},
        }))
        aurora_sw = sync_gis_data.normalize_aurora_trail({
            "geometry": geom,
            "properties": {"NAME": "Iliff Sidewalk", "SURFACE": "CONC", "TYPE": "SDWLK", "STATUS": "Existing"},
        })
        self.assertEqual(aurora_sw["properties"]["FACILITYTYPE"], "Sidewalk")
        self.assertEqual(aurora_sw["properties"]["SOURCE_TRAIL_TYPE"], "detached sidewalk")
        aurora_unpaved = sync_gis_data.normalize_aurora_trail({
            "geometry": geom,
            "properties": {"NAME": "Natural Trail", "SURFACE": "SOFT", "TYPE": "TRAIL", "STATUS": "Existing"},
        })
        self.assertEqual(aurora_unpaved["properties"]["FACILITYTYPE"], "Soft Surface Trail")

        # Thornton bike lane + soft surface trail
        thornton_stress, thornton_off = sync_gis_data.normalize_thornton_trail({
            "geometry": geom,
            "properties": {"NAME": "104th Bike Lane", "STATUS": "EXIST", "SUBTYPE": "BIKE", "SURFACE": "ASPH"},
        })
        self.assertIsNotNone(thornton_stress)
        self.assertIsNone(thornton_off)
        self.assertEqual(thornton_stress["properties"]["FACILITYTYPE"], "On-Street Bike Lane")
        self.assertEqual(thornton_stress["properties"]["SOURCE_REGION"], "thornton")

        t_s2, t_off2 = sync_gis_data.normalize_thornton_trail({
            "geometry": geom,
            "properties": {"NAME": "Big Dry Creek Soft Trail", "STATUS": "EXIST", "SUBTYPE": "TRAIL", "SURFACE": "DIRT"},
        })
        self.assertIsNone(t_s2)
        self.assertEqual(t_off2["properties"]["FACILITYTYPE"], "Soft Surface Trail")

        # Longmont bicycle LTS + facility
        longmont_stress, longmont_off = sync_gis_data.normalize_longmont_bicycle({
            "geometry": {"type": "LineString", "coordinates": [[-105.10, 40.17], [-105.09, 40.17]]},
            "properties": {"Status": "Existing", "CurrentFacilityType": "Protected Bike Lane", "LTS_Score": 1, "STREETNAME": "Main St"},
        })
        self.assertIsNotNone(longmont_stress)
        self.assertIsNone(longmont_off)
        self.assertEqual(longmont_stress["properties"]["FACILITYTYPE"], "Protected Bike Lane")
        self.assertEqual(longmont_stress["properties"]["BIKESTRESS"], "Low")
        self.assertEqual(longmont_stress["properties"]["SOURCE_REGION"], "longmont")

        # Loveland bike lane (accepts complete 'Both' lanes; excludes unresolved 'Gaps' and noncurrent statuses)
        loveland_lane = sync_gis_data.normalize_loveland_bike_lane({
            "geometry": {"type": "LineString", "coordinates": [[-105.07, 40.39], [-105.06, 40.39]]},
            "properties": {"SPEEDLIMIT": 35, "Status": "Both"},
        })
        self.assertEqual(loveland_lane["properties"]["FACILITYTYPE"], "On-Street Bike Lane")
        self.assertEqual(loveland_lane["properties"]["BIKESTRESS"], "Medium")
        self.assertEqual(loveland_lane["properties"]["SOURCE_REGION"], "loveland")
        self.assertIsNone(sync_gis_data.normalize_loveland_bike_lane({
            "geometry": {"type": "LineString", "coordinates": [[-105.07, 40.39], [-105.06, 40.39]]},
            "properties": {"SPEEDLIMIT": 30, "Status": "Gaps"},
        }))
        self.assertIsNone(sync_gis_data.normalize_loveland_bike_lane({
            "geometry": {"type": "LineString", "coordinates": [[-105.07, 40.39], [-105.06, 40.39]]},
            "properties": {"SPEEDLIMIT": 30, "Status": "Proposed"},
        }))
        self.assertIsNone(sync_gis_data.normalize_loveland_bike_lane({
            "geometry": {"type": "LineString", "coordinates": [[-105.07, 40.39], [-105.06, 40.39]]},
            "properties": {"SPEEDLIMIT": 30, "Status": "Retired"},
        }))

        # Lyons trails: unpaved must stay soft-surface + EBIKE=No; paved must be Multi-Use Path + EBIKE=Yes
        lyons_unpaved = sync_gis_data.normalize_lyons_trail({
            "geometry": {"type": "LineString", "coordinates": [[-105.27, 40.22], [-105.26, 40.22]]},
            "properties": {"FEATURE_NA": "Picture Rock", "FEATURE_TY": "Unpaved Trail", "BIKE": "Yes"},
        })
        self.assertEqual(lyons_unpaved["properties"]["FACILITYTYPE"], "Soft Surface Trail")
        self.assertEqual(lyons_unpaved["properties"]["COMFORT_CLASS"], "soft_surface")
        self.assertEqual(lyons_unpaved["properties"]["EBIKE"], "No")
        lyons_paved = sync_gis_data.normalize_lyons_trail({
            "geometry": {"type": "LineString", "coordinates": [[-105.27, 40.22], [-105.26, 40.22]]},
            "properties": {"FEATURE_NA": "St Vrain Trail", "FEATURE_TY": "Paved Trail", "BIKE": "Yes"},
        })
        self.assertEqual(lyons_paved["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(lyons_paved["properties"]["COMFORT_CLASS"], "hard_surface")
        self.assertEqual(lyons_paved["properties"]["EBIKE"], "Yes")

        # Longmont greenway: unnamed emits blank display label; real name survives
        lm_unnamed = sync_gis_data.normalize_longmont_greenway({
            "geometry": {"type": "LineString", "coordinates": [[-105.10, 40.17], [-105.09, 40.17]]},
            "properties": {"TRAIL_TYPE": "Existing", "STREET_NAM": "", "STREET_TYP": ""},
        })
        self.assertEqual(router._format_bike_route_label(lm_unnamed["properties"]["NAME"]), "")
        self.assertEqual(router._format_bike_route_label("Longmont Greenway"), "")
        lm_named = sync_gis_data.normalize_longmont_greenway({
            "geometry": {"type": "LineString", "coordinates": [[-105.10, 40.17], [-105.09, 40.17]]},
            "properties": {"TRAIL_TYPE": "Existing", "STREET_NAM": "ST VRAIN", "STREET_TYP": "GREENWAY"},
        })
        self.assertEqual(router._format_bike_route_label(lm_named["properties"]["NAME"]), "St Vrain Greenway")

        # Adams County bike route LTS mapping
        adams_route = sync_gis_data.normalize_adams_county_bike_route({
            "geometry": geom,
            "properties": {"ROUTENAME": "104th Ave", "LTS": 3, "SPEED": 35},
        })
        self.assertEqual(adams_route["properties"]["BIKESTRESS"], "Medium")
        self.assertEqual(adams_route["properties"]["SOURCE_REGION"], "adams_county")

        # Locality regression: Central Park / Northfield stays Denver, Commerce City stays Commerce City, Niwot stays Boulder
        self.assertEqual(router.infer_front_range_city(39.782, -104.892), "Denver")
        self.assertEqual(router.infer_front_range_city(39.8083, -104.9339), "Commerce City")
        self.assertEqual(router.infer_front_range_city(39.88, -104.78), "Commerce City")
        self.assertEqual(router._PLAYGROUND_CITY_TO_REGION["niwot"], "boulder")
        self.assertEqual(router._infer_playground_region(40.100, -105.170), "boulder")

        # Playground city-to-region inference stays bbox-gated and playground normalizers emit canonical PLAYTYPE
        aurora_pg = sync_gis_data.normalize_aurora_playground({
            "geometry": {"type": "Point", "coordinates": [-104.8319, 39.7294]},
            "properties": {"OBJECTID": 1, "SITE_NAME": "Utah Park", "SUBTYPE": "Playground 2-5 YO"},
        })
        self.assertEqual(aurora_pg["properties"]["PLAYTYPE"], "Park Playground")
        northglenn_pg = sync_gis_data.normalize_northglenn_playground({
            "geometry": {"type": "Point", "coordinates": [-104.9811, 39.8855]},
            "properties": {"OBJECTID": 2, "PLAYGROUND_TYPE": "Ages 2-5", "NOTES": "E.B. Rains Jr. Memorial Park"},
        })
        self.assertEqual(northglenn_pg["properties"]["PLAYTYPE"], "Park Playground")
        self.assertEqual(router._infer_playground_region(39.7294, -104.8319, source_region="aurora"), "aurora")
        self.assertEqual(router._infer_playground_region(39.8855, -104.9811, source_region="thornton_northglenn"), "thornton_northglenn")
        self.assertEqual(router._infer_playground_region(39.84, -104.90, tags={"addr:city": "Commerce City"}), "brighton_commerce_city")
        self.assertEqual(router._infer_playground_region(39.985, -104.82, source_region="adams_county"), "brighton_commerce_city")
        self.assertEqual(router._infer_playground_region(40.1672, -105.1019, tags={"addr:city": "Longmont"}), "longmont")
        self.assertEqual(router._infer_playground_region(40.3978, -105.0750, tags={"addr:city": "Loveland"}), "loveland_berthoud")

    def test_each_named_region_routes_and_preserves_region_label(self):
        for region_id, start in [("boulder", (40.015, -105.24)), ("broomfield", (39.94, -105.075))]:
            response = self.route(start, (start[0] + 0.001, start[1] + 0.001), region_id)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["region"], region_id)

    def test_cross_region_route_succeeds_on_unified_graph(self):
        response = self.route((40.015, -105.24), (39.94, -105.075), "boulder")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["region"], router.UNIFIED_GRAPH_ID)
        self.assertGreater(body["total_length_meters"], 10000.0)

    def test_cross_region_waypoint_succeeds_on_unified_graph(self):
        response = self.route(
            (40.015, -105.24),
            (40.016, -105.239),
            "boulder",
            waypoints=[
                {"lat": 39.970, "lon": -105.175, "name": "Davidson Mesa", "kind": "stop"},
                {"lat": 39.94, "lon": -105.075, "name": "", "kind": "via"},
            ],
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["region"], router.UNIFIED_GRAPH_ID)
        self.assertEqual(len(body["legs"]), 3)
        self.assertEqual([leg["leg_index"] for leg in body["legs"]], [0, 1, 2])
        self.assertEqual(body["legs"][0]["segment_start"], 0)
        self.assertEqual(body["legs"][-1]["segment_end"], len(body["segments"]))
        for leg in body["legs"]:
            for seg in body["segments"][leg["segment_start"]:leg["segment_end"]]:
                self.assertEqual(seg["leg_index"], leg["leg_index"])

    def test_unsupported_waypoint_is_rejected(self):
        response = self.route(
            (40.015, -105.24),
            (40.016, -105.239),
            "boulder",
            waypoints=[{"lat": 0, "lon": 0, "name": "", "kind": "stop"}],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "unsupported_coordinate")

    def test_invalid_waypoint_schema_and_limit_are_rejected(self):
        legacy_resp = self.route(
            (40.015, -105.24),
            (40.016, -105.239),
            "boulder",
            waypoints=[[40.0155, -105.2395]],
        )
        self.assertEqual(legacy_resp.status_code, 400)
        self.assertEqual(legacy_resp.get_json()["error"]["code"], "invalid_waypoints")

        too_many_resp = self.route(
            (40.015, -105.24),
            (40.016, -105.239),
            "boulder",
            waypoints=[{"lat": 40.0155, "lon": -105.2395, "kind": "via"}] * 26,
        )
        self.assertEqual(too_many_resp.status_code, 400)
        self.assertEqual(too_many_resp.get_json()["error"]["code"], "invalid_waypoints")

    def test_invalid_region_name_is_rejected(self):
        response = self.route((40.015, -105.24), (40.016, -105.239), "unknown_city")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "invalid_region")

    def test_legacy_region_param_allows_routing_into_other_area(self):
        response = self.route((40.015, -105.24), (40.016, -105.239), "broomfield")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["region"], "boulder")

    def test_request_weights_do_not_mutate_graph(self):
        graph = router.graphs_by_region["boulder"]
        before = dict(graph["boulder_start"]["boulder_end"])
        response = self.route(
            (40.015, -105.24),
            (40.016, -105.239),
            "boulder",
            weights={**router.DEFAULT_WEIGHTS, "residential": 9.0},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(graph["boulder_start"]["boulder_end"], before)

    def test_region_health_reports_unavailable_when_graph_missing(self):
        router.graphs_by_region.pop(router.UNIFIED_GRAPH_ID)
        router.graphs_by_region.pop("broomfield")
        router.graph_build_statuses["broomfield"] = {**router.get_default_build_status(), "state": "error", "error": "fixture"}
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(self.client.get("/api/health?region=broomfield").status_code, 503)

    def test_broomfield_trail_normalization_filters_and_maps_fields(self):
        base = {
            "geometry": {"type": "LineString", "coordinates": [[-105.05, 39.95], [-105.04, 39.96]]},
            "properties": {"STATUS": "EXISTING", "BAT_BIKE": "Yes", "TRAIL_TYPE": "Soft Surface Trail", "BAT_SURTYPE": "SoftSurface", "SITE_NAME": "Test Trail"},
        }
        normalized = sync_gis_data.normalize_broomfield_trail(base)
        self.assertEqual(normalized["properties"]["FACILITYTYPE"], "Soft Surface Trail")
        self.assertEqual(normalized["properties"]["COMFORT_CLASS"], "soft_surface")

        planned = {**base, "properties": {**base["properties"], "STATUS": "PLANNED"}}
        prohibited = {**base, "properties": {**base["properties"], "BAT_BIKE": "No"}}
        driveway = {**base, "properties": {**base["properties"], "TRAIL_TYPE": "Driveway"}}
        self.assertIsNone(sync_gis_data.normalize_broomfield_trail(planned))
        self.assertIsNone(sync_gis_data.normalize_broomfield_trail(prohibited))
        self.assertIsNone(sync_gis_data.normalize_broomfield_trail(driveway))

    def test_bike_edge_direction_honors_oneway_without_bicycle_exception(self):
        tags = {
            "highway": "residential",
            "name": "Grandview Avenue",
            "oneway": "yes",
        }
        self.assertEqual(router._bike_edge_direction(tags, "residential"), "forward")

    def test_bike_edge_direction_allows_explicit_bicycle_contraflow(self):
        tags = {
            "highway": "residential",
            "oneway": "yes",
            "cycleway": "opposite_lane",
        }
        self.assertEqual(router._bike_edge_direction(tags, "residential"), "both")

    def test_bike_edge_direction_allows_gis_contraflow_facility(self):
        tags = {
            "highway": "residential",
            "oneway": "yes",
            "cycleway": "shared_lane",
        }
        self.assertEqual(router._bike_edge_direction(tags, "residential", "Contra Flow Bike Lane"), "both")

    def test_nearby_contraflow_facility_is_detected(self):
        nodes = {
            "a": {"lat": 40.0170, "lon": -105.2782},
            "b": {"lat": 40.0180, "lon": -105.2786},
        }
        index = router.SpatialGridIndex(cell_size=0.001)
        index.add_segment(
            40.0170,
            -105.27825,
            40.0180,
            -105.27865,
            1,
            {"FACILITYTYPE": "Contra Flow Bike Lane"},
        )
        self.assertTrue(
            router.has_nearby_stress_facility_for_edge(
                "a", "b", nodes, index, "Contra Flow Bike Lane"
            )
        )

    def test_bike_edge_direction_honors_reverse_oneway(self):
        tags = {"highway": "service", "oneway": "-1"}
        self.assertEqual(router._bike_edge_direction(tags, "residential"), "reverse")

    def test_sidewalk_with_bicycle_yes_is_not_separated_path(self):
        tags = {"highway": "footway", "footway": "sidewalk", "bicycle": "yes", "surface": "concrete"}
        infra_type, _ = router.get_way_class_and_multiplier(tags, router.DEFAULT_WEIGHTS)
        self.assertEqual(infra_type, "sidewalk")

    def test_non_sidewalk_path_with_bicycle_yes_is_separated_path(self):
        tags = {"highway": "path", "bicycle": "yes", "surface": "paved"}
        infra_type, _ = router.get_way_class_and_multiplier(tags, router.DEFAULT_WEIGHTS)
        self.assertEqual(infra_type, "separated_path")

    def test_paved_or_segregated_path_without_bicycle_tag_is_separated_path(self):
        for tags in [
            {"highway": "path", "segregated": "no", "surface": "concrete"},
            {"highway": "path", "surface": "paved"},
        ]:
            infra_type, _ = router.get_way_class_and_multiplier(tags, router.DEFAULT_WEIGHTS)
            self.assertEqual(infra_type, "separated_path")

        no_bike = {"highway": "path", "surface": "concrete", "bicycle": "no"}
        infra_type, _ = router.get_way_class_and_multiplier(no_bike, router.DEFAULT_WEIGHTS)
        self.assertEqual(infra_type, "blocked")

    def test_match_stress_merges_layered_stress_and_facility_features(self):
        nodes = {
            "a": {"lat": 39.9200, "lon": -105.0530},
            "b": {"lat": 39.9210, "lon": -105.0530},
        }
        index = router.SpatialGridIndex(cell_size=0.001)
        index.add_segment(39.9200, -105.05301, 39.9210, -105.05301, 1, {"BIKESTRESS": "High", "FACILITYTYPE": "None"})
        index.add_segment(39.9200, -105.05304, 39.9210, -105.05304, 2, {"BIKESTRESS": "None", "FACILITYTYPE": "On-Street Bike Lane"})
        stress, facility = router.match_stress_for_edge("a", "b", nodes, index)
        self.assertEqual(stress, "High")
        self.assertEqual(facility, "On-Street Bike Lane")

    def test_broomfield_stress_normalizers_map_canonical_fields(self):
        geom = {"type": "LineString", "coordinates": [[-105.05, 39.92], [-105.05, 39.93]]}
        arterial = sync_gis_data.normalize_broomfield_street_stress({
            "geometry": geom,
            "properties": {"FUNCTIONAL_CLASS": "Major Arterial", "FULL_STREETNAME": "Sheridan Blvd"},
        })
        self.assertEqual(arterial["properties"]["BIKESTRESS"], "High")
        self.assertEqual(arterial["properties"]["FACILITYTYPE"], "None")

        local = sync_gis_data.normalize_broomfield_street_stress({
            "geometry": geom,
            "properties": {"FUNCTIONAL_CLASS": "Local", "FULL_STREETNAME": "Ash St"},
        })
        self.assertEqual(local["properties"]["BIKESTRESS"], "Low")

        parking = sync_gis_data.normalize_broomfield_street_stress({
            "geometry": geom,
            "properties": {"FUNCTIONAL_CLASS": "Parking Lot"},
        })
        self.assertIsNone(parking)

        existing_lane = sync_gis_data.normalize_broomfield_bike_lane({
            "geometry": geom,
            "properties": {"Trail_Type": "On-street Bike Lane", "Trail_Status": "Existing Lane"},
        })
        self.assertEqual(existing_lane["properties"]["FACILITYTYPE"], "On-Street Bike Lane")

        proposed_lane = sync_gis_data.normalize_broomfield_bike_lane({
            "geometry": geom,
            "properties": {"Trail_Type": "On-street Bike Lane", "Trail_Status": "Proposed Lane"},
        })
        self.assertIsNone(proposed_lane)

        low_stress = sync_gis_data.normalize_broomfield_low_stress_onstreet({
            "geometry": geom,
            "properties": {"Type": "On-Street Bike"},
        })
        self.assertEqual(low_stress["properties"]["BIKESTRESS"], "Low")
        self.assertEqual(low_stress["properties"]["FACILITYTYPE"], "Designated Bike Route")

    def test_arterial_stoplight_crossing_incurs_wait_penalty_vs_underpass(self):
        arterial_signal = {
            "length": 15.0,
            "type": "crossing_safe",
            "way_id": None,
            "tags": {},
        }
        quiet_crossing = {
            "length": 15.0,
            "type": "crossing_safe",
            "way_id": 12345,
            "tags": {},
        }
        _, arterial_cost = router.edge_cost_components(arterial_signal, router.DEFAULT_WEIGHTS)
        _, quiet_cost = router.edge_cost_components(quiet_crossing, router.DEFAULT_WEIGHTS)
        self.assertGreater(arterial_cost, quiet_cost + 80.0)

    def test_gis_source_priority_city_beats_county_beats_regional(self):
        nodes = {
            "a": {"lat": 39.9750, "lon": -105.1320},
            "b": {"lat": 39.9760, "lon": -105.1320},
        }
        # County BLTS is closer (1m), City GIS is farther (6m) — City must still win!
        stress_index = router.SpatialGridIndex(cell_size=0.001)
        stress_index.add_segment(
            39.9750, -105.13201, 39.9760, -105.13201, 1,
            {"BIKESTRESS": "High", "FACILITYTYPE": "None", "SOURCE_PRIORITY": 20},
        )
        stress_index.add_segment(
            39.9750, -105.13206, 39.9760, -105.13206, 2,
            {"BIKESTRESS": "Low", "FACILITYTYPE": "Designated Bike Route", "SOURCE_PRIORITY": 10},
        )
        stress_index.add_segment(
            39.9750, -105.13200, 39.9760, -105.13200, 3,
            {"BIKESTRESS": "Medium", "FACILITYTYPE": "On-Street Bike Lane", "SOURCE_PRIORITY": 30},
        )
        stress, facility = router.match_stress_for_edge("a", "b", nodes, stress_index)
        self.assertEqual(stress, "Low")
        self.assertEqual(facility, "Designated Bike Route")

        # When only County (20) and DRCOG (30) overlap, County beats DRCOG even if DRCOG is closer.
        off_index = router.SpatialGridIndex(cell_size=0.001)
        off_index.add_segment(
            39.9750, -105.13200, 39.9760, -105.13200, 1,
            {"FACILITYTYPE": "Soft Surface Trail", "BICYCLES": "Yes", "EBIKE": "Yes", "SOURCE_PRIORITY": 30},
        )
        off_index.add_segment(
            39.9750, -105.13205, 39.9760, -105.13205, 2,
            {"FACILITYTYPE": "Multi-Use Path", "BICYCLES": "Yes", "EBIKE": "No", "SOURCE_PRIORITY": 20},
        )
        off_type, bikes, ebike = router.match_offstreet_for_edge("a", "b", nodes, off_index)
        self.assertEqual(off_type, "Multi-Use Path")
        self.assertEqual(bikes, "Yes")
        self.assertEqual(ebike, "No")

    def test_regional_gis_normalizers_emit_canonical_properties_and_priorities(self):
        geom = {"type": "LineString", "coordinates": [[-105.13, 39.97], [-105.13, 39.98]]}
        bc_arterial = sync_gis_data.normalize_boulder_county_street_blts({
            "geometry": geom,
            "properties": {"FEATURETYPECODE": "A25", "SPEEDLIMIT": 45, "LABELNAME": "South Boulder Rd"},
        })
        self.assertEqual(bc_arterial["properties"]["BIKESTRESS"], "High")
        self.assertEqual(bc_arterial["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_COUNTY)

        bc_local = sync_gis_data.normalize_boulder_county_street_blts({
            "geometry": geom,
            "properties": {"FEATURETYPECODE": "A40", "SPEEDLIMIT": 25, "LABELNAME": "Spruce St"},
        })
        self.assertEqual(bc_local["properties"]["BIKESTRESS"], "Low")

        s_feat, o_feat = sync_gis_data.normalize_boulder_county_bikelinks({
            "geometry": geom,
            "properties": {"BIKELINKSCLASS": 3, "LOCATION": "Louisville"},
        })
        self.assertIsNone(s_feat)
        self.assertEqual(o_feat["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(o_feat["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_COUNTY)

        d_stress, d_off = sync_gis_data.normalize_drcog_facility({
            "geometry": geom,
            "properties": {"status": "EXISTING", "fac_type": "SEPARATED BICYCLE LANE", "name": "Coal Creek", "surface": "PAVED"},
        })
        self.assertIsNone(d_off)
        self.assertEqual(d_stress["properties"]["FACILITYTYPE"], "Protected Bike Lane")
        self.assertEqual(d_stress["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_REGIONAL)

        d_stress2, d_off2 = sync_gis_data.normalize_drcog_facility({
            "geometry": geom,
            "properties": {"status": "EXISTING", "fac_type": "SHARED USE PATH", "name": "Big Dry Creek", "surface": "PAVED"},
        })
        self.assertIsNone(d_stress2)
        self.assertEqual(d_off2["properties"]["FACILITYTYPE"], "Multi-Use Path")

        pg = sync_gis_data.normalize_broomfield_park_playground({
            "geometry": {"type": "Point", "coordinates": [-105.08, 39.92]},
            "properties": {"OBJECTID": 1, "PLACE_NAME": "Community Park", "AMENITIES": "Playground, Restrooms"},
        })
        self.assertEqual(pg["properties"]["PLAYTYPE"], "Park Playground")
        self.assertEqual(pg["properties"]["PROPNAME"], "Community Park")

    def test_denver_corridor_gis_normalizers_and_priority_tiers(self):
        geom = {"type": "LineString", "coordinates": [[-105.00, 39.75], [-104.99, 39.75]]}
        poly = {
            "type": "Polygon",
            "coordinates": [[[-105.00, 39.75], [-104.99, 39.75], [-104.99, 39.76], [-105.00, 39.76], [-105.00, 39.75]]],
        }

        # Denver: Bike Facilities (10) < HIN (12) < Streets (15)
        den_pbl, den_off = sync_gis_data.normalize_denver_bike_facility({
            "geometry": geom,
            "properties": {"STATUS": "Completed", "FACILITY_TYPE_EXISTING": "Protected Bike Lane", "STREET_NAME": "15th St"},
        })
        self.assertIsNone(den_off)
        self.assertEqual(den_pbl["properties"]["FACILITYTYPE"], "Protected Bike Lane")
        self.assertEqual(den_pbl["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_CITY)

        # Existing facility with future-upgrade STATUS='Unfunded' MUST still be kept
        den_upgrade_pbl, den_upgrade_off = sync_gis_data.normalize_denver_bike_facility({
            "geometry": geom,
            "properties": {"STATUS": "Unfunded", "FACILITY_TYPE_EXISTING": "Protected Bike Lane", "STREET_NAME": "Broadway"},
        })
        self.assertIsNone(den_upgrade_off)
        self.assertEqual(den_upgrade_pbl["properties"]["FACILITYTYPE"], "Protected Bike Lane")

        # Purely proposed segment (FACILITY_TYPE_EXISTING='None') MUST be dropped
        den_planned, den_planned_off = sync_gis_data.normalize_denver_bike_facility({
            "geometry": geom,
            "properties": {"STATUS": "60% Design", "FACILITY_TYPE_EXISTING": "None", "STREET_NAME": "Colfax"},
        })
        self.assertIsNone(den_planned)
        self.assertIsNone(den_planned_off)

        den_hin = sync_gis_data.normalize_denver_hin({"geometry": geom, "properties": {"StreetName": "Colfax Ave", "Tier": "1"}})
        self.assertEqual(den_hin["properties"]["BIKESTRESS"], "High")
        self.assertEqual(den_hin["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_CITY_HIN)

        den_st = sync_gis_data.normalize_denver_street_stress({
            "geometry": geom,
            "properties": {"FULLNAME": "E 16th Ave", "VOLCLASS": "LOCAL", "SPEEDLIMIT": 20},
        })
        self.assertEqual(den_st["properties"]["BIKESTRESS"], "Low")
        self.assertEqual(den_st["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_CITY_STREET)

        den_trail = sync_gis_data.normalize_denver_park_trail({
            "geometry": geom,
            "properties": {"TRAIL_NAME": "Cherry Creek Trail", "TYPE_CLASS": "Regional", "SURFACE_TYPE": "Concrete", "WIDTH_FT": 12},
        })
        self.assertEqual(den_trail["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(den_trail["properties"]["WIDTH_FT"], 12)

        den_pg = sync_gis_data.normalize_denver_playground({"geometry": poly, "properties": {"OBJECTID": 10, "LOCATION": "City Park"}})
        self.assertEqual(den_pg["geometry"]["type"], "Point")
        self.assertEqual(den_pg["properties"]["NAME"], "City Park Playground")

        # Westminster
        w_lane = sync_gis_data.normalize_westminster_bike_lane({
            "geometry": geom,
            "properties": {"Name": "Sheridan", "FacilityType": "Buffer Bike Lanes"},
        })
        self.assertEqual(w_lane["properties"]["FACILITYTYPE"], "On-Street Bike Lane")
        w_trail = sync_gis_data.normalize_westminster_trail({
            "geometry": geom,
            "properties": {"TrailName": "Big Dry Creek", "TrailSurface": "Concrete", "Bike": "Yes", "TrailWidth": 10},
        })
        self.assertEqual(w_trail["properties"]["FACILITYTYPE"], "Multi-Use Path")
        w_pg = sync_gis_data.normalize_westminster_playground({"geometry": poly, "properties": {"OBJECTID": 2, "PARK_NAME": "City Park"}})
        self.assertEqual(w_pg["geometry"]["type"], "Point")

        # Arvada
        a_s, a_o = sync_gis_data.normalize_arvada_trail({
            "geometry": geom,
            "properties": {"NAME": "Ralston Creek", "TYPE": "Off Street - Paved", "SURFACE": "Paved", "STATUS": " "},
        })
        self.assertIsNone(a_s)
        self.assertEqual(a_o["properties"]["FACILITYTYPE"], "Multi-Use Path")
        a_uc_s, a_uc_o = sync_gis_data.normalize_arvada_trail({
            "geometry": geom,
            "properties": {"NAME": "Future", "TYPE": "Off Street - Paved", "SURFACE": "Paved", "STATUS": "UNDER CONSTRUCTION"},
        })
        self.assertIsNone(a_uc_s)
        self.assertIsNone(a_uc_o)

        # Lakewood + Wheat Ridge + Erie
        lw_lane = sync_gis_data.normalize_lakewood_onstreet({
            "geometry": geom,
            "properties": {"RoadName": "W 13th Ave", "BikeFacilityType": "Separated Bike Lane"},
        })
        self.assertEqual(lw_lane["properties"]["FACILITYTYPE"], "Protected Bike Lane")
        wr_trail = sync_gis_data.normalize_wheat_ridge_trail({
            "geometry": geom,
            "properties": {"name": "Clear Creek Trail", "surface": "asphalt"},
        })
        self.assertEqual(wr_trail["properties"]["FACILITYTYPE"], "Multi-Use Path")
        e_s, e_o = sync_gis_data.normalize_erie_trail({
            "geometry": geom,
            "properties": {"NAME": "Coal Creek Trail", "TRAIL_TYPE_ER": "SPINE", "SURFTYPE": "CRUSHER FINES", "TRAILSTATUS_ER": "Existing"},
        })
        self.assertIsNone(e_s)
        self.assertEqual(e_o["properties"]["FACILITYTYPE"], "Soft Surface Trail")

        # JeffCo + Adams County + DRCOG HIN
        jc_s, jc_o = sync_gis_data.normalize_jeffco_bike_network({
            "geometry": geom,
            "properties": {"STATUS": "EXISTING", "FACILITY_TYPE": "BIKE LANE", "FACILITY_DETAIL": "PROTECTED", "BIKEWAY_NAME": "W 44th"},
        })
        self.assertIsNone(jc_o)
        self.assertEqual(jc_s["properties"]["FACILITYTYPE"], "Protected Bike Lane")
        self.assertEqual(jc_s["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_COUNTY)

        jc_hike = sync_gis_data.normalize_jeffco_open_space_trail({
            "geometry": geom,
            "properties": {"TRAIL_NAME": "Hiker Only", "USE_TYPE": "Hike Only"},
        })
        self.assertEqual(jc_hike["properties"]["BICYCLES"], "No")

        ad_trail = sync_gis_data.normalize_adams_county_trail({
            "geometry": geom,
            "properties": {"NAME": "Clear Creek", "SURFACE": "Concrete", "STATUS": "Existing"},
        })
        self.assertEqual(ad_trail["properties"]["FACILITYTYPE"], "Multi-Use Path")
        drcog_hin = sync_gis_data.normalize_drcog_hin({"geometry": geom, "properties": {"NAME": "Federal Blvd", "CRIT_COR": "Y"}})
        self.assertEqual(drcog_hin["properties"]["BIKESTRESS"], "High")
        self.assertEqual(drcog_hin["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_REGIONAL_HIN)

    def test_autocomplete_viewport_boost_and_spatial_clustering(self):
        records = [
            {"id": "b1", "name": "Community Park", "type": "park", "lat": 40.020, "lng": -105.250, "source": "osm"},
            {"id": "b2", "name": "Community Park", "type": "park", "lat": 40.0205, "lng": -105.2502, "source": "osm"},
            {"id": "br1", "name": "Community Park", "type": "park", "lat": 39.919, "lng": -105.086, "source": "osm"},
        ]
        # Distinct towns must not merge into a midpoint, and viewport near Broomfield ranks Broomfield first
        broomfield_ranked = router.aggregate_place_records(records, "community park", 5, ref_coord=(39.92, -105.08))
        self.assertEqual(len(broomfield_ranked), 2)
        self.assertEqual(broomfield_ranked[0]["id"], "br1")
        self.assertAlmostEqual(broomfield_ranked[0]["lat"], 39.919, places=3)

        boulder_ranked = router.aggregate_place_records(records, "community park", 5, ref_coord=(40.02, -105.25))
        self.assertEqual(len(boulder_ranked), 2)
        self.assertIn(boulder_ranked[0]["id"], {"b1", "b2"})

    def test_opl_tag_decoding_handles_osmium_hex_escapes(self):
        import sync_osm_data
        decoded = sync_osm_data._decode_opl_tags("Tname=Standley%20%Lake%20%Library,note=Erie%20%Community%20%Center%2c%%20%CO")
        self.assertEqual(decoded["name"], "Standley Lake Library")
        self.assertEqual(decoded["note"], "Erie Community Center, CO")

    def test_private_paved_path_without_bicycle_override_stays_sidewalk(self):
        private_cart_path = {"highway": "path", "surface": "concrete", "access": "private"}
        infra_type, _ = router.get_way_class_and_multiplier(private_cart_path, router.DEFAULT_WEIGHTS)
        self.assertEqual(infra_type, "sidewalk")

        private_with_bike_yes = {"highway": "path", "surface": "concrete", "access": "private", "bicycle": "yes"}
        infra_type2, _ = router.get_way_class_and_multiplier(private_with_bike_yes, router.DEFAULT_WEIGHTS)
        self.assertEqual(infra_type2, "separated_path")

    def test_node_grid_index_finds_exact_nearest_node_across_rings(self):
        g = nx.DiGraph()
        # Query near (40.0001, -105.0001): far corner of ring 0 vs close node across East-West cell boundary
        g.add_node("far_same_cell", lat=40.0019, lon=-105.0019)
        g.add_node("closer_two_cells_east", lat=40.0001, lon=-104.9979)
        idx = router.NodeGridIndex(g, cell_size=0.002)
        nearest, _ = idx.find_nearest(40.0001, -105.0001)
        self.assertEqual(nearest, "closer_two_cells_east")

    def test_update_graph_weights_preserves_arterial_signal_wait_cost(self):
        g = nx.DiGraph()
        g.add_edge("a", "b", length=15.0, type="crossing_safe", way_id=None, tags={})
        g.add_edge("c", "d", length=15.0, type="crossing_safe", way_id=99, tags={})
        router.update_graph_weights(g, router.DEFAULT_WEIGHTS)
        self.assertAlmostEqual(g["a"]["b"]["weight"], 15.0 + router.ARTERIAL_SIGNAL_WAIT_METERS, places=2)
        self.assertAlmostEqual(g["c"]["d"]["weight"], 15.0, places=2)

    def test_invalid_route_weights_return_structured_400(self):
        response = self.route(
            (40.015, -105.24),
            (40.016, -105.239),
            "boulder",
            weights={"offstreet_soft_surface": "invalid"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "invalid_weights")

    def test_point_far_from_loaded_network_is_rejected(self):
        # Inside UNIFIED_SERVICE_BBOX, but far (>1.5km) from every node in our tiny fixture graph
        response = self.route((39.881, -105.299), (40.016, -105.239))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "unsupported_coordinate")

    def test_arcgis_helper_rejects_error_bodies_and_bad_shapes(self):
        from unittest.mock import patch
        with patch("sync_gis_data.request_json", return_value={"error": {"code": 400, "message": "Invalid field"}}):
            with self.assertRaises(RuntimeError):
                sync_gis_data.fetch_arcgis_geojson_pages("https://example.invalid/query")
        with patch("sync_gis_data.request_json", return_value={"unexpected": True}):
            with self.assertRaises(RuntimeError):
                sync_gis_data.fetch_arcgis_geojson_pages("https://example.invalid/query")
        with patch("sync_gis_data.request_json", return_value={"type": "FeatureCollection", "features": []}):
            self.assertEqual(sync_gis_data.fetch_arcgis_geojson_pages("https://example.invalid/query"), [])

    def test_front_range_city_inference_and_autocomplete_subtitles(self):
        self.assertEqual(router.infer_front_range_city(40.0150, -105.2705), "Boulder")
        self.assertEqual(router.infer_front_range_city(39.9191, -105.0692), "Broomfield")
        self.assertEqual(router.infer_front_range_city(39.9712, -105.1309), "Louisville")
        self.assertEqual(router.infer_front_range_city(39.9933, -105.1133), "Lafayette")
        self.assertEqual(router.infer_front_range_city(39.9460, -105.1620), "Superior")
        self.assertEqual(router.infer_front_range_city(40.0503, -105.0500), "Erie")
        self.assertEqual(router.infer_front_range_city(39.8850, -105.0720), "Westminster")
        self.assertEqual(router.infer_front_range_city(40.0744, -105.2013), "Gunbarrel")
        self.assertEqual(router.infer_front_range_city(40.0950, -105.1700), "Niwot")
        self.assertEqual(router.infer_front_range_city(39.9191, -105.0692, tags={"addr:city": "Custom Town"}), "Custom Town")
        self.assertIsNone(router.infer_front_range_city(0.0, 0.0))

        records = [
            {"id": "br1", "name": "Community Park", "type": "park", "lat": 39.9191, "lng": -105.0692, "source": "osm"},
            {"id": "lv1", "name": "Community Park", "type": "park", "lat": 39.9712, "lng": -105.1309, "source": "osm"},
        ]
        ranked = router.aggregate_place_records(records, "community park", 5, ref_coord=(39.92, -105.07))
        self.assertEqual(len(ranked), 2)
        self.assertEqual(ranked[0]["city"], "Broomfield")
        self.assertEqual(ranked[0]["subtitle"], "Park · Broomfield")
        self.assertEqual(ranked[1]["city"], "Louisville")
        self.assertEqual(ranked[1]["subtitle"], "Park · Louisville")

    def test_sync_places_preserves_addr_city_through_autocomplete_boundary(self):
        import os
        import sys
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from tools import sync_places

        # Address-only elements with addr:city but no place tag must still be excluded.
        excluded = sync_places.element_payload({
            "type": "node",
            "id": 1001,
            "lat": 39.9191,
            "lon": -105.0692,
            "tags": {"name": "Address Only", "addr:city": "Custom Town"},
        })
        self.assertIsNone(excluded)

        # Ingested OSM places preserve addr:city and override coordinate inference in autocomplete.
        payload = sync_places.element_payload({
            "type": "node",
            "id": 1002,
            "lat": 39.9191,
            "lon": -105.0692,
            "tags": {"name": "Community Park", "leisure": "park", "addr:city": "Custom Town"},
        })
        self.assertIsNotNone(payload)
        self.assertEqual(payload["tags"].get("addr:city"), "Custom Town")
        self.assertEqual(payload["tags"].get("leisure"), "park")

        ranked = router.aggregate_place_records([{**payload, "id": "osm1002"}], "community park", 5)
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["city"], "Custom Town")
        self.assertEqual(ranked[0]["subtitle"], "Park · Custom Town")

    def test_corridor_bookmarks_in_config_and_persisted_region_normalization(self):
        response = self.client.get("/api/config")
        self.assertEqual(response.status_code, 200)
        regions = response.get_json()["regions"]
        expected_order = [
            "boulder",
            "broomfield",
            "louisville_lafayette",
            "superior",
            "erie",
            "westminster",
            "arvada",
            "golden",
            "lakewood",
            "denver",
            "englewood",
            "littleton",
            "greenwood_village",
            "centennial",
            "highlands_ranch",
        ]
        for idx, region_id in enumerate(expected_order):
            self.assertIn(region_id, regions)
            self.assertEqual(regions[region_id]["display_order"], idx)

        self.assertEqual(router.normalize_persisted_region("boulder"), "boulder")
        self.assertEqual(router.normalize_persisted_region("broomfield"), "broomfield")
        self.assertEqual(router.normalize_persisted_region("front_range"), "front_range")
        for bookmark in [
            "louisville_lafayette",
            "superior",
            "erie",
            "westminster",
            "arvada",
            "golden",
            "lakewood",
            "denver",
            "englewood",
            "littleton",
            "greenwood_village",
            "centennial",
            "highlands_ranch",
            None,
        ]:
            self.assertEqual(router.normalize_persisted_region(bookmark), router.UNIFIED_GRAPH_ID)

    def test_south_denver_metro_gis_normalizers(self):
        geom = {"type": "LineString", "coordinates": [[-105.01, 39.61], [-105.00, 39.62]]}
        pt = {"type": "Point", "coordinates": [-104.96, 39.61]}

        # Littleton: string speed limit + PRIBIKE
        lt_pri = sync_gis_data.normalize_littleton_street({
            "geometry": geom,
            "properties": {"FULLNAME": "S Windermere St", "ROADCLASS": "Local", "SPEEDLIMIT": "25 MPH", "NUMLANES": 2, "PRIBIKE": "Yes"},
        })
        self.assertEqual(lt_pri["properties"]["FACILITYTYPE"], "Designated Bike Route")
        self.assertEqual(lt_pri["properties"]["BIKESTRESS"], "Low")
        self.assertEqual(lt_pri["properties"]["SPEEDLIMIT"], 25)
        lt_art = sync_gis_data.normalize_littleton_street({
            "geometry": geom,
            "properties": {"FULLNAME": "S Broadway", "ROADCLASS": "Commercial Corridor", "SPEEDLIMIT": "40 MPH", "NUMLANES": 4},
        })
        self.assertEqual(lt_art["properties"]["BIKESTRESS"], "High")

        # Englewood: Envisioned filtered out; Existing Striped -> On-Street Bike Lane
        self.assertEqual(
            sync_gis_data.normalize_englewood_bike_route({
                "geometry": geom,
                "properties": {"NAME": "Floyd Ave", "Type": "Striped", "Layer": "On-street", "STATUS": "Envisioned"},
            }),
            (None, None),
        )
        eng_s, eng_o = sync_gis_data.normalize_englewood_bike_route({
            "geometry": geom,
            "properties": {"NAME": "Floyd Ave", "Type": "Striped", "Layer": "On-street", "STATUS": "Existing"},
        })
        self.assertIsNone(eng_o)
        self.assertEqual(eng_s["properties"]["FACILITYTYPE"], "On-Street Bike Lane")

        # Sheridan: STATUS encodes facility type
        sh_s, sh_o = sync_gis_data.normalize_sheridan_bike_facility({
            "geometry": geom,
            "properties": {"TRAIL_NAME": "Bear Creek", "STATUS": "Trail", "SURFACE": "Concrete"},
        })
        self.assertIsNone(sh_s)
        self.assertEqual(sh_o["properties"]["FACILITYTYPE"], "Multi-Use Path")
        sh_s2, _ = sync_gis_data.normalize_sheridan_bike_facility({
            "geometry": geom,
            "properties": {"TRAIL_NAME": "W Oxford Ave", "STATUS": "Bike-friendly Rd"},
        })
        self.assertEqual(sh_s2["properties"]["FACILITYTYPE"], "Designated Bike Route")

        # Greenwood Village: Removed skipped; Wide Sidewalk -> detached sidewalk Sidewalk (sidepath display + MUP routing)
        self.assertEqual(
            sync_gis_data.normalize_greenwood_village_trail({
                "geometry": geom,
                "properties": {"NAME": "Old Trail", "TRAIL_TYPE": "Public Trail", "FEATURE_STATUS": "Removed"},
            }),
            (None, None),
        )
        _, gv_wide = sync_gis_data.normalize_greenwood_village_trail({
            "geometry": geom,
            "properties": {"NAME": "Orchard Path", "TRAIL_TYPE": "Wide Sidewalk", "SURFACE_TYPE": "Concrete", "FEATURE_STATUS": "Existing"},
        })
        self.assertEqual(gv_wide["properties"]["FACILITYTYPE"], "Sidewalk")
        self.assertEqual(gv_wide["properties"]["SOURCE_TRAIL_TYPE"], "detached sidewalk")

        # Typographic apostrophe in Farmers’ High Line Canal stays matched to farmers_highline
        self.assertEqual(router.match_featured_bike_route("Farmers\u2019 High Line Canal Trail")["slug"], "farmers_highline")
        self.assertEqual(router.match_featured_bike_route("High Line Canal Trail")["slug"], "high_line_canal")

        # County playground file outside Highlands Ranch bbox is not mislabeled Highlands Ranch
        self.assertIsNone(router._infer_playground_region(39.40, -104.86, source_region="highlands_ranch"))
        self.assertEqual(router._infer_playground_region(39.55, -104.97, source_region="highlands_ranch"), "highlands_ranch")

        # Centennial: 'Asphault' typo handled as hard-surface Multi-Use Path; 'Unpaved' stays Soft Surface Trail
        _, cen_o = sync_gis_data.normalize_centennial_trail({
            "geometry": geom,
            "properties": {"NAME": "Willow Creek", "Type": "Off-Street", "Surface": "Asphault"},
        })
        self.assertEqual(cen_o["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(cen_o["properties"]["COMFORT_CLASS"], "hard_surface")

        _, cen_unpaved = sync_gis_data.normalize_centennial_trail({
            "geometry": geom,
            "properties": {"NAME": "High Line Canal", "Type": "Off-Street", "Surface": "Unpaved"},
        })
        self.assertEqual(cen_unpaved["properties"]["FACILITYTYPE"], "Soft Surface Trail")
        self.assertEqual(cen_unpaved["properties"]["COMFORT_CLASS"], "soft_surface")
        self.assertFalse(sync_gis_data._is_hard_surface("Unpaved"))
        self.assertTrue(sync_gis_data._is_hard_surface("Paved"))

        # Generic South Denver placeholder labels are suppressed from map labels
        for generic_name in (
            "Englewood Trail",
            "Englewood Path",
            "Englewood Bike Route",
            "South Suburban Trail",
            "Littleton Trail",
            "Centennial Bikeway",
            "Douglas County Trail",
        ):
            self.assertEqual(router._format_bike_route_label(generic_name), "")
        self.assertEqual(router._format_bike_route_label("Mary Carter Greenway"), "Mary Carter Greenway")

        # SSPRD playground joins numeric Park_Name via GIS_ID lookup
        ssprd_pg = sync_gis_data.normalize_ssprd_playground(
            {
                "geometry": pt,
                "properties": {"OBJECTID": 1, "GIS_ID": "PK-42", "Park_Name": "42", "Is_Playground_There": "Yes"},
            },
            park_names_by_gis_id={"PK-42": "DeKoevend Park"},
        )
        self.assertEqual(ssprd_pg["properties"]["NAME"], "DeKoevend Park Playground")

        # Arapahoe County leaves Secondary Collector neutral, maps Minor -> Low & Arterial -> High
        self.assertIsNone(sync_gis_data.normalize_arapahoe_county_street({
            "geometry": geom,
            "properties": {"FULL_NAME": "E Phillips Cir S", "CLASSIFICATION": "Secondary Collector"},
        }))
        self.assertEqual(
            sync_gis_data.normalize_arapahoe_county_street({
                "geometry": geom,
                "properties": {"FULL_NAME": "S University Blvd", "CLASSIFICATION": "Principal Arterial"},
            })["properties"]["BIKESTRESS"],
            "High",
        )

        # Douglas County filters PROPOSED and OHV
        self.assertIsNone(sync_gis_data.normalize_douglas_county_trail({
            "geometry": geom,
            "properties": {"NAME": "Future", "STATUS": "PROPOSED", "DESCRIPTIO": "PAVED"},
        }))
        self.assertIsNone(sync_gis_data.normalize_douglas_county_trail({
            "geometry": geom,
            "properties": {"NAME": "OHV Track", "STATUS": "EXISTING", "DESCRIPTIO": "OHV"},
        }))
        dc_paved = sync_gis_data.normalize_douglas_county_trail({
            "geometry": geom,
            "properties": {"NAME": "C-470 Trail", "STATUS": "EXISTING", "DESCRIPTIO": "PAVED"},
        })
        self.assertEqual(dc_paved["properties"]["FACILITYTYPE"], "Multi-Use Path")

    def test_simplify_bike_route_line_douglas_peucker_and_rounding(self):
        # Collinear interior points should drop under 5m DP, sharp corner should stay, coords rounded to 5dp
        line = [
            [-105.2400012345, 40.0150012345],
            [-105.2395012345, 40.0150012345],
            [-105.2390012345, 40.0150012345],  # sharp corner
            [-105.2390012345, 40.0155012345],
            [-105.2390012345, 40.0160012345],
        ]
        simplified = router.simplify_bike_route_line(line, tolerance_meters=5.0, precision=5)
        self.assertEqual(
            simplified,
            [
                [-105.24, 40.015],
                [-105.239, 40.015],
                [-105.239, 40.016],
            ],
        )
        # Disabling tolerance still rounds & dedupes consecutive identical points
        rounded_only = router.simplify_bike_route_line(
            [[-105.240001, 40.015001], [-105.240002, 40.015002], [-105.239, 40.016]],
            tolerance_meters=0.0,
            precision=5,
        )
        self.assertEqual(rounded_only, [[-105.24, 40.015], [-105.239, 40.016]])

    def test_effective_multiplier_floor_prevents_extreme_trail_detour_collapse(self):
        aggressive = {
            **router.DEFAULT_WEIGHTS,
            "separated_path": 0.1,
            "stress_low": 0.1,
            "offstreet_multiuse": 0.1,
        }
        trail_edge = {
            "length": 100.0,
            "type": "separated_path",
            "bikestress": "Low",
            "offstreet_type": "Multi-Use Path",
            "facility_type": "None",
            "is_major": False,
            "tags": {},
        }
        mult, cost = router.edge_cost_components(trail_edge, aggressive)
        self.assertAlmostEqual(mult, router.MIN_EFFECTIVE_EDGE_MULTIPLIER, places=4)
        self.assertAlmostEqual(cost, 100.0 * router.MIN_EFFECTIVE_EDGE_MULTIPLIER, places=4)
        self.assertGreaterEqual(router.compute_min_edge_multiplier(aggressive), router.MIN_EFFECTIVE_EDGE_MULTIPLIER)
        self.assertLessEqual(router.compute_min_edge_multiplier(aggressive), mult)

    def test_crossings_do_not_inherit_offstreet_multiuse_discounts(self):
        aggressive = {
            **router.DEFAULT_WEIGHTS,
            "separated_path": 0.1,
            "offstreet_multiuse": 0.1,
            "crossing_safe": 1.0,
            "crossing_unsafe": 6.0,
        }
        safe_trail_crossing = {
            "length": 15.0,
            "type": "crossing_safe",
            "way_id": 999,
            "bikestress": "Low",
            "offstreet_type": "Multi-Use Path",
            "tags": {},
        }
        unsafe_trail_crossing = {
            "length": 15.0,
            "type": "crossing_unsafe",
            "way_id": 999,
            "bikestress": "Low",
            "offstreet_type": "Multi-Use Path",
            "tags": {},
        }
        safe_mult, safe_cost = router.edge_cost_components(safe_trail_crossing, aggressive)
        unsafe_mult, unsafe_cost = router.edge_cost_components(unsafe_trail_crossing, aggressive)
        self.assertAlmostEqual(safe_mult, 1.0, places=4)
        self.assertAlmostEqual(safe_cost, 15.0, places=4)
        self.assertAlmostEqual(unsafe_mult, 6.0, places=4)
        self.assertAlmostEqual(unsafe_cost, (15.0 + 100.0) * 6.0, places=4)

    def test_divided_arterial_crossing_avoids_double_signal_wait(self):
        undivided = {
            "length": 15.0,
            "type": "crossing_safe",
            "way_id": None,
            "divided_arterial_crossing": False,
            "tags": {},
        }
        divided_half = {
            "length": 15.0,
            "type": "crossing_safe",
            "way_id": None,
            "divided_arterial_crossing": True,
            "tags": {},
        }
        _, undivided_cost = router.edge_cost_components(undivided, router.DEFAULT_WEIGHTS)
        _, half_cost = router.edge_cost_components(divided_half, router.DEFAULT_WEIGHTS)
        # Crossing two one-way carriageways totals 2*15m + 1x ARTERIAL_SIGNAL_WAIT_METERS
        # instead of double-counting 2x ARTERIAL_SIGNAL_WAIT_METERS.
        self.assertAlmostEqual(undivided_cost, 15.0 + router.ARTERIAL_SIGNAL_WAIT_METERS, places=2)
        self.assertAlmostEqual(half_cost, 15.0 + router.ARTERIAL_SIGNAL_WAIT_METERS * 0.5, places=2)
        self.assertAlmostEqual(2.0 * half_cost, 30.0 + router.ARTERIAL_SIGNAL_WAIT_METERS, places=2)

    def test_direct_north_sheridan_crossing_beats_southern_trail_boomerang(self):
        # Synthetic topology mirroring Broomfield west of Sheridan -> Broadlands East Park:
        # 1) Direct north/east route on quiet residential streets + signalized divided Sheridan crossing (~5.2 km)
        # 2) Long southern off-street trail boomerang (~13.2 km)
        graph = nx.DiGraph()
        graph.add_node("start", lat=39.9315, lon=-105.0615)
        graph.add_node("north_west", lat=39.9362, lon=-105.0531)
        graph.add_node("north_mid", lat=39.9362, lon=-105.0529)
        graph.add_node("north_east", lat=39.9362, lon=-105.0527)
        graph.add_node("south_loop", lat=39.9151, lon=-105.0264)
        graph.add_node("dest", lat=39.9546, lon=-105.0255)

        def add_bi(u, v, **attrs):
            graph.add_edge(u, v, **attrs)
            graph.add_edge(v, u, **attrs)

        # Direct northern route: residential feeder -> divided Sheridan signal crossing -> trail/residential to dest
        add_bi("start", "north_west", length=950.0, type="residential", name="East 13th Avenue", bikestress="Low", is_major=False, tags={})
        add_bi("north_west", "north_mid", length=15.0, type="crossing_safe", name="Sheridan Boulevard Crossing", way_id=None, divided_arterial_crossing=True, tags={})
        add_bi("north_mid", "north_east", length=15.0, type="crossing_safe", name="Sheridan Boulevard Crossing", way_id=None, divided_arterial_crossing=True, tags={})
        add_bi("north_east", "dest", length=4200.0, type="residential", name="Broomfield County Commons Drive", bikestress="Low", is_major=False, tags={})

        # Long southern boomerang loop entirely on Multi-Use Path (~13.2 km)
        add_bi("start", "south_loop", length=6400.0, type="separated_path", name="Highland Park", bikestress="Low", offstreet_type="Multi-Use Path", is_major=False, tags={})
        add_bi("south_loop", "dest", length=6800.0, type="separated_path", name="Big Dry Creek Trail", bikestress="Low", offstreet_type="Multi-Use Path", is_major=False, tags={})

        router.region_graphs.register_node_index(graph)
        for region_id in [router.UNIFIED_GRAPH_ID, "broomfield"]:
            router.graphs_by_region[region_id] = graph
            router.graph_build_statuses[region_id] = {**router.get_default_build_status(), "state": "ready"}

        for custom_weights in [
            router.DEFAULT_WEIGHTS,
            {**router.DEFAULT_WEIGHTS, "separated_path": 0.1},
            {**router.DEFAULT_WEIGHTS, "separated_path": 0.2, "offstreet_multiuse": 0.3},
        ]:
            response = self.route(
                (39.9315, -105.0615),
                (39.9546, -105.0255),
                "broomfield",
                weights=custom_weights,
            )
            self.assertEqual(response.status_code, 200)
            body = response.get_json()
            self.assertLess(body["total_length_meters"], 6500.0)
            seg_names = [s["name"] for s in body["segments"]]
            self.assertIn("Sheridan Boulevard Crossing", seg_names)
            self.assertNotIn("Big Dry Creek Trail", seg_names)

    def test_golden_routes_html_export_compresses_segments_and_escapes_script_tags(self):
        from tools import test_corridor_routes

        raw_segments = [
            {
                "name": "East 13th </script> Ave",
                "type": "residential",
                "length": 100.4,
                "coords": [[39.9361012, -105.0550012], [39.9361512, -105.0540012]],
            },
            {
                "name": "East 13th </script> Ave",
                "type": "residential",
                "length": 50.2,
                "coords": [[39.9361512, -105.0540012], [39.9362012, -105.0531012]],
            },
            {
                "name": "Sheridan Boulevard Crossing",
                "type": "crossing_safe",
                "length": 15.0,
                "coords": [[39.9362012, -105.0531012], [39.9362012, -105.0529012]],
            },
        ]
        merged, crossings = test_corridor_routes.compress_segments_for_map(raw_segments)
        self.assertEqual(len(merged), 2)
        self.assertEqual(len(merged[0]["c"]), 3)
        self.assertAlmostEqual(merged[0]["l"], 150.6, places=1)
        self.assertEqual(len(crossings), 1)
        self.assertEqual(crossings[0]["type"], "crossing_safe")

        doc = test_corridor_routes.generate_golden_routes_html(
            [
                {
                    "name": "Sample </script> Route",
                    "group": "broomfield",
                    "status": "PASS",
                    "errors": [],
                    "start": [39.9315, -105.0615],
                    "end": [39.9546, -105.0255],
                    "waypoints": [],
                    "weights": None,
                    "miles": 3.28,
                    "sep_pct": 48.5,
                    "quiet_pct": 99.1,
                    "busy_road_m": 0.0,
                    "unsafe_crossings": 0,
                    "segments": merged,
                    "crossings": crossings,
                    "region": "broomfield",
                }
            ],
            "http://localhost:8081/api",
            generated_at="2026-12-15 20:00 UTC",
        )
        self.assertIn("Golden Routes Visual Review", doc)
        self.assertIn("1/1 PASS", doc)
        self.assertNotIn("Sample </script>", doc)
        self.assertIn("Sample <\\/script>", doc)

    def test_golden_routes_api_evaluates_scenarios_and_validates_weight_overrides(self):
        bad = self.client.post("/api/golden-routes", json={"weights": {"separated_path": "bad"}})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.get_json()["error"]["code"], "invalid_weights")

        resp = self.client.get("/api/golden-routes")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["summary"]["total"], len(router.GOLDEN_ROUTE_SCENARIOS))
        self.assertEqual(len(body["routes"]), len(router.GOLDEN_ROUTE_SCENARIOS))
        self.assertEqual(body["layer_summary"]["total"], len(router.GOLDEN_LAYER_INSPECTIONS))
        self.assertEqual(len(body["layer_inspections"]), len(router.GOLDEN_LAYER_INSPECTIONS))
        layer_ids = [item["id"] for item in body["layer_inspections"]]
        self.assertIn("lowell_sheridan_pkwy", layer_ids)
        self.assertIn("broomfield_lake_link_trails", layer_ids)
        self.assertIn("boulder_official_loops", layer_ids)
        self.assertIn("featured_routes_legend", body)
        self.assertIn("infra_colors", body)
        self.assertIn("official_layer_colors", body)
        self.assertIn("weights_defaults", body)
        self.assertIn("weights_metadata", body)

        router.graphs_by_region.pop(router.UNIFIED_GRAPH_ID, None)
        missing = self.client.get("/api/golden-routes")
        self.assertEqual(missing.status_code, 503)

    def test_build_bike_routes_geojson_deduplicates_priorities_and_suppresses_city_sidewalk_leaks(self):
        import json
        import os
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            city_stress = os.path.join(tmpdir, "city_stress.json")
            city_offstreet = os.path.join(tmpdir, "city_offstreet.json")
            drcog_stress = os.path.join(tmpdir, "drcog_stress.json")
            drcog_offstreet = os.path.join(tmpdir, "drcog_offstreet.json")

            # City Bike_Lanes along y=39.97843 (north curb)
            with open(city_stress, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"FACILITYTYPE": "On-Street Bike Lane", "STREETNAME": "Sheridan Pkwy", "SOURCE_PRIORITY": 10},
                        "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97843], [-105.0330, 39.97843]]},
                    }],
                }, f)

            # City Trails: duplicate On-Street Bike Lane at same road + unique On-Street Bike Lane elsewhere + Sidewalk
            with open(city_offstreet, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"FACILITYTYPE": "On-Street Bike Lane", "NAME": "Dup Trail Lane", "SOURCE_PRIORITY": 10},
                            "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97844], [-105.0330, 39.97844]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"FACILITYTYPE": "On-Street Bike Lane", "NAME": "Unique City Lane", "SOURCE_PRIORITY": 10},
                            "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97950], [-105.0330, 39.97950]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"FACILITYTYPE": "Sidewalk", "NAME": "Detached Sidewalk", "SOURCE_PRIORITY": 10},
                            "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97815], [-105.0330, 39.97815]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"FACILITYTYPE": "Plaza Path", "NAME": "Park Shelter Plaza", "SOURCE_PRIORITY": 10},
                            "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97798], [-105.0330, 39.97798]]},
                        },
                    ],
                }, f)

            # DRCOG stress centerline (12m south of north curb) extending further east outside city coverage
            with open(drcog_stress, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"FACILITYTYPE": "On-Street Bike Lane", "STREETNAME": "SHERIDAN BLVD", "SOURCE_PRIORITY": 30},
                        "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97833], [-105.0330, 39.97833], [-105.0300, 39.97833]]},
                    }],
                }, f)

            # DRCOG offstreet: sidewalk leak (1m from city sidewalk) + plaza leak (1m from city plaza path)
            # + distinct park trail (30m south)
            with open(drcog_offstreet, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"FACILITYTYPE": "Multi-Use Path", "NAME": "Leaked Sidewalk", "SOURCE_PRIORITY": 30},
                            "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97816], [-105.0330, 39.97816]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"FACILITYTYPE": "Multi-Use Path", "NAME": "DRCOG Bikeway", "SOURCE_PRIORITY": 30},
                            "geometry": {"type": "LineString", "coordinates": [[-105.0360, 39.97799], [-105.0330, 39.97799]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"FACILITYTYPE": "Multi-Use Path", "NAME": "Distinct Park Path", "SOURCE_PRIORITY": 30},
                            "geometry": {"type": "LineString", "coordinates": [[-105.0355, 39.97780], [-105.0335, 39.97780]]},
                        },
                    ],
                }, f)

            fake_config = {
                "stress_cache_files": [city_stress, drcog_stress],
                "offstreet_cache_files": [city_offstreet, drcog_offstreet],
            }
            with mock.patch.object(router, "get_region_config", return_value=fake_config):
                geojson = router.build_bike_routes_geojson(router.UNIFIED_GRAPH_ID, simplify=True, store=False)

            by_cat = {feat["properties"]["route_category"]: feat["geometry"]["coordinates"] for feat in geojson["features"]}
            # Lanes: City Bike_Lanes + Unique City Lane + DRCOG eastern continuation beyond city coverage = 3 lines
            # (Duplicate city_offstreet lane & overlapping DRCOG western portion are suppressed)
            self.assertEqual(len(by_cat.get("lanes", [])), 3)
            # Paths: ONLY Distinct Park Path survives; Leaked Sidewalk is suppressed by city Sidewalk mask
            self.assertEqual(len(by_cat.get("paths", [])), 1)
            self.assertAlmostEqual(by_cat["paths"][0][0][1], 39.9778, places=4)

            # Verify golden layer inspection evaluates cleanly against this GeoJSON
            spec = {
                "id": "synthetic_intersection",
                "name": "Synthetic Intersection",
                "center": [39.97833, -105.03452],
                "zoom": 17,
                "bbox": [39.9775, -105.0362, 39.9798, -105.0328],
                "min_paths_polylines": 1,
                "max_paths_polylines": 1,
                "min_lanes_polylines": 2,
                "max_lanes_polylines": 3,
            }
            insp = router.evaluate_golden_layer_inspection(spec, geojson)
            self.assertEqual(insp["status"], "PASS")
            self.assertEqual(insp["counts"]["paths"], 1)
            self.assertGreaterEqual(insp["counts"]["lanes"], 2)

    def test_broomfield_sidepaths_featured_routes_centerlines_and_curve_preservation(self):
        import json
        import os
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            bf_stress = os.path.join(tmpdir, "bf_stress.json")
            bf_offstreet = os.path.join(tmpdir, "bf_offstreet.json")
            drcog_stress = os.path.join(tmpdir, "drcog_stress.json")
            drcog_offstreet = os.path.join(tmpdir, "drcog_offstreet.json")

            # Broomfield Bike_Lanes: east curb only (lon=-105.03453)
            with open(bf_stress, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {
                            "FACILITYTYPE": "On-Street Bike Lane",
                            "STREETNAME": "Broomfield Bike Lane",
                            "SOURCE_REGION": "broomfield",
                            "SOURCE_PRIORITY": 10,
                        },
                        "geometry": {"type": "LineString", "coordinates": [[-105.03453, 39.97820], [-105.03453, 39.97600]]},
                    }],
                }, f)

            # Broomfield Trails: Detached Sidewalk (Broomfield Trail), Cross-walk connector, Lake Link Trail
            with open(bf_offstreet, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "Sidewalk",
                                "NAME": "Broomfield Trail",
                                "SOURCE_REGION": "broomfield",
                                "SOURCE_PRIORITY": 10,
                                "SOURCE_TRAIL_TYPE": "Detached Sidewalk",
                                "SOURCE_BAT_TRAILTYPE": "Trail",
                            },
                            "geometry": {"type": "LineString", "coordinates": [[-105.03444, 39.97600], [-105.03444, 39.97816]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "Pedestrian Path",
                                "NAME": "North Community Trail",
                                "SOURCE_REGION": "broomfield",
                                "SOURCE_PRIORITY": 10,
                                "SOURCE_TRAIL_TYPE": "Cross-walk",
                            },
                            "geometry": {"type": "LineString", "coordinates": [[-105.03480, 39.97815], [-105.03444, 39.97816]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "Multi-Use Path",
                                "NAME": "Lake Link Trail",
                                "SOURCE_REGION": "broomfield",
                                "SOURCE_PRIORITY": 10,
                                "SOURCE_TRAIL_TYPE": "Multi-Use Path",
                            },
                            "geometry": {"type": "LineString", "coordinates": [[-105.05500, 39.94000], [-105.05000, 39.94000]]},
                        },
                    ],
                }, f)

            # DRCOG clean single centerline down Lowell Blvd (lon=-105.03462)
            with open(drcog_stress, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {
                            "FACILITYTYPE": "On-Street Bike Lane",
                            "STREETNAME": "LOWELL BLVD",
                            "SOURCE_REGION": "drcog",
                            "SOURCE_PRIORITY": 30,
                        },
                        "geometry": {"type": "LineString", "coordinates": [[-105.03462, 39.97820], [-105.03462, 39.97600]]},
                    }],
                }, f)

            # DRCOG offstreet: curved switchback ramp approaching the vertical sidepath + true parallel duplicate
            with open(drcog_offstreet, "w") as f:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "Multi-Use Path",
                                "NAME": "Anthem Hilltop Trail",
                                "SOURCE_REGION": "drcog",
                                "SOURCE_PRIORITY": 30,
                            },
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [
                                    [-105.03380, 39.97775],
                                    [-105.03425, 39.97787],
                                    [-105.03437, 39.97793],
                                    [-105.03430, 39.97805],
                                    [-105.03444, 39.97815],
                                ],
                            },
                        },
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "Multi-Use Path",
                                "NAME": "Parallel Duplicate",
                                "SOURCE_REGION": "drcog",
                                "SOURCE_PRIORITY": 30,
                            },
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [[-105.03442, 39.97600], [-105.03442, 39.97816]],
                            },
                        },
                    ],
                }, f)

            fake_config = {
                "bbox": (39.90, -105.10, 40.00, -105.00),
                "stress_cache_files": [bf_stress, drcog_stress],
                "offstreet_cache_files": [bf_offstreet, drcog_offstreet],
            }
            with mock.patch.object(router, "get_region_config", return_value=fake_config):
                gj = router.build_bike_routes_geojson(
                    router.UNIFIED_GRAPH_ID,
                    simplify=False,
                    store=False,
                    include_official_loops=False,
                )

            lanes = [f for f in gj["features"] if f["properties"]["route_category"] == "lanes"]
            self.assertEqual(len(lanes), 1)
            self.assertEqual(lanes[0]["properties"]["label_name"], "Lowell Blvd")

            sidepaths = [f for f in gj["features"] if f["properties"]["path_subtype"] == "sidepath"]
            self.assertEqual(len(sidepaths), 1)
            self.assertEqual(sidepaths[0]["properties"]["featured_route"], "broomfield_trail")

            connectors = [f for f in gj["features"] if f["properties"]["route_category"] == "connectors"]
            self.assertEqual(len(connectors), 1)

            lake_links = [f for f in gj["features"] if f["properties"]["featured_route"] == "lake_link"]
            self.assertEqual(len(lake_links), 1)
            self.assertEqual(lake_links[0]["properties"]["label_name"], "Lake Link Trail")

            # Curved switchback survives all the way to the corner, while parallel duplicate is suppressed
            ant = [f for f in gj["features"] if f["properties"]["label_name"] == "Anthem Hilltop Trail"]
            self.assertEqual(len(ant), 1)
            self.assertAlmostEqual(ant[0]["geometry"]["coordinates"][-1][0], -105.03444, places=5)
            dups = [f for f in gj["features"] if f["properties"]["label_name"] == "Parallel Duplicate"]
            self.assertEqual(len(dups), 0)

    def test_playgrounds_endpoint_filters_by_selected_region(self):
        from unittest import mock
        sample_playgrounds = [
            {"name": "Arapahoe Ridge Park", "lat": 40.0095, "lon": -105.2327, "region": "boulder", "city": "Boulder"},
            {"name": "Broadlands East Park", "lat": 39.9501, "lon": -105.0362, "region": "broomfield", "city": "Broomfield"},
            {"name": "Heritage Park Playground", "lat": 39.9664, "lon": -105.1514, "region": "louisville_lafayette", "city": "Louisville"},
            {"name": "Waneka Lake Park (playground)", "lat": 39.9929, "lon": -105.1141, "region": "louisville_lafayette", "city": "Louisville"},
            {"name": "Purple Park", "lat": 39.9438, "lon": -105.1610, "region": "superior", "city": "Superior"},
        ]

        with mock.patch.object(router, "get_unified_playgrounds", return_value=sample_playgrounds):
            all_resp = self.client.get("/api/playgrounds")
            self.assertEqual(all_resp.status_code, 200)
            self.assertEqual(len(all_resp.get_json()), 5)

            ll_resp = self.client.get("/api/playgrounds?region=louisville_lafayette")
            self.assertEqual(ll_resp.status_code, 200)
            self.assertEqual(
                [p["name"] for p in ll_resp.get_json()],
                ["Heritage Park Playground", "Waneka Lake Park (playground)"],
            )

            boulder_resp = self.client.get("/api/playgrounds?region=boulder")
            self.assertEqual(boulder_resp.status_code, 200)
            self.assertEqual([p["name"] for p in boulder_resp.get_json()], ["Arapahoe Ridge Park"])

            broomfield_resp = self.client.get("/api/playgrounds?region=broomfield")
            self.assertEqual(broomfield_resp.status_code, 200)
            self.assertEqual([p["name"] for p in broomfield_resp.get_json()], ["Broadlands East Park"])

            invalid_resp = self.client.get("/api/playgrounds?region=not_a_region")
            self.assertEqual(invalid_resp.status_code, 400)

    def test_bike_routes_etag_and_conditional_304(self):
        from unittest import mock
        sample_geojson = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"route_category": "paths", "FACILITYTYPE": "Paths"},
                    "geometry": {
                        "type": "MultiLineString",
                        "coordinates": [[[-105.27, 40.01], [-105.26, 40.02]]],
                    },
                }
            ],
        }
        with mock.patch.dict(router.bike_routes_geojson_by_region, {router.UNIFIED_GRAPH_ID: sample_geojson}, clear=True):
            router._bike_routes_json_cache.clear()
            first = self.client.get("/api/bike-routes")
            self.assertEqual(first.status_code, 200)
            etag = first.headers.get("ETag")
            self.assertTrue(etag and etag.startswith('"') and etag.endswith('"'))
            self.assertIn("max-age=3600", first.headers.get("Cache-Control", ""))
            self.assertEqual(first.headers.get("Vary"), "Accept-Encoding")
            self.assertIn("ETag", first.headers.get("Access-Control-Expose-Headers", ""))
            self.assertIn("If-None-Match", first.headers.get("Access-Control-Allow-Headers", ""))

            not_modified = self.client.get("/api/bike-routes", headers={"If-None-Match": etag})
            self.assertEqual(not_modified.status_code, 304)
            self.assertEqual(not_modified.data, b"")
            self.assertEqual(not_modified.headers.get("ETag"), etag)

            weak_not_modified = self.client.get("/api/bike-routes", headers={"If-None-Match": f"W/{etag}"})
            self.assertEqual(weak_not_modified.status_code, 304)

            mismatch = self.client.get("/api/bike-routes", headers={"If-None-Match": '"different-tag"'})
            self.assertEqual(mismatch.status_code, 200)

    def test_speed_limit_midway_vs_sheridan_and_major_intersection_penalties(self):
        # Midway 30 mph dedicated bike lane (2-3 lanes) beats Sheridan 45 mph 4-lane bike lane
        midway_lane = {
            "length": 100.0,
            "type": "busy_with_lane",
            "bikestress": "High",
            "facility_type": "None",
            "offstreet_type": "None",
            "is_major": True,
            "four_lane": False,
            "speed_mph": 30,
            "arterial_adjacent": False,
        }
        sheridan_lane = {
            "length": 100.0,
            "type": "busy_with_lane",
            "bikestress": "High",
            "facility_type": "None",
            "offstreet_type": "None",
            "is_major": True,
            "four_lane": True,
            "speed_mph": 45,
            "arterial_adjacent": False,
        }
        sheridan_sidewalk = {
            "length": 100.0,
            "type": "sidewalk",
            "bikestress": "None",
            "facility_type": "None",
            "offstreet_type": "None",
            "is_major": False,
            "four_lane": False,
            "speed_mph": 45,
            "arterial_adjacent": True,
        }
        hw120_sidewalk = dict(sheridan_sidewalk, speed_mph=50)
        midway_sidewalk = dict(sheridan_sidewalk, speed_mph=30, arterial_adjacent=False)

        m_midway, _ = router.edge_cost_components(midway_lane, router.DEFAULT_WEIGHTS)
        m_sheridan, _ = router.edge_cost_components(sheridan_lane, router.DEFAULT_WEIGHTS)
        m_sh_sw, _ = router.edge_cost_components(sheridan_sidewalk, router.DEFAULT_WEIGHTS)
        m_120_sw, _ = router.edge_cost_components(hw120_sidewalk, router.DEFAULT_WEIGHTS)
        m_mid_sw, _ = router.edge_cost_components(midway_sidewalk, router.DEFAULT_WEIGHTS)

        self.assertLess(m_midway, m_sheridan * 0.25)
        self.assertLess(m_mid_sw, m_sh_sw * 0.5)
        self.assertLess(m_sh_sw, m_sheridan)
        self.assertGreater(m_120_sw, m_sh_sw)

        self.assertEqual(router.compute_edge_quality(midway_lane)[0], "fair")
        self.assertEqual(router.compute_edge_quality(sheridan_lane)[0], "poor")
        self.assertEqual(router.compute_edge_quality(sheridan_sidewalk)[0], "caution")
        self.assertEqual(router.compute_edge_quality(midway_sidewalk)[0], "fair")

        # Crossings: 2x major intersection > 1x major road > minor street even when signalized
        _, minor_cost = router.edge_cost_components(
            {"length": 15.0, "type": "crossing_safe", "way_id": 10, "crossing_major_roads": 0, "speed_mph": 25},
            router.DEFAULT_WEIGHTS,
        )
        _, major1_cost = router.edge_cost_components(
            {"length": 15.0, "type": "crossing_safe", "way_id": 11, "crossing_major_roads": 1, "speed_mph": 45},
            router.DEFAULT_WEIGHTS,
        )
        _, major2_cost = router.edge_cost_components(
            {"length": 15.0, "type": "crossing_safe", "way_id": 12, "crossing_major_roads": 2, "speed_mph": 50},
            router.DEFAULT_WEIGHTS,
        )
        self.assertGreater(major1_cost, minor_cost * 10.0)
        self.assertGreater(major2_cost, major1_cost * 1.5)
        self.assertEqual(router.compute_crossing_quality("stop_light", 0, 25)[0], "good")
        self.assertEqual(router.compute_crossing_quality("stop_light", 1, 45)[0], "caution")
        self.assertEqual(router.compute_crossing_quality("stop_light", 2, 50)[0], "poor")
        self.assertEqual(router.compute_crossing_quality("bike_signal", 0, 25)[0], "great")


if __name__ == "__main__":
    unittest.main()
