"""Deterministic unit tests for the modular vector-tile pipeline and hybrid GIS-to-OSM conflation."""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import unittest

import build_tiles
import tile_generalization
from tile_pipeline import (
    STAGE_DUMP_FILENAMES,
    STAGE_ORDER,
    gis_hygiene,
    ingest_gis,
    osm_conflation,
    overview_optimize,
    overview_select,
    run_pipeline,
)
from tile_pipeline.common import point_distance_m, polyline_length_m

# Reference origin in Boulder, CO (40.015 N, 105.250 W)
LAT0 = 40.015
LON0 = -105.250
M_PER_DEG_LAT = 110540.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(LAT0))


def _pt(x_m: float, y_m: float) -> list[float]:
    """Convert local meters (east, north) from origin into [lon, lat]."""
    return [LON0 + x_m / M_PER_DEG_LON, LAT0 + y_m / M_PER_DEG_LAT]


def _make_feature(
    pts_m: list[tuple[float, float]],
    *,
    route_category: str = "lanes",
    path_subtype: str = "",
    facility_type: str = "On-Street Bike Lane",
    name: str = "Test Corridor",
    label_name: str = "",
    featured_route: str = "",
    featured_tier: str = "",
    featured_color: str = "",
    bike_tier: int = 3,
    source_region: str = "boulder",
    is_atc: bool = False,
    is_spur: bool = False,
    daily_bikes: int = 0,
    width_ft: float = 0.0,
    osm_network: str = "",
    minzoom: int | None = None,
) -> dict:
    feat = {
        "type": "Feature",
        "properties": {
            "route_category": route_category,
            "FACILITYTYPE": facility_type,
            "name": name,
            "path_subtype": path_subtype,
            "label_name": label_name,
            "featured_route": featured_route,
            "featured_tier": featured_tier,
            "featured_color": featured_color,
            "bike_tier": bike_tier,
            "is_atc": is_atc,
            "is_spur": is_spur,
            "osm_network": osm_network,
            "daily_bikes": daily_bikes,
            "width_ft": width_ft,
            "source_region": source_region,
        },
        "geometry": {
            "type": "LineString",
            "coordinates": [_pt(x, y) for x, y in pts_m],
        },
    }
    if minzoom is not None:
        feat["tippecanoe"] = {"layer": "bike_routes", "minzoom": minzoom}
    return feat


def _make_osm(nodes_m: dict[int, tuple[float, float]], ways: list[tuple[int, list[int], dict]]) -> dict:
    elements = []
    for nid, (x_m, y_m) in nodes_m.items():
        lon, lat = _pt(x_m, y_m)
        elements.append({"type": "node", "id": nid, "lon": lon, "lat": lat})
    for wid, nds, tags in ways:
        elements.append({"type": "way", "id": wid, "nodes": nds, "tags": tags})
    return {"elements": elements}


class PipelineRunnerTests(unittest.TestCase):
    def _sample_fc(self) -> dict:
        return {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (300, 0)], route_category="lanes", bike_tier=3, label_name="Pearl St"),
                _make_feature([(0, 12), (300, 12)], route_category="lanes", bike_tier=3, label_name="Pearl St"),
                _make_feature([(0, 100), (250, 100)], route_category="paths", path_subtype="paved", bike_tier=2, label_name="Creek Path"),
            ],
        }

    def test_skip_stage_only_stages_dump_stages_and_zero_input_mutation(self):
        fc = self._sample_fc()
        snapshot = copy.deepcopy(fc)
        osm = _make_osm(
            {1: (0, 6), 2: (300, 6)},
            [(10, [1, 2], {"highway": "secondary"})],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_fc, summary = run_pipeline(
                fc,
                source="osm_conflated",
                skip_stages=["compile_pmtiles"],
                global_config={"osm_data": osm, "min_zoom": 8, "max_zoom": 15},
                stage_configs={"overview_optimize": {"max_rounds": 4}},
                dump_stages_dir=tmpdir,
            )

            # Input must never be mutated
            self.assertEqual(fc, snapshot)
            self.assertEqual(summary["source"], "osm_conflated")
            self.assertIn("pipeline_summary.json", os.listdir(tmpdir))
            for stage_name, dump_name in STAGE_DUMP_FILENAMES.items():
                self.assertTrue(
                    os.path.isfile(os.path.join(tmpdir, dump_name)),
                    f"Missing dump file {dump_name} for {stage_name}",
                )

            # Verify stage config override recorded
            opt_rec = next(s for s in summary["stages"] if s["stage"] == "overview_optimize")
            self.assertEqual(opt_rec["status"], "completed")
            self.assertEqual(opt_rec["config"]["max_rounds"], 4)
            self.assertGreater(len(out_fc["features"]), 0)

    def test_source_gis_skips_conflation_and_only_stages_works(self):
        fc = self._sample_fc()
        out_fc, summary = run_pipeline(
            fc,
            source="gis",
            only_stages=["ingest_gis", "gis_hygiene", "conflate_gis_to_osm"],
        )
        self.assertEqual(summary["active_stages"], ["ingest_gis", "gis_hygiene"])
        confl_rec = next(s for s in summary["stages"] if s["stage"] == "conflate_gis_to_osm")
        self.assertEqual(confl_rec["status"], "skipped")
        self.assertEqual(len(out_fc["features"]), 3)

        with self.assertRaises(ValueError):
            run_pipeline(fc, skip_stages=["nonexistent_stage"])
        with self.assertRaises(ValueError):
            run_pipeline(fc, only_stages=["bogus"])
        with self.assertRaises(ValueError):
            run_pipeline(fc, source="invalid_source")

    def test_overview_select_plus_optimize_matches_legacy_generalization(self):
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (500, 0)], route_category="lanes", bike_tier=3, minzoom=12),
                _make_feature([(0, 14), (500, 14)], route_category="paths", path_subtype="sidepath", bike_tier=3, minzoom=12),
                _make_feature([(500, 0), (500, 300)], route_category="paths", path_subtype="paved", bike_tier=2, minzoom=10),
            ],
        }
        legacy = tile_generalization.apply_multiscale_corridor_generalization(copy.deepcopy(fc))
        s4, _ = overview_select.run(fc, {"min_zoom": 8, "max_zoom": 15})
        s5, _ = overview_optimize.run(s4, {"min_zoom": 8, "max_zoom": 15})

        self.assertEqual(len(s5["features"]), len(legacy["features"]))
        for f_new, f_old in zip(s5["features"], legacy["features"]):
            self.assertEqual(f_new["tippecanoe"]["minzoom"], f_old["tippecanoe"]["minzoom"])
            self.assertEqual(f_new["geometry"], f_old["geometry"])

    def test_build_tiles_cli_input_geojson_and_dump_stages(self):
        fc = self._sample_fc()
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = os.path.join(tmpdir, "01_in.geojson")
            out_path = os.path.join(tmpdir, "out.geojson")
            dump_dir = os.path.join(tmpdir, "stages")
            with open(in_path, "w", encoding="utf-8") as handle:
                json.dump(fc, handle)

            rc = build_tiles.main([
                "--input-geojson", in_path,
                "--source", "gis",
                "--skip-stage", "overview_optimize",
                "--dump-stages", dump_dir,
                "--export-geojson", out_path,
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(out_path))
            self.assertTrue(os.path.isfile(os.path.join(dump_dir, "01_ingest_gis.geojson")))
            self.assertTrue(os.path.isfile(os.path.join(dump_dir, "02_gis_hygiene.geojson")))
            self.assertFalse(os.path.isfile(os.path.join(dump_dir, "03_conflate_gis_to_osm.geojson")))
            self.assertTrue(os.path.isfile(os.path.join(dump_dir, "04_overview_select.geojson")))
            self.assertFalse(os.path.isfile(os.path.join(dump_dir, "05_overview_optimize.geojson")))
            self.assertTrue(os.path.isfile(os.path.join(dump_dir, "pipeline_summary.json")))


class GisHygieneTests(unittest.TestCase):
    def test_junk_labels_hairpins_exact_dupes_and_slivers(self):
        fc = {
            "type": "FeatureCollection",
            "features": [
                # 1. Junk <Null> label + 180-deg hairpin spike (0->100->130->100->200)
                _make_feature(
                    [(0, 0), (100, 0), (130, 0.2), (100, 0), (200, 0)],
                    route_category="paths",
                    path_subtype="paved",
                    label_name="<Null>",
                    name="N/A",
                    source_region="boulder",
                ),
                # 2. Exact duplicate (reversed!) with lower-authority agency & a valid trail label
                _make_feature(
                    [(200, 0), (100, 0), (0, 0)],
                    route_category="paths",
                    path_subtype="paved",
                    label_name="Coal Creek Trail",
                    name="Coal Creek Trail",
                    source_region="drcog",
                ),
                # 3. Non-bridging 1.2 m isolated sliver (must drop)
                _make_feature([(500, 500), (501.2, 500)], route_category="lanes"),
                # 4. Two longer lines separated by 1.5 m bridged by a 1.5 m sliver (must keep!)
                _make_feature([(0, 200), (50, 200)], route_category="lanes"),
                _make_feature([(50, 200), (51.5, 200)], route_category="lanes"),
                _make_feature([(51.5, 200), (120, 200)], route_category="lanes"),
            ],
        }
        snapshot = copy.deepcopy(fc)
        out, stats = gis_hygiene.run(fc)

        # Input untouched
        self.assertEqual(fc, snapshot)
        # Junk label stripped, hairpins unfolded, exact dupe dropped, non-bridging sliver dropped, bridging sliver kept
        self.assertGreaterEqual(stats["junk_labels_stripped"], 1)
        self.assertGreaterEqual(stats["hairpins_unfolded"], 1)
        self.assertEqual(stats["dropped_exact_duplicates"], 1)
        self.assertEqual(stats["dropped_slivers"], 1)
        self.assertEqual(stats["kept_bridging_slivers"], 1)
        self.assertEqual(len(out["features"]), 4)

        # Surviving deduped trail keeps higher authority (boulder) + merged clean label (Coal Creek Trail)
        trail = out["features"][0]
        self.assertEqual(trail["properties"]["source_region"], "boulder")
        self.assertEqual(trail["properties"]["label_name"], "Coal Creek Trail")
        self.assertLessEqual(len(trail["geometry"]["coordinates"]), 3)


class OsmConflationTests(unittest.TestCase):
    def test_dual_curb_bike_lanes_collapse_to_single_osm_centerline(self):
        # Single OSM road centerline y=0 from x=0..200 with cross-street at x=100
        osm = _make_osm(
            {1: (0, 0), 2: (100, 0), 3: (200, 0), 4: (100, -80), 5: (100, 80)},
            [
                (10, [1, 2, 3], {"highway": "secondary", "name": "Broadway"}),
                (11, [4, 2, 5], {"highway": "tertiary", "name": "Cross St"}),
            ],
        )
        # Dual curb bike lanes at y=+7m and y=-7m
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 7), (200, 7)], route_category="lanes", label_name="Broadway", bike_tier=3),
                _make_feature([(200, -7), (0, -7)], route_category="lanes", label_name="Broadway", bike_tier=3),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(stats["gis_full_matched"], 2)
        # Both curb lanes collapsed onto ONE clean centerline corridor (coalesced across degree-2 bike node 2!)
        self.assertEqual(len(out["features"]), 1)
        coords = out["features"][0]["geometry"]["coordinates"]
        # All coordinates lie on the OSM road centerline (y == LAT0)
        for _lon, lat in coords:
            self.assertAlmostEqual(lat, LAT0, places=6)
        self.assertAlmostEqual(polyline_length_m(coords), 200.0, delta=1.0)

    def test_overlapping_drcog_broomfield_cotrex_seam_merges_with_authority_precedence(self):
        osm = _make_osm(
            {1: (0, 0), 2: (150, 0)},
            [(10, [1, 2], {"highway": "cycleway"})],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 2), (150, 2)],
                    route_category="paths",
                    path_subtype="paved",
                    source_region="cotrex",
                    label_name="Regional Greenway Trail",
                    bike_tier=3,
                ),
                _make_feature(
                    [(0, -2), (150, -2)],
                    route_category="paths",
                    path_subtype="paved",
                    source_region="drcog",
                    label_name="Big Dry Creek Trail",
                    bike_tier=2,
                ),
                _make_feature(
                    [(0, 0), (150, 0)],
                    route_category="paths",
                    path_subtype="paved",
                    source_region="broomfield",
                    label_name="Big Dry Creek Trail",
                    bike_tier=2,
                ),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(len(out["features"]), 1)
        self.assertGreaterEqual(stats["agency_overlap_merges"], 2)
        props = out["features"][0]["properties"]
        self.assertEqual(props["source_region"], "broomfield")
        self.assertEqual(props["bike_tier"], 2)
        self.assertIn("Big Dry Creek Trail", props["label_name"])

    def test_short_of_intersection_extends_to_osm_node(self):
        # OSM block 0..200 with intersection node 2 at x=200 (deg 3)
        osm = _make_osm(
            {1: (0, 0), 2: (200, 0), 3: (300, 0), 4: (200, 100)},
            [
                (10, [1, 2, 3], {"highway": "secondary"}),
                (11, [2, 4], {"highway": "residential"}),
            ],
        )
        # GIS lane covers 0..180 (stops 20 m <= 30 m short of intersection node 2)
        fc = {
            "type": "FeatureCollection",
            "features": [_make_feature([(0, 3), (180, 3)], route_category="lanes")],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(len(out["features"]), 1)
        self.assertGreaterEqual(stats["extended_to_osm_node"], 1)
        coords = out["features"][0]["geometry"]["coordinates"]
        end_pt = coords[-1]
        node2_pt = _pt(200, 0)
        self.assertLess(point_distance_m(end_pt[0], end_pt[1], node2_pt[0], node2_pt[1]), 0.1)

    def test_genuine_midblock_termination_splits_osm_edge_honestly(self):
        # Single long OSM block 0..200 between two intersections
        osm = _make_osm(
            {1: (0, 0), 2: (200, 0), 3: (0, 80), 4: (200, 80)},
            [
                (10, [1, 2], {"highway": "secondary"}),
                (11, [1, 3], {"highway": "residential"}),
                (12, [2, 4], {"highway": "residential"}),
            ],
        )
        # GIS lane genuinely stops mid-block at x=90 (110 m > 30 m from node 2)
        fc = {
            "type": "FeatureCollection",
            "features": [_make_feature([(0, 2), (90, 2)], route_category="lanes")],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(len(out["features"]), 1)
        self.assertEqual(stats["midblock_splits"], 1)
        coords = out["features"][0]["geometry"]["coordinates"]
        self.assertAlmostEqual(polyline_length_m(coords), 90.0, delta=2.0)
        end_pt = coords[-1]
        node2_pt = _pt(200, 0)
        self.assertGreater(point_distance_m(end_pt[0], end_pt[1], node2_pt[0], node2_pt[1]), 100.0)

    def test_intersection_gap_bridging_up_to_55m_and_not_over_55m(self):
        # 2-edge intersection crossing totaling 40 m (20 m + 20 m) MUST bridge
        osm_short = _make_osm(
            {
                1: (0, 0), 2: (100, 0), 3: (120, 0), 4: (140, 0), 5: (240, 0),
                10: (120, -60), 11: (120, 60),
            },
            [
                (100, [1, 2], {"highway": "secondary"}),
                (101, [2, 3, 4], {"highway": "secondary"}),
                (102, [4, 5], {"highway": "secondary"}),
                (103, [10, 3, 11], {"highway": "tertiary"}),
            ],
        )
        fc_short = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (100, 0)], route_category="lanes", bike_tier=3),
                _make_feature([(140, 0), (240, 0)], route_category="lanes", bike_tier=3),
            ],
        }
        out_short, stats_short = osm_conflation.run(fc_short, {"osm_data": osm_short})
        self.assertEqual(stats_short["intersection_gaps_bridged"], 1)
        self.assertEqual(stats_short["bridged_osm_edges"], 2)
        total_km = sum(polyline_length_m(f["geometry"]["coordinates"]) for f in out_short["features"])
        self.assertAlmostEqual(total_km, 240.0, delta=1.5)

        # 80 m gap (> 55 m) MUST NOT bridge
        osm_long = _make_osm(
            {1: (0, 0), 2: (100, 0), 3: (180, 0), 4: (280, 0), 10: (100, 50), 11: (180, 50)},
            [
                (100, [1, 2, 3, 4], {"highway": "secondary"}),
                (101, [2, 10], {"highway": "residential"}),
                (102, [3, 11], {"highway": "residential"}),
            ],
        )
        fc_long = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (100, 0)], route_category="lanes", bike_tier=3),
                _make_feature([(180, 0), (280, 0)], route_category="lanes", bike_tier=3),
            ],
        }
        out_long, stats_long = osm_conflation.run(fc_long, {"osm_data": osm_long})
        self.assertEqual(stats_long.get("intersection_gaps_bridged", 0), 0)
        self.assertEqual(len(out_long["features"]), 2)

    def test_unmatched_gis_trail_preserved_and_snapped_respecting_layer(self):
        # Ground-level OSM path with node 2 at (100, 0), plus an overpass bridge (layer=1) node 10 at (100, 2)
        osm = _make_osm(
            {
                1: (100, -100), 2: (100, 0), 3: (100, 100),
                10: (100, 2), 11: (100, 120),
            },
            [
                (50, [1, 2, 3], {"highway": "cycleway"}),
                (51, [10, 11], {"highway": "cycleway", "bridge": "yes", "layer": "1"}),
            ],
        )
        # Unmatched GIS trail running east-west, ending at (90, 0) (10 m <= 15 m from ground node 2)
        # and an existing matched north-south trail on way 50
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(100, -100), (100, 100)], route_category="paths", path_subtype="paved"),
                _make_feature([(0, 0), (90, 0)], route_category="paths", path_subtype="paved", label_name="New Park Path"),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(stats["gis_unmatched_full_fallback"], 1)
        self.assertEqual(stats["fallback_endpoints_snapped"], 1)

        fb = next(f for f in out["features"] if f["properties"]["label_name"] == "New Park Path")
        end_pt = fb["geometry"]["coordinates"][-1]
        node2_pt = _pt(100, 0)
        self.assertLess(point_distance_m(end_pt[0], end_pt[1], node2_pt[0], node2_pt[1]), 0.1)

        # Now test layer mismatch: ONLY an overpass bridge (layer=1) exists near the ground trail -> MUST NOT snap!
        osm_bridge_only = _make_osm(
            {10: (100, 0), 11: (100, 100), 12: (200, 0)},
            [
                (51, [10, 11], {"highway": "cycleway", "bridge": "yes", "layer": "1"}),
                (52, [10, 12], {"highway": "cycleway", "bridge": "yes", "layer": "1"}),
            ],
        )
        fc_ground = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (92, 0)], route_category="paths", path_subtype="paved", label_name="Ground Trail"),
            ],
        }
        out_g, stats_g = osm_conflation.run(fc_ground, {"osm_data": osm_bridge_only})
        self.assertEqual(stats_g.get("fallback_endpoints_snapped", 0), 0)
        end_g = out_g["features"][0]["geometry"]["coordinates"][-1]
        orig_end = _pt(92, 0)
        self.assertLess(point_distance_m(end_g[0], end_g[1], orig_end[0], orig_end[1]), 0.1)

    def test_offstreet_creek_path_never_collapses_onto_parallel_road(self):
        # Only a parallel arterial OSM road at y=0 (no OSM off-street path mapped yet)
        osm = _make_osm(
            {1: (0, 0), 2: (300, 0)},
            [(10, [1, 2], {"highway": "primary", "name": "Arapahoe Ave"})],
        )
        # Official separated creek path 12 m north of the road
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 12), (300, 12)],
                    route_category="paths",
                    path_subtype="paved",
                    label_name="Boulder Creek Path",
                    featured_route="boulder-creek-path",
                    bike_tier=1,
                ),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(stats.get("conflated_osm_features", 0), 0)
        self.assertEqual(stats["gis_unmatched_full_fallback"], 1)
        self.assertEqual(len(out["features"]), 1)
        # Path stays at y=+12 m, NOT snapped down to y=0 road!
        for _lon, lat in out["features"][0]["geometry"]["coordinates"]:
            self.assertAlmostEqual((lat - LAT0) * M_PER_DEG_LAT, 12.0, delta=0.2)

    def test_forbidden_highways_ignored_and_official_loops_preserved(self):
        osm = _make_osm(
            {1: (0, 0), 2: (200, 0), 3: (0, 50), 4: (200, 50)},
            [
                (10, [1, 2], {"highway": "motorway"}),
                (11, [3, 4], {"highway": "trunk", "bicycle": "no"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 2), (200, 2)], route_category="lanes"),
                _make_feature(
                    [(0, 52), (200, 52)],
                    route_category="featured",
                    source_region="official_loop",
                    featured_route="b180",
                    label_name="B-180 Loop",
                    bike_tier=1,
                ),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(stats["osm_ways_kept"], 0)
        self.assertEqual(len(out["features"]), 2)

    def test_short_under_10m_osm_edges_preserved_and_coalesced(self):
        # Chain of short 4 m OSM edges (e.g. curved bridge/intersection micro-edges) must never be dropped
        osm = _make_osm(
            {
                1: (0, 0), 2: (4, 0), 3: (8, 0), 4: (12, 0), 5: (16, 0), 6: (50, 0),
                10: (4, 20), 11: (8, 20), 12: (12, 20), 13: (16, 20),
            },
            [
                (100, [1, 2, 3, 4, 5, 6], {"highway": "cycleway"}),
                (101, [2, 10], {"highway": "footway"}),
                (102, [3, 11], {"highway": "footway"}),
                (103, [4, 12], {"highway": "footway"}),
                (104, [5, 13], {"highway": "footway"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 0), (50, 0)],
                    route_category="paths",
                    path_subtype="paved",
                    featured_route="us36_bikeway",
                    label_name="US 36 Bikeway",
                    bike_tier=1,
                ),
            ],
        }
        out, _stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(len(out["features"]), 1)
        self.assertAlmostEqual(polyline_length_m(out["features"][0]["geometry"]["coordinates"]), 50.0, delta=0.5)

    def test_corunning_distinct_featured_routes_both_preserved(self):
        osm = _make_osm({1: (0, 0), 2: (200, 0)}, [(10, [1, 2], {"highway": "cycleway"})])
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 0), (200, 0)],
                    route_category="paths",
                    path_subtype="paved",
                    featured_route="big_dry_creek",
                    label_name="Big Dry Creek Trail",
                    bike_tier=1,
                ),
                _make_feature(
                    [(0, 2), (200, 2)],
                    route_category="paths",
                    path_subtype="paved",
                    featured_route="us36_bikeway",
                    label_name="US 36 Bikeway",
                    bike_tier=1,
                ),
            ],
        }
        out, _stats = osm_conflation.run(fc, {"osm_data": osm})
        slugs = {f["properties"]["featured_route"] for f in out["features"]}
        self.assertEqual(slugs, {"big_dry_creek", "us36_bikeway"})

    def test_review_hardening_whitespace_stale_dumps_3d_layers_and_excursions(self):
        # 1. Whitespace-only labels/names are cleaned & 3D elevation ordinates preserved
        f3d = _make_feature([(0, 0), (100, 0)], route_category="paths", path_subtype="paved", label_name="   ", name="  ")
        f3d["geometry"]["coordinates"] = [
            [f3d["geometry"]["coordinates"][0][0], f3d["geometry"]["coordinates"][0][1], 1650.5],
            [f3d["geometry"]["coordinates"][1][0], f3d["geometry"]["coordinates"][1][1], 1655.0],
        ]
        hyg_out, hyg_stats = gis_hygiene.run({"type": "FeatureCollection", "features": [f3d]})
        self.assertEqual(hyg_stats["junk_labels_stripped"], 1)
        self.assertEqual(hyg_out["features"][0]["properties"]["label_name"], "")
        self.assertEqual(hyg_out["features"][0]["properties"]["name"], "Unnamed Path")

        from tile_pipeline.common import copy_feature
        copied_3d = copy_feature(f3d)
        self.assertEqual(len(copied_3d["geometry"]["coordinates"][0]), 3)
        self.assertAlmostEqual(copied_3d["geometry"]["coordinates"][0][2], 1650.5)

        # 2. Stale stage dumps are removed when a subsequent run skips that stage, and
        #    build_bike_routes_tiles returns None when compile_pmtiles is skipped
        fc_small = {"type": "FeatureCollection", "features": [_make_feature([(0, 0), (100, 0)])]}
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = os.path.join(tmpdir, "in.geojson")
            with open(in_path, "w", encoding="utf-8") as handle:
                json.dump(fc_small, handle)
            dump_dir = os.path.join(tmpdir, "dumps")
            os.makedirs(dump_dir, exist_ok=True)
            stale_file = os.path.join(dump_dir, "03_conflate_gis_to_osm.geojson")
            with open(stale_file, "w", encoding="utf-8") as handle:
                handle.write("{}")
            res = build_tiles.build_bike_routes_tiles(
                output_path=os.path.join(tmpdir, "unused.pmtiles"),
                input_geojson=in_path,
                source="gis",
                only_stages=["ingest_gis", "gis_hygiene"],
                dump_stages_dir=dump_dir,
            )
            self.assertIsNone(res)
            self.assertFalse(os.path.exists(stale_file))

        # 3. Ground-level route prefers ground-level OSM road over stacked bridge (layer=1)
        osm_stacked = _make_osm(
            {1: (0, 0), 2: (200, 0), 3: (0, 2), 4: (200, 2)},
            [
                (10, [1, 2], {"highway": "secondary", "bridge": "yes", "layer": "1"}),
                (11, [3, 4], {"highway": "secondary"}),
            ],
        )
        fc_ground = {"type": "FeatureCollection", "features": [_make_feature([(0, 0.5), (200, 0.5)], route_category="lanes")]}
        out_stacked, _ = osm_conflation.run(fc_ground, {"osm_data": osm_stacked})
        self.assertEqual(len(out_stacked["features"]), 1)
        # Should snap to ground road at y=2 m rather than closer bridge at y=0 m
        avg_y = sum((p[1] - LAT0) * M_PER_DEG_LAT for p in out_stacked["features"][0]["geometry"]["coordinates"]) / 2
        self.assertAlmostEqual(avg_y, 2.0, delta=0.2)

        # 4. Long interior unmatched excursion (>= 25 m) off & back onto the same OSM edge is preserved
        osm_single = _make_osm({1: (0, 0), 2: (300, 0)}, [(10, [1, 2], {"highway": "cycleway"})])
        fc_excursion = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 0), (80, 0), (100, 40), (200, 40), (220, 0), (300, 0)],
                    route_category="paths",
                    path_subtype="paved",
                )
            ],
        }
        out_exc, stats_exc = osm_conflation.run(fc_excursion, {"osm_data": osm_single})
        self.assertGreaterEqual(stats_exc.get("gis_interior_crossing_preserved", 0), 1)
        total_len = sum(polyline_length_m(f["geometry"]["coordinates"]) for f in out_exc["features"])
        self.assertGreater(total_len, 320.0)

    def test_connected_sidepath_intersection_box_never_starbursts_to_road_center(self):
        # Reproduces East 10th Ave & Ash St (Broomfield): 6 connected off-street sidepath
        # segments forming a crosswalk perimeter box around an unmarked road intersection
        # (node 1 at (0, 0)), plus a separate short crosswalk near a bike-lane intersection.
        osm = _make_osm(
            {
                1: (0, 0),
                2: (-100, 0),
                3: (100, 0),
                4: (0, -100),
                5: (0, 100),
            },
            [
                (10, [2, 1, 3], {"highway": "residential", "name": "East 10th Avenue"}),
                (11, [4, 1, 5], {"highway": "residential", "name": "Ash Street"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(-80, 7), (-8, 7)], route_category="paths", path_subtype="sidepath"),
                _make_feature([(-8, 7), (6, 9)], route_category="paths", path_subtype="sidepath"),
                _make_feature([(6, 9), (7, -4)], route_category="paths", path_subtype="sidepath"),
                _make_feature([(7, -4), (7, -7), (5, -7)], route_category="paths", path_subtype="sidepath"),
                _make_feature([(5, -7), (-7, -7)], route_category="paths", path_subtype="sidepath"),
                _make_feature([(-7, -7), (-66, -16)], route_category="paths", path_subtype="sidepath"),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(stats.get("fallback_endpoints_snapped", 0), 0)
        center = _pt(0, 0)
        for feat in out["features"]:
            coords = feat["geometry"]["coordinates"]
            # No vertex should be dragged into the (0, 0) street center
            for lon, lat in coords:
                self.assertGreater(point_distance_m(lon, lat, center[0], center[1]), 5.0)
            # No open crosswalk segment should be closed into a triangle
            self.assertGreater(
                point_distance_m(coords[0][0], coords[0][1], coords[-1][0], coords[-1][1]),
                2.0,
            )

        # Even when the crossroad HAS a bike lane at (0, 0), already-connected crosswalk corners
        # must NOT starburst into (0, 0) and a single short unattached segment must NOT snap both
        # ends onto (0, 0).
        fc_with_lane = {
            "type": "FeatureCollection",
            "features": fc["features"]
            + [
                _make_feature([(-100, 0), (100, 0)], route_category="lanes"),
                _make_feature([(-5, 6), (5, 6)], route_category="paths", path_subtype="sidepath"),
            ],
        }
        out2, _stats2 = osm_conflation.run(fc_with_lane, {"osm_data": osm})
        for feat in out2["features"]:
            if feat["properties"]["route_category"] != "paths":
                continue
            coords = feat["geometry"]["coordinates"]
            self.assertGreater(
                point_distance_m(coords[0][0], coords[0][1], coords[-1][0], coords[-1][1]),
                2.0,
            )

    def test_offstreet_trail_never_fabricates_crossing_across_unmarked_road(self):
        # Reproduces The Field Trail x East 10th Ave (Broomfield):
        # - South trail runs north and ends at y=0 (south sidewalk) in official GIS
        # - OSM path way extends 8 m further north to touch unmarked residential road at y=8
        # - North sidepath runs east-west at y=16 (no crosswalk exists in GIS or OSM)
        # Conflation must NOT extend the trail into the road at y=8 and must NOT draw a
        # synthetic T-junction crossing across East 10th Ave to y=16.
        osm = _make_osm(
            {
                1: (-100, 8),
                2: (0, 8),
                3: (100, 8),
                10: (0, -80),
                11: (0, 0),
            },
            [
                (10, [1, 2, 3], {"highway": "residential", "name": "East 10th Avenue"}),
                (20, [10, 11, 2], {"highway": "path"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, -80), (0, 0)], route_category="paths", path_subtype="soft", name="The Field Trail"),
                _make_feature([(-60, 16), (60, 16)], route_category="paths", path_subtype="sidepath", name="North Sidepath"),
            ],
        }
        out, _stats = osm_conflation.run(fc, {"osm_data": osm})
        field_feats = [f for f in out["features"] if f["properties"].get("name") == "The Field Trail"]
        self.assertEqual(len(field_feats), 1)
        max_y_m = max((p[1] - LAT0) * M_PER_DEG_LAT for p in field_feats[0]["geometry"]["coordinates"])
        # Trail must stop honestly near the south sidewalk (y ≈ 0), well south of the road (y=8) and north sidepath (y=16)
        self.assertLess(max_y_m, 2.0)

        # Mixed non-LineString passthrough features (Point) + >1 km crossing segments must not crash or skip indexing
        pt_feat = {"type": "Feature", "properties": {"name": "POI"}, "geometry": {"type": "Point", "coordinates": _pt(0, 0)}}
        long_cross = _make_feature([(-1200, 0), (1200, 0)], route_category="paths", path_subtype="sidepath", name="Long Corridor")
        fc_mixed = {"type": "FeatureCollection", "features": [pt_feat, long_cross] + fc["features"]}
        out_mixed, _ = osm_conflation.run(fc_mixed, {"osm_data": osm})
        self.assertTrue(any((f.get("geometry") or {}).get("type") == "Point" for f in out_mixed["features"]))

    def test_distinct_parallel_osm_paths_8m_apart_never_collapse_via_claim_gravity(self):
        # Reproduces US 36 Bikeway (y=0, featured, local GIS) + Pond Trail (y=-8, DRCOG)
        # sitting on two distinct parallel OSM cycleways 8 m apart with a short connector spur.
        osm = _make_osm(
            {
                1: (0, 0), 2: (100, 0), 3: (200, 0),
                4: (0, -8), 5: (100, -8), 6: (200, -8),
            },
            [
                (10, [1, 2, 3], {"highway": "cycleway", "name": "US 36 Bikeway"}),
                (11, [4, 5, 6], {"highway": "cycleway", "name": "Pond Trail"}),
                (12, [2, 5], {"highway": "cycleway"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 0), (200, 0)],
                    route_category="paths",
                    path_subtype="paved",
                    featured_route="us36_bikeway",
                    source_region="broomfield",
                    name="US 36 Bikeway",
                    label_name="US 36 Bikeway",
                    bike_tier=1,
                ),
                _make_feature(
                    [(0, -10.5), (200, -10.5)],
                    route_category="paths",
                    path_subtype="paved",
                    source_region="drcog",
                    name="DRCOG Bikeway",
                    label_name="US 36 Bikeway Access / Pond Trail",
                    bike_tier=3,
                ),
                _make_feature(
                    [(100, 0), (100, -8)],
                    route_category="paths",
                    path_subtype="paved",
                    source_region="broomfield",
                    name="Trail Access Spur",
                ),
            ],
        }
        out, _stats = osm_conflation.run(fc, {"osm_data": osm})
        pond_feats = [f for f in out["features"] if "Pond Trail" in (f["properties"].get("label_name") or "")]
        # Split cleanly at the T-junction node 5 where the connector spur joins Pond Trail
        self.assertEqual(len(pond_feats), 2)
        total_pond_len = sum(polyline_length_m(f["geometry"]["coordinates"]) for f in pond_feats)
        self.assertAlmostEqual(total_pond_len, 200.0, delta=1.0)
        # Pond Trail stays on its own OSM way at y = -8 m rather than collapsing onto US 36 at y = 0
        for pf in pond_feats:
            for _lon, lat in pf["geometry"]["coordinates"]:
                self.assertAlmostEqual((lat - LAT0) * M_PER_DEG_LAT, -8.0, delta=0.5)

    def test_divided_boulevard_splits_to_z15_dual_carriageways_and_caps_median_at_z14(self):
        # Divided boulevard: EB oneway at y=-8m (west->east), WB oneway at y=+8m (east->west),
        # with GIS single median centerline at y=0m.
        osm = _make_osm(
            {
                1: (0, -8),
                2: (100, -8),
                3: (200, -8),
                4: (200, 8),
                5: (100, 8),
                6: (0, 8),
            },
            [
                (10, [1, 2, 3], {"highway": "primary", "oneway": "yes", "cycleway:right": "lane"}),
                (11, [4, 5, 6], {"highway": "primary", "oneway": "yes", "cycleway:right": "lane"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 0), (200, 0)],
                    route_category="lanes",
                    facility_type="On-Street Bike Lane",
                    label_name="Baseline Rd",
                    bike_tier=2,
                )
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(stats.get("divided_boulevard_medians_capped_z14"), 1)
        self.assertEqual(stats.get("divided_carriageway_z15_features"), 2)

        overview_feats = [f for f in out["features"] if f["properties"].get("divided_overview")]
        detail_feats = [f for f in out["features"] if f["properties"].get("divided_carriageway")]
        self.assertEqual(len(overview_feats), 1)
        self.assertEqual(len(detail_feats), 2)

        # Overview spine retires at z14 and stays centered
        self.assertEqual(overview_feats[0]["tippecanoe"]["maxzoom"], 14)
        self.assertEqual(overview_feats[0]["properties"]["lane_side"], "center")

        # Both carriageways appear at z15+, forward-oriented (EB goes +x, WB goes -x), lane_side=right
        dirs = []
        for df in detail_feats:
            self.assertEqual(df["tippecanoe"]["minzoom"], 15)
            self.assertEqual(df["properties"]["lane_side"], "right")
            self.assertEqual(df["properties"]["road_class"], "major")
            self.assertEqual(df["properties"]["onroad_subtype"], "lane")
            self.assertTrue(df["properties"]["is_oneway"])
            coords = df["geometry"]["coordinates"]
            dx = coords[-1][0] - coords[0][0]
            avg_y = sum((p[1] - LAT0) * M_PER_DEG_LAT for p in coords) / len(coords)
            dirs.append((round(avg_y), 1 if dx > 0 else -1))
        self.assertEqual(sorted(dirs), [(-8, 1), (8, -1)])

        # Run through Stages 4 + 5 (overview_select + overview_optimize):
        # divided_carriageway stays locked at z15 and median keeps maxzoom=14!
        from tile_pipeline import overview_optimize, overview_select

        sel_out, _ = overview_select.run(out)
        opt_out, _ = overview_optimize.run(sel_out)
        opt_details = [f for f in opt_out["features"] if f["properties"].get("divided_carriageway")]
        opt_overviews = [f for f in opt_out["features"] if f["properties"].get("divided_overview")]
        self.assertEqual(len(opt_details), 2)
        self.assertTrue(all(f["tippecanoe"]["minzoom"] == 15 for f in opt_details))
        self.assertEqual(len(opt_overviews), 1)
        self.assertEqual(opt_overviews[0]["tippecanoe"]["maxzoom"], 14)

    def test_onroad_subtype_sharrow_vs_quiet_and_oneway_lane_side_preservation(self):
        # 1. Designated route on residential street WITHOUT sharrow -> quiet_route
        # 2. Designated route on residential street WITH cycleway=shared_lane -> sharrow
        # 3. Oneway=-1 street with cycleway:left=lane -> normalized forward with lane_side=right
        # 4. Two-way secondary street with cycleway:both=lane -> lane_side=both, road_class=major
        # 5. Multi-segment oneway=yes chain preserves forward u -> v direction through coalescing
        osm = _make_osm(
            {
                1: (0, 0),
                2: (150, 0),
                3: (0, 60),
                4: (150, 60),
                5: (0, 120),
                6: (150, 120),
                7: (0, 180),
                8: (150, 180),
                9: (200, 240),
                10: (100, 240),
                11: (0, 240),
                12: (100, 290),  # side street creating degree-3 node at 10 to test split + coalesce
            },
            [
                (100, [1, 2], {"highway": "residential"}),
                (101, [3, 4], {"highway": "residential", "cycleway": "shared_lane"}),
                (102, [5, 6], {"highway": "tertiary", "oneway": "-1", "cycleway:left": "lane"}),
                (103, [7, 8], {"highway": "secondary", "cycleway:both": "lane"}),
                (104, [9, 10, 11], {"highway": "secondary", "oneway": "yes", "cycleway:right": "track"}),
                (105, [10, 12], {"highway": "residential"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (150, 0)], route_category="designated", facility_type="Designated Bike Route", label_name="Quiet St"),
                _make_feature([(0, 60), (150, 60)], route_category="designated", facility_type="Designated Bike Route", label_name="Sharrow St"),
                _make_feature([(0, 120), (150, 120)], route_category="lanes", facility_type="On-Street Bike Lane", label_name="Reverse Oneway"),
                _make_feature([(0, 180), (150, 180)], route_category="lanes", facility_type="On-Street Bike Lane", label_name="TwoWay Major"),
                _make_feature([(200, 240), (0, 240)], route_category="protected", facility_type="Protected Bike Lane", label_name="WB Protected"),
            ],
        }
        out, _ = osm_conflation.run(fc, {"osm_data": osm})
        by_lbl = {f["properties"]["label_name"]: f for f in out["features"]}

        self.assertEqual(by_lbl["Quiet St"]["properties"]["onroad_subtype"], "quiet_route")
        self.assertEqual(by_lbl["Quiet St"]["properties"]["lane_side"], "center")
        self.assertEqual(by_lbl["Quiet St"]["properties"]["road_class"], "minor")

        self.assertEqual(by_lbl["Sharrow St"]["properties"]["onroad_subtype"], "sharrow")
        self.assertEqual(by_lbl["Sharrow St"]["properties"]["lane_side"], "center")

        # oneway=-1 normalized to east->west (dx < 0) and cycleway:left swapped to lane_side=right!
        rev_f = by_lbl["Reverse Oneway"]
        self.assertEqual(rev_f["properties"]["lane_side"], "right")
        self.assertTrue(rev_f["properties"]["is_oneway"])
        self.assertLess(rev_f["geometry"]["coordinates"][-1][0], rev_f["geometry"]["coordinates"][0][0])

        self.assertEqual(by_lbl["TwoWay Major"]["properties"]["lane_side"], "both")
        self.assertEqual(by_lbl["TwoWay Major"]["properties"]["road_class"], "major")
        self.assertFalse(by_lbl["TwoWay Major"]["properties"]["is_oneway"])

        # WB Protected split at node 10 and coalesced strictly forward (200 -> 0, dx < 0)
        wb_f = by_lbl["WB Protected"]
        self.assertEqual(wb_f["properties"]["onroad_subtype"], "protected")
        self.assertEqual(wb_f["properties"]["lane_side"], "right")
        self.assertTrue(wb_f["properties"]["is_oneway"])
        self.assertLess(wb_f["geometry"]["coordinates"][-1][0], wb_f["geometry"]["coordinates"][0][0])

    def test_north_sidepath_never_matches_south_sidewalk_across_road_or_drops_anchored_stub(self):
        # Reproduces W 136th Ave / Kohl St:
        # - Road centerline at y = 0 m
        # - OSM south sidewalk at y = -10 m (continuous 0..240 m)
        # - OSM north path ONLY from x = 120..145 m (25 m < 32 m whisker threshold) + crossing 145..160 m
        # - GIS north sidepath runs continuously 0..240 m at y = +9 m (19 m from south sidewalk, across road!)
        osm = _make_osm(
            {
                1: (0, 0), 2: (240, 0),          # road centerline
                3: (0, -10), 4: (240, -10),      # south sidewalk (across road)
                5: (120, 9), 6: (145, 9),        # short 25 m north path
                7: (160, 9),                     # north crossing continuation
            },
            [
                (10, [1, 2], {"highway": "tertiary", "cycleway:both": "lane"}),
                (11, [3, 4], {"highway": "footway", "footway": "sidewalk"}),
                (12, [5, 6], {"highway": "path", "surface": "concrete"}),
                (13, [6, 7], {"highway": "footway", "footway": "crossing"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (240, 0)], route_category="lanes", name="136th Ave"),
                _make_feature([(0, -10), (240, -10)], route_category="paths", path_subtype="sidepath", name="South Sidepath"),
                _make_feature([(0, 9), (145, 9)], route_category="paths", path_subtype="sidepath", name="North West"),
                _make_feature([(145, 9), (160, 9)], route_category="paths", path_subtype="sidepath", name="North Cross"),
                _make_feature([(160, 9), (240, 9)], route_category="paths", path_subtype="sidepath", name="North East"),
            ],
        }
        out, _ = osm_conflation.run(fc, {"osm_data": osm})
        paths = [f for f in out["features"] if f["properties"]["route_category"] == "paths"]
        north_paths = [
            f for f in paths
            if all((pt[1] - LAT0) * M_PER_DEG_LAT > 4.0 for pt in f["geometry"]["coordinates"])
        ]
        # No diagonal cross-road segment should ever span from y < 0 to y > 0
        for f in paths:
            ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in f["geometry"]["coordinates"]]
            self.assertFalse(min(ys) < -2.0 and max(ys) > 2.0, f"Fabricated cross-road path: {ys}")
        # North sidepath stays intact along the full 240 m corridor including the 25 m anchored OSM stub!
        north_len = sum(polyline_length_m(f["geometry"]["coordinates"]) for f in north_paths)
        self.assertAlmostEqual(north_len, 240.0, delta=3.0)

    def test_sidepath_crosswalk_never_snaps_onto_residential_footway_13m_away(self):
        # Reproduces Sandra Lane south sidewalk:
        # - OSM sidewalks end at x=80 and x=100 (20 m unmapped crosswalk gap at y=0)
        # - Unrelated residential footway runs 13 m south (y=-13) across x=60..120
        # - GIS crosswalk (x=80..100, y=0) must stay at y=0 and bridge the two sidewalks,
        #   never snapping 13 m south onto the residential footway!
        osm = _make_osm(
            {
                1: (0, 0), 2: (80, 0),
                3: (100, 0), 4: (180, 0),
                5: (60, -13), 6: (90, -13), 7: (120, -13),
            },
            [
                (10, [1, 2], {"highway": "footway", "footway": "sidewalk"}),
                (11, [3, 4], {"highway": "footway", "footway": "sidewalk"}),
                (12, [5, 6, 7], {"highway": "footway", "surface": "paved"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (80, 0)], route_category="paths", path_subtype="sidepath", name="West SW"),
                _make_feature([(80, 0), (100, 0)], route_category="paths", path_subtype="sidepath", name="Crosswalk"),
                _make_feature([(100, 0), (180, 0)], route_category="paths", path_subtype="sidepath", name="East SW"),
            ],
        }
        out, _ = osm_conflation.run(fc, {"osm_data": osm})
        paths = [f for f in out["features"] if f["properties"]["route_category"] == "paths"]
        # Every output vertex stays at y ≈ 0 (none pulled onto the y=-13 residential footway!)
        for f in paths:
            for _lon, lat in f["geometry"]["coordinates"]:
                self.assertAlmostEqual((lat - LAT0) * M_PER_DEG_LAT, 0.0, delta=1.0)
        total_len = sum(polyline_length_m(f["geometry"]["coordinates"]) for f in paths)
        self.assertAlmostEqual(total_len, 180.0, delta=2.0)

    def test_divided_median_split_expands_partial_opposing_carriageway_stub(self):
        # Reproduces Spader Way median split:
        # - South of y=0 is undivided two-way (cycleway:both=lane)
        # - North of y=0 splits into NB (x=+4, y=0..60) and SB (x=-4, y=60..0) oneway=yes carriageways
        # - A single GIS centerline runs straight up x=0, which brushes the southern 12 m tail of SB
        #   near the split nose while pairing NB+SB across the median. Both NB and SB must get full
        #   ~60 m coverage instead of leaving SB truncated to a short bottom stub.
        osm = _make_osm(
            {
                1: (0, -60),
                2: (0, 0),
                3: (5, 15),
                4: (5, 60),
                5: (-5, 60),
                6: (-5, 15),
            },
            [
                (10, [1, 2], {"highway": "residential", "cycleway:both": "lane", "name": "Spader Way"}),
                (11, [2, 3, 4], {"highway": "residential", "oneway": "yes", "cycleway:right": "lane", "name": "Spader Way"}),
                (12, [5, 6, 2], {"highway": "residential", "oneway": "yes", "cycleway:right": "lane", "name": "Spader Way"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, -60), (0, 0), (0, 60)], route_category="lanes", name="SPADER WY"),
            ],
        }
        out, _ = osm_conflation.run(fc, {"osm_data": osm})
        oneway_lanes = [
            f for f in out["features"]
            if f["properties"].get("route_category") == "lanes" and f["properties"].get("is_oneway")
        ]
        # Both NB and SB carriageways must be covered over ~55-65 m (no 11 m stub!)
        self.assertEqual(len(oneway_lanes), 2)
        for feat in oneway_lanes:
            self.assertGreater(polyline_length_m(feat["geometry"]["coordinates"]), 50.0)

    def test_asymmetric_dual_facility_and_single_side_curb_inference_and_split_bike_crossing(self):
        # 1. Reproduces 13th St north of Spruce: cycleway:right=lane + cycleway:left=shared_lane
        #    -> keeps right bike lane AND emits z15 companion sharrow!
        # 2. Reproduces 13th St across Spruce: oneway=no, cycleway=shared_lane, GIS lane strictly
        #    on LEFT side (-3.5 m) -> infers lane_side='left' (not 'both'!) + companion sharrow.
        # 3. Reproduces Iris & 15th: footway=crossing split at arterial median node where GIS only
        #    claims north half -> completes south half + bicycle=designated ramp into 15th St!
        osm = _make_osm(
            {
                # 13th St N-S corridor at x=0
                1: (0, 0),
                2: (0, 20),
                3: (0, 60),
                # Iris & 15th at x=200
                10: (140, 100),
                11: (200, 100),  # median crossing node on Iris
                12: (260, 100),
                13: (200, 110),  # north MUP node
                14: (200, 90),   # south curb of Iris crossing
                15: (204, 80),   # 15th St connection node
                16: (204, 20),   # 15th St south
            },
            [
                (100, [1, 2], {"highway": "residential", "oneway": "no", "cycleway": "shared_lane", "name": "13th St"}),
                (101, [2, 3], {"highway": "tertiary", "cycleway:right": "lane", "cycleway:left": "shared_lane", "name": "13th St"}),
                (102, [10, 11, 12], {"highway": "secondary", "cycleway:both": "lane", "name": "Iris Ave"}),
                (103, [13, 11, 14], {"highway": "path", "footway": "crossing", "bicycle": "designated"}),
                (104, [14, 15], {"highway": "path", "bicycle": "designated"}),
                (105, [15, 16], {"highway": "residential", "cycleway:both": "shared_lane", "name": "15th St"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                # Left-offset GIS bike lane on way 100 (x=-3.5m -> left of 0->20 northbound!)
                _make_feature([(-3.5, 0), (-3.5, 20)], route_category="lanes", facility_type="On-Street Bike Lane", label_name="13th St"),
                _make_feature([(3.5, 20), (3.5, 60)], route_category="lanes", facility_type="On-Street Bike Lane", label_name="13th St"),
                # Iris Ave bike lane + 15th St sharrow + north MUP crossing stub only (y=110->108)
                _make_feature([(140, 100), (260, 100)], route_category="lanes", facility_type="On-Street Bike Lane", label_name="Iris Ave"),
                _make_feature([(204, 80), (204, 20)], route_category="designated", facility_type="Designated Bike Route", label_name="15th St"),
                _make_feature([(200, 110), (200, 108)], route_category="paths", path_subtype="paved", facility_type="Multi-Use Path", label_name="Iris Ave"),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        # Single-side curb inference on way 100: lane_side == 'left', NOT 'both'
        lanes_13 = [f for f in out["features"] if f["properties"].get("label_name") == "13th St" and f["properties"].get("route_category") == "lanes"]
        sides_13 = sorted(f["properties"].get("lane_side") for f in lanes_13)
        self.assertEqual(sides_13, ["left", "right"])
        # Dual-facility companion sharrows preserved through post-hygiene!
        sharrows_13 = [f for f in out["features"] if f["properties"].get("label_name") == "13th St" and f["properties"].get("onroad_subtype") == "sharrow"]
        self.assertGreaterEqual(len(sharrows_13), 1)
        # Split bike crossing completed all the way from y=110 down to 15th St at y=80!
        self.assertGreaterEqual(stats.get("split_bike_crossing_completed", 0), 2)
        iris_paths = [f for f in out["features"] if f["properties"].get("route_category") == "paths"]
        min_y = min((pt[1] - LAT0) * M_PER_DEG_LAT for f in iris_paths for pt in f["geometry"]["coordinates"])
        self.assertAlmostEqual(min_y, 80.0, delta=1.5)

    def test_protected_contraflow_matches_separate_osm_cycleway_and_twoway_sharrows_split(self):
        # Reproduces 13th St south of Spruce:
        # - Physical contraflow highway=cycleway (oneway=yes, southbound) at x = -7 m (west of median)
        # - Parallel northbound oneway car roadway at x = 0 m with cycleway:right=shared_lane
        # - Plus a two-way sharrow street at x = 60 m -> must split into 2 opposing z15 sharrow lanes!
        from tile_pipeline.pavement import prepare_curb_snapped_bike_features

        osm = _make_osm(
            {
                1: (-7, 100), 2: (-7, 0),   # southbound contraflow cycleway (west of median)
                3: (0, 0),    4: (0, 100),  # northbound oneway car roadway
                5: (60, 0),   6: (60, 100), # two-way sharrow street
            },
            [
                (10, [1, 2], {"highway": "cycleway", "oneway": "yes"}),
                (11, [3, 4], {"highway": "residential", "oneway": "yes", "cycleway:left": "separate", "cycleway:right": "shared_lane", "name": "13th St"}),
                (12, [5, 6], {"highway": "residential", "cycleway:both": "shared_lane", "name": "15th St"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(-7, 100), (-7, 0)], route_category="protected", facility_type="Contra Flow Bike Lane", label_name="13th St"),
                _make_feature([(0, 0), (0, 100)], route_category="designated", facility_type="Designated Bike Route", label_name="13th St"),
                _make_feature([(60, 0), (60, 100)], route_category="designated", facility_type="Designated Bike Route", label_name="15th St"),
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertEqual(stats.get("protected_matched_separate_cycleway"), 1)

        snapped, pstats = prepare_curb_snapped_bike_features(out["features"], [])
        z15_feats = [f for f in snapped if (f.get("tippecanoe") or {}).get("maxzoom", 15) >= 15]

        # Contraflow stays on exact x = -7 m cycleway west of median (NOT pulled to x = 0!), southbound!
        prot = [f for f in z15_feats if f["properties"].get("route_category") == "protected"]
        self.assertEqual(len(prot), 1)
        self.assertTrue(prot[0]["properties"].get("separate_cycleway"))
        self.assertTrue(prot[0]["properties"].get("is_oneway"))
        xs = [(pt[0] - LON0) * M_PER_DEG_LON for pt in prot[0]["geometry"]["coordinates"]]
        self.assertTrue(all(abs(x - (-7.0)) < 0.5 for x in xs), f"Expected x≈-7, got {xs}")
        self.assertLess(prot[0]["geometry"]["coordinates"][-1][1], prot[0]["geometry"]["coordinates"][0][1])

        # One-way 13th St car roadway stays a SINGLE northbound sharrow at x ≈ 0
        sh_13 = [f for f in z15_feats if f["properties"].get("label_name") == "13th St" and f["properties"].get("onroad_subtype") == "sharrow"]
        self.assertEqual(len(sh_13), 1)
        self.assertTrue(sh_13[0]["properties"].get("is_oneway"))

        # Two-way 15th St splits into TWO opposing z15 sharrow lanes (one NB east of 60, one SB west of 60)!
        sh_15 = [f for f in z15_feats if f["properties"].get("label_name") == "15th St" and f["properties"].get("onroad_subtype") == "sharrow"]
        self.assertEqual(len(sh_15), 2)
        dirs_15 = sorted(1 if f["geometry"]["coordinates"][-1][1] > f["geometry"]["coordinates"][0][1] else -1 for f in sh_15)
        self.assertEqual(dirs_15, [-1, 1])
        self.assertGreaterEqual(pstats.get("sharrow_lane_features", 0), 2)

    def test_width_m_resolution_precedence_osm_parsing_and_clamping(self):
        from tile_pipeline.common import parse_osm_width_m, resolve_bike_route_width_m

        self.assertAlmostEqual(parse_osm_width_m("3.2 m"), 3.2, places=3)
        self.assertAlmostEqual(parse_osm_width_m("10 ft"), 3.048, places=3)
        self.assertAlmostEqual(parse_osm_width_m("8'"), 2.4384, places=3)
        self.assertIsNone(parse_osm_width_m("wide"))
        self.assertIsNone(parse_osm_width_m(-2))

        # Precedence: explicit width_m > width_ft > OSM width > MUTCD/NACTO default, with clamping
        self.assertEqual(resolve_bike_route_width_m({"route_category": "lanes"}), 1.55)
        self.assertEqual(resolve_bike_route_width_m({"route_category": "protected"}), 1.85)
        self.assertEqual(resolve_bike_route_width_m({"route_category": "paths", "path_subtype": "paved"}), 2.2)
        self.assertEqual(resolve_bike_route_width_m({"route_category": "paths", "path_subtype": "sidepath"}), 0.85)
        self.assertEqual(
            resolve_bike_route_width_m({"route_category": "paths", "path_subtype": "sidepath", "featured_route": "broomfield_trail"}),
            2.2,
        )
        self.assertEqual(resolve_bike_route_width_m({"route_category": "paths", "path_subtype": "soft"}), 1.0)
        self.assertEqual(resolve_bike_route_width_m({"route_category": "paths", "width_ft": 8.0}), 2.44)
        self.assertEqual(resolve_bike_route_width_m({"route_category": "lanes", "width_m": 2.1, "width_ft": 5.0}), 2.1)
        # Anomalous 40 ft width tagged on a bike lane must clamp cleanly to 2.6 m max
        self.assertEqual(resolve_bike_route_width_m({"route_category": "lanes", "width_ft": 40.0}), 2.6)

        # OSM cycleway:width and off-street path width propagate into conflated width_m
        osm = _make_osm(
            {1: (0, 0), 2: (100, 0), 3: (0, 40), 4: (100, 40)},
            [
                (10, [1, 2], {"highway": "secondary", "cycleway": "lane", "cycleway:width": "1.9 m"}),
                (11, [3, 4], {"highway": "cycleway", "width": "12 ft"}),
            ],
        )
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature([(0, 0), (100, 0)], route_category="lanes", facility_type="On-Street Bike Lane"),
                _make_feature([(0, 40), (100, 40)], route_category="paths", path_subtype="paved", facility_type="Multi-Use Path"),
            ],
        }
        out, _ = osm_conflation.run(fc, {"osm_data": osm})
        by_cat = {f["properties"]["route_category"]: f["properties"] for f in out["features"]}
        self.assertAlmostEqual(by_cat["lanes"]["width_m"], 1.9, places=2)
        self.assertAlmostEqual(by_cat["paths"]["width_m"], 3.66, places=2)

    def test_complex_intersection_option_a_rules(self):
        """Surveyed Boulder GIS side override, interior pocket offset, cycleway dogleg trim, and aerial throat clipping."""
        from tile_pipeline.pavement import prepare_curb_snapped_bike_features

        # 1. Mistagged OSM northbound way (cycleway:right=lane, cycleway:left=shared_lane, turn:lanes:backward=through|right)
        #    while surveyed Boulder GIS bike lane sits on the LEFT (x = -1.5 m) -> flips to lane_side=left + interior_lane_offset_m
        #    AND emits companion northbound sharrow on the RIGHT.
        # 2. Separate contraflow cycleway with a 6m 45-deg routing-connector dogleg into the car road node at (0, 0) -> dogleg trimmed!
        osm = _make_osm(
            {
                1: (0, 0),
                2: (0, 40),
                3: (0, -60),
                4: (-5, -5),
                5: (-5, -60),
                6: (-40, 0),
                7: (40, 0),
            },
            [
                (
                    10,
                    [1, 2],
                    {
                        "highway": "tertiary",
                        "name": "13th Street",
                        "lanes": "3",
                        "lanes:forward": "1",
                        "lanes:backward": "2",
                        "turn:lanes:backward": "through|right",
                        "cycleway:right": "lane",
                        "cycleway:left": "shared_lane",
                    },
                ),
                (11, [3, 1], {"highway": "residential", "oneway": "yes", "cycleway": "shared_lane"}),
                (12, [1, 4, 5], {"highway": "cycleway", "oneway": "yes"}),
                (13, [7, 1, 6], {"highway": "tertiary", "oneway": "yes", "cycleway": "shared_lane"}),
            ],
        )
        f_lane = _make_feature([(-1.5, 40), (-1.5, 2)], route_category="lanes", facility_type="On-Street Bike Lane", label_name="13th St")
        f_lane["properties"]["source_region"] = "boulder"
        f_contra = _make_feature([(-5.0, -5.0), (-5.0, -60.0)], route_category="protected", facility_type="Contra Flow Bike Lane", label_name="13th St")
        f_contra["properties"]["source_region"] = "boulder"
        f_spruce = _make_feature([(40, 0), (-40, 0)], route_category="designated", facility_type="Designated Bike Route", label_name="Spruce St")
        f_spruce["properties"]["source_region"] = "boulder"

        out, stats = osm_conflation.run(
            {"type": "FeatureCollection", "features": [f_lane, f_contra, f_spruce]},
            {"osm_data": osm},
        )
        self.assertGreaterEqual(stats.get("separate_cycleway_doglegs_trimmed", 0), 1)
        lanes = [f for f in out["features"] if f["properties"].get("route_category") == "lanes"]
        self.assertEqual(len(lanes), 1)
        self.assertEqual(lanes[0]["properties"].get("lane_side"), "left")
        self.assertAlmostEqual(lanes[0]["properties"].get("interior_lane_offset_m"), 2.0)

        prot = [f for f in out["features"] if f["properties"].get("route_category") == "protected"]
        self.assertEqual(len(prot), 1)
        # First vertex (0, 0) routing hook must be trimmed, leaving x ≈ -5 m straight line
        prot_xs = [(pt[0] - LON0) * M_PER_DEG_LON for pt in prot[0]["geometry"]["coordinates"]]
        self.assertTrue(all(abs(x - (-5.0)) < 0.5 for x in prot_xs), f"Dogleg not trimmed: {prot_xs}")

        # 3. Aerial intersection throat clips z15+ sharrows & bike lanes cleanly outside crosswalk hull
        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        aerial_markings = [
            {
                "type": "Feature",
                "properties": {"mark_kind": "crosswalk", "intersection_id": "test_13_spruce", "aerial_source": "boulder_2024_3in"},
                "geometry": {"type": "LineString", "coordinates": [_ll(-8, 8), _ll(8, 8)]},
            },
            {
                "type": "Feature",
                "properties": {"mark_kind": "crosswalk", "intersection_id": "test_13_spruce", "aerial_source": "boulder_2024_3in"},
                "geometry": {"type": "LineString", "coordinates": [_ll(-8, -8), _ll(8, -8)]},
            },
            {
                "type": "Feature",
                "properties": {"mark_kind": "bike_crosswalk", "intersection_id": "test_13_spruce", "aerial_source": "boulder_2024_3in"},
                "geometry": {"type": "LineString", "coordinates": [_ll(-3, 6), _ll(-3, -6)]},
            },
        ]
        snapped, pstats = prepare_curb_snapped_bike_features(out["features"], [], marking_features=aerial_markings)
        self.assertEqual(pstats.get("aerial_throats_indexed"), 1)
        self.assertGreaterEqual(pstats.get("aerial_throat_sharrow_clips", 0), 1)
        # No z15+ Spruce St sharrow vertex should lie inside (-6..6, -6..6) throat interior
        z15_spruce = [
            f for f in snapped
            if f["properties"].get("label_name") == "Spruce St"
            and (f.get("tippecanoe") or {}).get("minzoom", 12) >= 15
        ]
        self.assertEqual(len(z15_spruce), 2)
        for seg in z15_spruce:
            for pt in seg["geometry"]["coordinates"]:
                xm = (pt[0] - LON0) * M_PER_DEG_LON
                self.assertGreaterEqual(abs(xm), 8.5)

    def test_sharrow_polygons_honor_markings_taper_scurve_and_turn_arrow_pruning(self):
        """Sharrow polygons honor center_yellow/lane_dash, funnel into bike lanes, S-curve crossrides, and prune overlapping car arrows."""
        from tile_pipeline.pavement import (
            align_aerial_bike_crosswalks,
            prepare_curb_snapped_bike_features,
            prune_turn_arrows_on_bike_lanes,
        )

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        # 1. Two-way sharrow north of y=30m meeting a 1.55m bike lane south of y=30m,
        #    with center_yellow shifted west at x=-1.4m (off-center OSM road)
        pave_poly = {
            "type": "Feature",
            "properties": {"pave_kind": "corridor"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[_ll(-9, -10), _ll(7, -10), _ll(7, 80), _ll(-9, 80), _ll(-9, -10)]],
            },
        }
        markings = [
            {
                "type": "Feature",
                "properties": {"mark_kind": "center_yellow"},
                "geometry": {"type": "LineString", "coordinates": [_ll(-1.4, 80), _ll(-1.4, 10)]},
            },
            {
                "type": "Feature",
                "properties": {"mark_kind": "crosswalk", "intersection_id": "test_scurve", "aerial_source": "boulder_2024_3in", "width_m": 3.0},
                "geometry": {"type": "LineString", "coordinates": [_ll(-8, 8), _ll(8, 8)]},
            },
            {
                "type": "Feature",
                "properties": {"mark_kind": "crosswalk", "intersection_id": "test_scurve", "aerial_source": "boulder_2024_3in", "width_m": 3.0},
                "geometry": {"type": "LineString", "coordinates": [_ll(-8, -8), _ll(8, -8)]},
            },
            {
                "type": "Feature",
                "properties": {"mark_kind": "bike_crosswalk", "intersection_id": "test_scurve", "aerial_source": "boulder_2024_3in", "width_m": 1.6},
                "geometry": {"type": "LineString", "coordinates": [_ll(-3.0, 6.0), _ll(-5.5, -6.0)]},
            },
            {
                "type": "Feature",
                "properties": {"mark_kind": "turn_arrow", "arrow_icon": "turn_through"},
                "geometry": {"type": "Point", "coordinates": _ll(-2.2, 18)},
            },
            {
                "type": "Feature",
                "properties": {"mark_kind": "turn_arrow", "arrow_icon": "turn_right"},
                "geometry": {"type": "Point", "coordinates": _ll(-6.0, 18)},
            },
        ]
        bike_feats = [
            {
                "type": "Feature",
                "properties": {
                    "route_category": "designated",
                    "onroad_subtype": "sharrow",
                    "lane_side": "left",
                    "bike_tier": 4,
                    "is_oneway": False,
                },
                "geometry": {"type": "LineString", "coordinates": [_ll(0, 30), _ll(0, 75)]},
                "tippecanoe": {"minzoom": 12},
            },
            {
                "type": "Feature",
                "properties": {
                    "route_category": "lanes",
                    "onroad_subtype": "lane",
                    "lane_side": "left",
                    "interior_lane_offset_m": 2.2,
                    "width_m": 1.55,
                    "bike_tier": 2,
                    "is_oneway": False,
                },
                "geometry": {"type": "LineString", "coordinates": [_ll(0, 10), _ll(0, 30)]},
                "tippecanoe": {"minzoom": 10},
            },
            {
                "type": "Feature",
                "properties": {
                    "route_category": "protected",
                    "onroad_subtype": "protected",
                    "separate_cycleway": True,
                    "width_m": 1.85,
                    "bike_tier": 2,
                    "is_oneway": True,
                },
                "geometry": {"type": "LineString", "coordinates": [_ll(-5.5, -10.5), _ll(-5.5, -40)]},
                "tippecanoe": {"minzoom": 10},
            },
        ]

        out_feats, pstats = prepare_curb_snapped_bike_features(bike_feats, [pave_poly], marking_features=markings)
        self.assertGreaterEqual(pstats.get("sharrow_polygon_features", 0), 1)
        self.assertGreaterEqual(pstats.get("sharrow_lane_tapers", 0), 1)
        sh_polys = [f for f in out_feats if f["geometry"]["type"] == "Polygon" and f["properties"].get("sharrow_polygon")]
        self.assertEqual(len(sh_polys), 1)
        # Sharrow polygon must stay strictly west of center_yellow (x=-1.4m) in the mid-block section (y >= 40m)
        mid_xs = [
            (pt[0] - LON0) * M_PER_DEG_LON
            for pt in sh_polys[0]["geometry"]["coordinates"][0]
            if (pt[1] - LAT0) * M_PER_DEG_LAT >= 40.0
        ]
        self.assertTrue(mid_xs and max(mid_xs) <= -1.45, f"Sharrow crossed center_yellow at x=-1.4: {mid_xs}")

        # 2. Hermite S-curve upgrade on offset parallel bike_crosswalk (leaving clear of crosswalks at y=±8)
        aligned = align_aerial_bike_crosswalks(markings, out_feats)
        self.assertEqual(aligned, 1)
        bc = next(m for m in markings if m["properties"]["mark_kind"] == "bike_crosswalk")
        bc_coords = bc["geometry"]["coordinates"]
        self.assertGreater(len(bc_coords), 2, "Offset parallel bike_crosswalk should upgrade to multi-point S-curve")
        bc_ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in bc_coords]
        self.assertLessEqual(max(bc_ys), 6.25, f"S-curve bled into north crosswalk: {bc_ys}")
        self.assertGreaterEqual(min(bc_ys), -6.25, f"S-curve bled into south crosswalk: {bc_ys}")

        # 3. Car turn_through arrow sitting directly on the z15+ bike lane is pruned; turn_right in car lane survives
        pruned = prune_turn_arrows_on_bike_lanes(markings, out_feats)
        self.assertEqual(pruned, 1)
        remaining_arrows = [m["properties"]["arrow_icon"] for m in markings if m["properties"]["mark_kind"] == "turn_arrow"]
        self.assertEqual(remaining_arrows, ["turn_right"])

    def test_single_lane_slip_connector_sharrow_curbward_taper_and_featured_soft_width(self):
        """1-lane right-turn slip keeps curb snap, shared_lane connectors promote to sharrows, and curb-ward 7m tapers connect."""
        from tile_pipeline.common import resolve_bike_route_width_m
        from tile_pipeline.pavement import prepare_curb_snapped_bike_features

        # 1. Featured soft-surface regional trail gets realistic 2.6m width; regular soft trail stays 1.0m
        self.assertAlmostEqual(
            resolve_bike_route_width_m({"route_category": "paths", "path_subtype": "soft", "featured_route": "boulder_creek"}),
            2.60,
            places=2,
        )
        self.assertAlmostEqual(
            resolve_bike_route_width_m({"route_category": "paths", "path_subtype": "soft", "featured_route": ""}),
            1.00,
            places=2,
        )

        # 2. Single-lane oneway right-turn slip (way 100: lane, way 101: shared_lane) must NOT set
        #    interior_lane_offset_m, and City Connector on way 101 must promote to a z15+ sharrow.
        osm = _make_osm(
            {
                1: (60, 0),
                2: (25, 0),
                3: (0, 0),
                4: (60, -25),
                5: (0, -25),
            },
            [
                (
                    100,
                    [1, 2],
                    {
                        "highway": "tertiary",
                        "name": "University Avenue",
                        "oneway": "yes",
                        "lanes": "1",
                        "turn:lanes": "right",
                        "cycleway:right": "lane",
                    },
                ),
                (
                    101,
                    [2, 3],
                    {
                        "highway": "tertiary",
                        "name": "University Avenue",
                        "oneway": "yes",
                        "lanes": "1",
                        "turn:lanes": "right",
                        "cycleway": "shared_lane",
                    },
                ),
                (
                    102,
                    [4, 5],
                    {
                        "highway": "residential",
                        "name": "Plain St",
                    },
                ),
            ],
        )
        f_lane = _make_feature([(60, 0.5), (25, 0.5)], route_category="lanes", facility_type="On-Street Bike Lane", label_name="University Ave")
        f_lane["properties"]["source_region"] = "boulder"
        f_conn_sh = _make_feature([(25, 0.0), (0, 0.0)], route_category="connectors", facility_type="Connector", path_subtype="connector", label_name="")
        f_conn_sh["properties"]["name"] = "University Ave"
        f_conn_sh["properties"]["source_region"] = "boulder"
        f_conn_plain = _make_feature([(60, -25.0), (0, -25.0)], route_category="connectors", facility_type="Connector", path_subtype="connector", label_name="")
        f_conn_plain["properties"]["source_region"] = "boulder"

        out, stats = osm_conflation.run(
            {"type": "FeatureCollection", "features": [f_lane, f_conn_sh, f_conn_plain]},
            {"osm_data": osm},
        )
        self.assertEqual(stats.get("connectors_promoted_to_sharrow"), 1)
        lanes = [f for f in out["features"] if f["properties"].get("route_category") == "lanes"]
        sharrows = [f for f in out["features"] if f["properties"].get("onroad_subtype") == "sharrow"]
        connectors = [f for f in out["features"] if f["properties"].get("route_category") == "connectors"]
        self.assertEqual(len(lanes), 1)
        self.assertIsNone(lanes[0]["properties"].get("interior_lane_offset_m"))
        self.assertEqual(len(sharrows), 1)
        self.assertIs(sharrows[0]["properties"].get("has_parking_right"), False)
        self.assertEqual(len(connectors), 1)

        # 3. Curb-ward (right-hand) 6.5m sharrow->lane taper fires cleanly, while a leftward 6.5m
        #    cross-median step is rejected.
        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        # Eastbound road along y=0: center_yellow at y=0, south curb at y=-9.5m (wide parking bay)
        pave_poly = {
            "type": "Feature",
            "properties": {"pave_kind": "corridor"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[_ll(-5, -9.5), _ll(85, -9.5), _ll(85, 6.0), _ll(-5, 6.0), _ll(-5, -9.5)]],
            },
        }
        markings = [
            {
                "type": "Feature",
                "properties": {"mark_kind": "center_yellow"},
                "geometry": {"type": "LineString", "coordinates": [_ll(0, 0), _ll(80, 0)]},
            }
        ]
        # Eastbound sharrow [0..40] (offset ~1.75m south of centerline -> y=-1.75) ->
        # Eastbound curb-snapped bike lane [40..80] (offset ~8.65m south -> y=-8.65; rightward gap ~6.9m)
        eb_sharrow = {
            "type": "Feature",
            "properties": {
                "route_category": "designated",
                "onroad_subtype": "sharrow",
                "lane_side": "right",
                "bike_tier": 3,
                "is_oneway": False,
            },
            "geometry": {"type": "LineString", "coordinates": [_ll(0, 0), _ll(40, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        eb_lane = {
            "type": "Feature",
            "properties": {
                "route_category": "lanes",
                "onroad_subtype": "lane",
                "lane_side": "right",
                "bike_tier": 3,
                "is_oneway": False,
                "width_m": 1.55,
            },
            "geometry": {"type": "LineString", "coordinates": [_ll(40, 0), _ll(80, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        # Opposite test: sharrow at y=-1.75 with a lane 6.9m to its LEFT (y=+5.15) must NOT taper across centerline
        opp_pave = {
            "type": "Feature",
            "properties": {"pave_kind": "corridor"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[_ll(-5, -9.5), _ll(85, -9.5), _ll(85, 6.0), _ll(-5, 6.0), _ll(-5, -9.5)]],
            },
        }
        out_ok, pstats_ok = prepare_curb_snapped_bike_features([eb_sharrow, eb_lane], [pave_poly], marking_features=markings)
        self.assertEqual(pstats_ok.get("sharrow_lane_tapers"), 1)
        sh_line = next(f for f in out_ok if f["geometry"]["type"] == "LineString" and f["properties"].get("sharrow_lane"))
        ln_line = next(f for f in out_ok if f["geometry"]["type"] == "LineString" and f["properties"].get("curb_snapped"))
        self.assertEqual(sh_line["geometry"]["coordinates"][-1], ln_line["geometry"]["coordinates"][0])

        # Leftward opposing lane (lane_side="left" reversed? No: oneway eastbound with bike lane on LEFT curb at y=+5.15)
        eb_left_lane = {
            "type": "Feature",
            "properties": {
                "route_category": "lanes",
                "onroad_subtype": "lane",
                "lane_side": "left",
                "bike_tier": 3,
                "is_oneway": True,
                "width_m": 1.55,
            },
            "geometry": {"type": "LineString", "coordinates": [_ll(40, 0), _ll(80, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        _out_no, pstats_no = prepare_curb_snapped_bike_features([eb_sharrow, eb_left_lane], [opp_pave], marking_features=markings)
        self.assertEqual(pstats_no.get("sharrow_lane_tapers"), 0)

    def test_city_connector_clips_county_lane_and_county_trails_clip_bikelinks(self):
        """Lower-priority county lanes are clipped by city on-street connectors; priority-18 trails clip priority-22."""
        import app as backend_app

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        conn_grid = backend_app._BikeRouteSpatialGrid()
        conn_grid.add_line([_ll(0, 0), _ll(40, 0)])

        candidates = [
            {
                "eff_priority": 25,
                "category": "lanes",
                "facility_type": "On-Street Bike Lane",
                "path_subtype": "",
                "name": "Boulder On-Street Bike Lane",
                "label_name": "University Ave",
                "featured_route": "",
                "featured_tier": "",
                "featured_color": "",
                "width_ft": 0.0,
                "source_region": "boulder_county",
                "line": [_ll(0, 0.5), _ll(100, 0.5)],
            },
            {
                "eff_priority": 18,
                "category": "paths",
                "facility_type": "Soft Surface Trail",
                "path_subtype": "soft",
                "name": "Boulder Canyon",
                "label_name": "Boulder Canyon",
                "featured_route": "",
                "featured_tier": "",
                "featured_color": "",
                "width_ft": 0.0,
                "source_region": "boulder_county",
                "line": [_ll(0, 50), _ll(100, 50)],
            },
            {
                "eff_priority": 22,
                "category": "paths",
                "facility_type": "Soft Surface Trail",
                "path_subtype": "soft",
                "name": "Boulder County Soft Surface Trail",
                "label_name": "",
                "featured_route": "",
                "featured_tier": "",
                "featured_color": "",
                "width_ft": 0.0,
                "source_region": "boulder_county",
                "line": [_ll(0, 53), _ll(100, 53)],
            },
        ]
        deduped = backend_app._deduplicate_bike_route_candidates(
            candidates,
            backend_app._BikeRouteSpatialGrid(),
            city_onstreet_connector_grid=conn_grid,
        )
        lanes = [d for d in deduped if d["category"] == "lanes"]
        paths = [d for d in deduped if d["category"] == "paths"]
        self.assertEqual(len(lanes), 1)
        # County lane must be clipped off the [0..40m] city connector approach
        lane_min_x = min((pt[0] - LON0) * M_PER_DEG_LON for pt in lanes[0]["line"])
        self.assertGreaterEqual(lane_min_x, 38.0, f"County lane leaked over city connector: min_x={lane_min_x}")
        # Only the priority-18 POS_Trails line should survive (priority-22 BikeLinksWeb clipped)
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0]["eff_priority"], 18)

    def test_lane_to_protected_smooth_weld_connects_blue_and_purple(self):
        """Curb-snapped blue `lane` and purple `protected` sharing a centerline node connect seamlessly."""
        from tile_pipeline.pavement import prepare_curb_snapped_bike_features

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        # Narrow carriageway south (curb at x=+4.5) transitioning to wider road north (curb at x=+8.2)
        pave = [
            {
                "type": "Feature",
                "properties": {"pave_kind": "corridor"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[
                        _ll(-4.5, -10), _ll(4.5, -10), _ll(4.5, 40),
                        _ll(8.2, 40), _ll(8.2, 95), _ll(-8.2, 95),
                        _ll(-8.2, 40), _ll(-4.5, 40), _ll(-4.5, -10),
                    ]],
                },
            }
        ]
        nb_lane = {
            "type": "Feature",
            "properties": {
                "route_category": "lanes",
                "onroad_subtype": "lane",
                "lane_side": "right",
                "bike_tier": 3,
                "is_oneway": True,
                "width_m": 1.55,
            },
            "geometry": {"type": "LineString", "coordinates": [_ll(0, 0), _ll(0, 40)]},
            "tippecanoe": {"minzoom": 15},
        }
        nb_protected = {
            "type": "Feature",
            "properties": {
                "route_category": "protected",
                "onroad_subtype": "protected",
                "lane_side": "right",
                "bike_tier": 2,
                "is_oneway": False,
                "width_m": 1.85,
            },
            "geometry": {"type": "LineString", "coordinates": [_ll(0, 40), _ll(0, 85)]},
            "tippecanoe": {"minzoom": 15},
        }

        out, stats = prepare_curb_snapped_bike_features([nb_lane, nb_protected], pave)
        self.assertGreaterEqual(stats["curb_endpoints_welded"], 1)
        snapped_lane = next(f for f in out if f["properties"].get("onroad_subtype") == "lane" and f["properties"].get("curb_snapped"))
        snapped_prot = next(f for f in out if f["properties"].get("onroad_subtype") == "protected" and f["properties"].get("curb_snapped"))
        # Exact shared endpoint with smooth S-curve transition (no gap)
        self.assertEqual(snapped_lane["geometry"]["coordinates"][-1], snapped_prot["geometry"]["coordinates"][0])
        self.assertGreater(len(snapped_lane["geometry"]["coordinates"]), 4)
        self.assertGreater(len(snapped_prot["geometry"]["coordinates"]), 4)

    def test_lane_tapers_into_bike_merge_zone_and_crosswalk_aligns(self):
        """Approaching blue lane stops at and S-curves into aerial bike_merge_zone instead of overlapping it."""
        from tile_pipeline.pavement import align_aerial_bike_crosswalks, prepare_curb_snapped_bike_features

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        # Wide south leg (y=-60..0) meeting narrow north sharrow leg (y=0..60) at aerial intersection y=0
        pave = [
            {
                "type": "Feature",
                "properties": {"pave_kind": "corridor"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[
                        _ll(-7.0, -65), _ll(7.0, -65), _ll(7.0, -10),
                        _ll(18.0, -10), _ll(18.0, 10), _ll(4.5, 10),
                        _ll(4.5, 65), _ll(-4.5, 65), _ll(-4.5, 10),
                        _ll(-18.0, 10), _ll(-18.0, -10), _ll(-7.0, -10), _ll(-7.0, -65),
                    ]],
                },
            }
        ]
        # Aerial crosswalks + bike_crosswalk + bike_merge_zone on south approach (y=-28..-13, x=4.5)
        markings = [
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "i1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(-7, -9), _ll(7, -9)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "i1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(-5, 9), _ll(5, 9)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "i1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(-9, -7), _ll(-9, 7)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "i1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(9, -7), _ll(9, 7)]}},
            {"type": "Feature", "properties": {"mark_kind": "bike_crosswalk", "aerial_source": "test", "intersection_id": "i1", "width_m": 1.6}, "geometry": {"type": "LineString", "coordinates": [_ll(4.5, -7.2), _ll(2.1, 7.2)]}},
            {"type": "Feature", "properties": {"mark_kind": "bike_merge_zone", "aerial_source": "test", "intersection_id": "i1", "width_m": 1.6}, "geometry": {"type": "LineString", "coordinates": [_ll(4.5, -13.0), _ll(4.5, -28.0)]}},
        ]
        nb_lane = {
            "type": "Feature",
            "properties": {"route_category": "lanes", "onroad_subtype": "lane", "lane_side": "right", "bike_tier": 3, "is_oneway": False, "width_m": 1.55},
            "geometry": {"type": "LineString", "coordinates": [_ll(0, -60), _ll(0, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        nb_sharrow = {
            "type": "Feature",
            "properties": {"route_category": "designated", "onroad_subtype": "sharrow", "lane_side": "right", "bike_tier": 4, "is_oneway": False},
            "geometry": {"type": "LineString", "coordinates": [_ll(0, 0), _ll(0, 60)]},
            "tippecanoe": {"minzoom": 15},
        }

        out, stats = prepare_curb_snapped_bike_features([nb_lane, nb_sharrow], pave, marking_features=markings)
        self.assertEqual(stats["bike_merge_zone_tapers"], 1)
        snapped_lanes = [f for f in out if f["properties"].get("curb_snapped")]
        self.assertEqual(len(snapped_lanes), 1)
        lane_coords = snapped_lanes[0]["geometry"]["coordinates"]
        # Blue lane ends flush at the upstream entry of the green bike_merge_zone (x=4.5, y=-28.0), never overlapping y=-28..-13
        end_x = (lane_coords[-1][0] - LON0) * M_PER_DEG_LON
        end_y = (lane_coords[-1][1] - LAT0) * M_PER_DEG_LAT
        self.assertAlmostEqual(end_x, 4.5, delta=0.25)
        self.assertAlmostEqual(end_y, -28.0, delta=0.25)

        # Align green bike_crosswalk: matches bike_merge_zone exit (south) AND sharrow (north) -> S-curve!
        aligned = align_aerial_bike_crosswalks(markings, out)
        self.assertEqual(aligned, 1)
        bcw = next(m for m in markings if m["properties"]["mark_kind"] == "bike_crosswalk")
        self.assertGreater(len(bcw["geometry"]["coordinates"]), 2, "Expected smooth S-curve bike_crosswalk")

    def test_terminating_lane_and_unconflated_stub_clipped_at_crosswalk_throat(self):
        """Terminating bike lanes & unconflated stubs stop cleanly behind crosswalks; through-lanes stay continuous."""
        from tile_pipeline.pavement import prepare_curb_snapped_bike_features

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        # Intersection at (0,0) with 4 crosswalks and NO bike_crosswalk
        markings_plain = [
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "p1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(-6, -8), _ll(6, -8)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "p1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(-6, 8), _ll(6, 8)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "p1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(-8, -6), _ll(-8, 6)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "p1", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(8, -6), _ll(8, 6)]}},
        ]
        # East-leg lane terminating at (0,0) where west leg is a sharrow; plus a N-S through-lane
        east_term_lane = {
            "type": "Feature",
            "properties": {"route_category": "lanes", "onroad_subtype": "lane", "lane_side": "right", "bike_tier": 3, "is_oneway": False, "road_class": "minor"},
            "geometry": {"type": "LineString", "coordinates": [_ll(0, 0), _ll(50, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        west_sharrow = {
            "type": "Feature",
            "properties": {"route_category": "designated", "onroad_subtype": "sharrow", "lane_side": "right", "bike_tier": 4, "is_oneway": False},
            "geometry": {"type": "LineString", "coordinates": [_ll(-50, 0), _ll(0, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        ns_through_lane = {
            "type": "Feature",
            "properties": {"route_category": "lanes", "onroad_subtype": "lane", "lane_side": "right", "bike_tier": 3, "is_oneway": False, "road_class": "minor"},
            "geometry": {"type": "LineString", "coordinates": [_ll(0, -50), _ll(0, 50)]},
            "tippecanoe": {"minzoom": 15},
        }
        out, stats = prepare_curb_snapped_bike_features(
            [east_term_lane, west_sharrow, ns_through_lane], [], marking_features=markings_plain
        )
        # Sharrow must NOT taper inside the throat (no bent ear before crosswalk clip)
        self.assertEqual(stats["sharrow_lane_tapers"], 0)
        snapped = [f for f in out if f["properties"].get("curb_snapped")]
        # East terminating lane was clipped outside x=+8 crosswalk (starts >= +9.5 m)
        ew_lanes = [f for f in snapped if abs(f["geometry"]["coordinates"][-1][0] - f["geometry"]["coordinates"][0][0]) > 0.0002]
        self.assertEqual(len(ew_lanes), 1)
        ew_min_x = min((pt[0] - LON0) * M_PER_DEG_LON for pt in ew_lanes[0]["geometry"]["coordinates"])
        self.assertGreaterEqual(ew_min_x, 9.0, f"Terminating bike lane poked into intersection: min_x={ew_min_x}")
        # N-S through-lane is ALSO clipped cleanly outside the 4-crosswalk throat (2 pieces: y <= -9 m and y >= +9 m)
        ns_lanes = [f for f in snapped if abs(f["geometry"]["coordinates"][-1][1] - f["geometry"]["coordinates"][0][1]) > 0.0002]
        self.assertEqual(len(ns_lanes), 2)
        ns_ys = sorted(
            (min((pt[1] - LAT0) * M_PER_DEG_LAT for pt in f["geometry"]["coordinates"]),
             max((pt[1] - LAT0) * M_PER_DEG_LAT for pt in f["geometry"]["coordinates"]))
            for f in ns_lanes
        )
        self.assertLessEqual(ns_ys[0][1], -9.0, f"South NS leg poked into throat: {ns_ys}")
        self.assertGreaterEqual(ns_ys[1][0], 9.0, f"North NS leg poked into throat: {ns_ys}")

        # Clustered non-aerial OSM crosswalks (>=2 angled legs >=8m with >=1 leg >=12m) also clip lanes cleanly,
        # while parallel midblock crosswalks do NOT form a false throat.
        osm_4way = [
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "width_m": 2.5}, "geometry": {"type": "LineString", "coordinates": [_ll(-7, -10), _ll(7, -10)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "width_m": 2.5}, "geometry": {"type": "LineString", "coordinates": [_ll(-7, 10), _ll(7, 10)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "width_m": 2.5}, "geometry": {"type": "LineString", "coordinates": [_ll(-10, -7), _ll(-10, 7)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "width_m": 2.5}, "geometry": {"type": "LineString", "coordinates": [_ll(10, -7), _ll(10, 7)]}},
        ]
        out_osm, _ = prepare_curb_snapped_bike_features([ns_through_lane], [], marking_features=osm_4way)
        osm_snapped = [f for f in out_osm if f["properties"].get("curb_snapped")]
        self.assertEqual(len(osm_snapped), 2, "OSM 4-way major crosswalk throat must clip continuous through-lane")

        osm_parallel = [
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "width_m": 2.5}, "geometry": {"type": "LineString", "coordinates": [_ll(-7, -4), _ll(7, -4)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "width_m": 2.5}, "geometry": {"type": "LineString", "coordinates": [_ll(-7, 4), _ll(7, 4)]}},
        ]
        out_par, _ = prepare_curb_snapped_bike_features([ns_through_lane], [], marking_features=osm_parallel)
        par_snapped = [f for f in out_par if f["properties"].get("curb_snapped")]
        self.assertEqual(len(par_snapped), 1, "Parallel midblock crosswalks must NOT create a false intersection throat")

        # L-shaped 2-crosswalk T-intersection (North + West crosswalks, like W 136th Ave & Aspen St)
        # must complete its 4th (SE) corner so the far-side eastbound lane is clipped across the full box.
        l_markings = [
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "t_l", "width_m": 2.5}, "geometry": {"type": "LineString", "coordinates": [_ll(-6, 8), _ll(8, 8)]}},
            {"type": "Feature", "properties": {"mark_kind": "crosswalk", "aerial_source": "test", "intersection_id": "t_l", "width_m": 3.0}, "geometry": {"type": "LineString", "coordinates": [_ll(-10, 5), _ll(-10, -7)]}},
        ]
        eb_south_lane = {
            "type": "Feature",
            "properties": {"route_category": "lanes", "onroad_subtype": "lane", "lane_side": "right", "bike_tier": 3, "is_oneway": False, "road_class": "major"},
            "geometry": {"type": "LineString", "coordinates": [_ll(-50, 0), _ll(50, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        out_l, _ = prepare_curb_snapped_bike_features([eb_south_lane], [], marking_features=l_markings)
        l_snapped = [f for f in out_l if f["properties"].get("curb_snapped")]
        self.assertEqual(len(l_snapped), 2, "L-shaped T-intersection must clip far-side eastbound lane into 2 clean legs")
        l_xs = sorted(
            (min((pt[0] - LON0) * M_PER_DEG_LON for pt in f["geometry"]["coordinates"]),
             max((pt[0] - LON0) * M_PER_DEG_LON for pt in f["geometry"]["coordinates"]))
            for f in l_snapped
        )
        self.assertLessEqual(l_xs[0][1], -11.0, f"West EB leg poked into L-throat: {l_xs}")
        self.assertGreaterEqual(l_xs[1][0], 8.5, f"East EB leg started inside L-throat: {l_xs}")

        # Unconflated non-curb-snapped stub inside a bike-throat intersection must be removed completely
        markings_bike = markings_plain + [
            {"type": "Feature", "properties": {"mark_kind": "bike_crosswalk", "aerial_source": "test", "intersection_id": "p1", "width_m": 1.6}, "geometry": {"type": "LineString", "coordinates": [_ll(2, -7), _ll(2, 7)]}},
        ]
        floating_stub = {
            "type": "Feature",
            "properties": {"route_category": "lanes", "onroad_subtype": "lane", "lane_side": "center", "bike_tier": 3},
            "geometry": {"type": "LineString", "coordinates": [_ll(-3, 2), _ll(3, 2)]},
            "tippecanoe": {"minzoom": 15},
        }
        out_b, _ = prepare_curb_snapped_bike_features([floating_stub], [], marking_features=markings_bike)
        self.assertEqual(len(out_b), 0, "Unconflated bike-lane stub inside bike throat should be clipped away")

    def test_curb_snapped_lane_connects_to_collinear_separate_cycleway(self):
        """A curb-snapped bike lane smoothly S-curves into a collinear separate_cycleway endpoint."""
        from tile_pipeline.pavement import prepare_curb_snapped_bike_features

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        eb_lane = {
            "type": "Feature",
            "properties": {"route_category": "lanes", "onroad_subtype": "lane", "lane_side": "right", "bike_tier": 3, "is_oneway": True, "road_class": "minor"},
            "geometry": {"type": "LineString", "coordinates": [_ll(0, 0), _ll(40, 0)]},
            "tippecanoe": {"minzoom": 15},
        }
        sep_cycleway = {
            "type": "Feature",
            "properties": {"route_category": "protected", "onroad_subtype": "protected", "lane_side": "center", "separate_cycleway": True, "bike_tier": 2},
            "geometry": {"type": "LineString", "coordinates": [_ll(42, -5.0), _ll(90, -5.0)]},
            "tippecanoe": {"minzoom": 15},
        }
        out, stats = prepare_curb_snapped_bike_features([eb_lane, sep_cycleway], [])
        self.assertEqual(stats["separate_cycleway_connections"], 1)
        snapped = next(f for f in out if f["properties"].get("curb_snapped"))
        sep = next(f for f in out if f["properties"].get("separate_cycleway"))
        self.assertEqual(snapped["geometry"]["coordinates"][-1], sep["geometry"]["coordinates"][0])

    def test_parallel_separate_cycleway_suppresses_duplicate_trunk_lane(self):
        """Duplicate on-road `lanes` on an untagged trunk road is suppressed beside a matched separate_cycleway."""
        from tile_pipeline.osm_conflation import run as run_conflation

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        osm_payload = {
            "elements": [
                {"type": "node", "id": 1, "lon": _ll(0, 0)[0], "lat": _ll(0, 0)[1]},
                {"type": "node", "id": 2, "lon": _ll(100, 0)[0], "lat": _ll(100, 0)[1]},
                {"type": "node", "id": 3, "lon": _ll(0, -10)[0], "lat": _ll(0, -10)[1]},
                {"type": "node", "id": 4, "lon": _ll(100, -10)[0], "lat": _ll(100, -10)[1]},
                {
                    "type": "way",
                    "id": 100,
                    "nodes": [1, 2],
                    "tags": {"highway": "trunk", "name": "Diagonal Highway", "oneway": "yes", "lanes": "3"},
                },
                {
                    "type": "way",
                    "id": 200,
                    "nodes": [3, 4],
                    "tags": {"highway": "cycleway", "bicycle": "designated", "oneway": "yes"},
                },
            ]
        }
        gis_fc = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {
                        "route_category": "protected",
                        "FACILITYTYPE": "Protected Bike Lane",
                        "name": "Diagonal Hwy",
                        "source_region": "boulder",
                        "bike_tier": 2,
                    },
                    "geometry": {"type": "LineString", "coordinates": [_ll(0, -10), _ll(100, -10)]},
                },
                {
                    "type": "Feature",
                    "properties": {
                        "route_category": "lanes",
                        "FACILITYTYPE": "Bikeable Shoulder",
                        "name": "Diagonal Hwy",
                        "source_region": "boulder",
                        "bike_tier": 3,
                    },
                    "geometry": {"type": "LineString", "coordinates": [_ll(0, 0), _ll(100, 0)]},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            osm_path = os.path.join(tmpdir, "osm.json")
            with open(osm_path, "w", encoding="utf-8") as handle:
                json.dump(osm_payload, handle)
            out_fc, stats = run_conflation(gis_fc, {"osm_files": [osm_path]})
        self.assertGreaterEqual(stats.get("suppressed_parallel_cycleway_lanes", 0), 1)
        cats = [f["properties"].get("route_category") for f in out_fc["features"]]
        self.assertIn("protected", cats)
        self.assertNotIn("lanes", cats)

    def test_divided_interior_bridge_extends_partial_carriageway_spans(self):
        # Reproduces Via Appia Way near Larkspur Ct (Louisville):
        # Two opposing oneway=yes carriageways split by a short 40 m intersection edge pair,
        # where a single GIS median centerline drifts slightly closer to the WB carriageway at
        # x=0..65 m and again mid-block at x=280..310 m of a 250 m edge (x=140..390 m).
        # Bridging across the intersection must extend both partial spans so neither carriageway
        # develops a ~130 m mid-block gap.
        osm = _make_osm(
            {
                # WB carriageway (east -> west at y=+7 m)
                1: (390, 7),
                2: (140, 7),
                3: (100, 7),
                4: (0, 7),
                # EB carriageway (west -> east at y=-7 m)
                5: (0, -7),
                6: (100, -7),
                7: (140, -7),
                8: (390, -7),
                # Cross street at x=100 and x=140 to split edges cleanly
                9: (100, 30),
                10: (100, -30),
                11: (140, 30),
                12: (140, -30),
            },
            [
                (10, [1, 2], {"highway": "tertiary", "oneway": "yes", "cycleway:right": "lane", "name": "Via Appia Way"}),
                (11, [2, 3], {"highway": "tertiary", "oneway": "yes", "cycleway:right": "lane", "name": "Via Appia Way"}),
                (12, [3, 4], {"highway": "tertiary", "oneway": "yes", "cycleway:right": "lane", "name": "Via Appia Way"}),
                (13, [5, 6], {"highway": "tertiary", "oneway": "yes", "cycleway:right": "lane", "name": "Via Appia Way"}),
                (14, [6, 7], {"highway": "tertiary", "oneway": "yes", "cycleway:right": "lane", "name": "Via Appia Way"}),
                (15, [7, 8], {"highway": "tertiary", "oneway": "yes", "cycleway:right": "lane", "name": "Via Appia Way"}),
                (16, [9, 3, 6, 10], {"highway": "residential", "name": "Cross St A"}),
                (17, [11, 2, 7, 12], {"highway": "residential", "name": "Cross St B"}),
            ],
        )
        # GIS line drifts close to WB (y=+3) at x=0..65 and x=280..310, straddling the median (y=0) in between
        fc = {
            "type": "FeatureCollection",
            "features": [
                _make_feature(
                    [(0, 3), (65, 3), (75, 0), (270, 0), (280, 3), (310, 3), (320, 0), (390, 0)],
                    route_category="lanes",
                    facility_type="On-Street Bike Lane",
                    name="VIA APPIA WY",
                )
            ],
        }
        out, stats = osm_conflation.run(fc, {"osm_data": osm})
        self.assertGreaterEqual(stats.get("gis_interior_span_extended", 0), 1)
        wb_len = 0.0
        eb_len = 0.0
        for feat in out["features"]:
            props = feat["properties"]
            if props.get("route_category") != "lanes" or not props.get("is_oneway"):
                continue
            coords = feat["geometry"]["coordinates"]
            avg_y = sum((p[1] - LAT0) * M_PER_DEG_LAT for p in coords) / len(coords)
            if avg_y > 2.0:
                wb_len += polyline_length_m(coords)
            elif avg_y < -2.0:
                eb_len += polyline_length_m(coords)
        # Both WB and EB carriageways must have near-full 390 m coverage (no ~130 m gap!)
        self.assertGreater(wb_len, 370.0)
        self.assertGreater(eb_len, 370.0)

    def test_terminating_paths_trimmed_to_road_curb_cut_preserving_crossings(self):
        from tile_pipeline.pavement import prepare_curb_snapped_bike_features

        # Vertical N-S road pavement polygon spanning x in [-5, +5] m, y in [-50, +100] m
        pavement_features = [
            {
                "type": "Feature",
                "properties": {"pave_kind": "corridor"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[
                        _pt(-5, -50),
                        _pt(5, -50),
                        _pt(5, 100),
                        _pt(-5, 100),
                        _pt(-5, -50),
                    ]],
                },
            }
        ]
        # 1. Dead-end trail stub coming from west (x=-30) and terminating on road centerline (x=0) at y=20
        # 2. Road-crossing trail split into two segments meeting at road centerline (x=0) at y=60 (degree=2)
        bike_features = [
            _make_feature([(-30, 20), (0, 20)], route_category="paths", path_subtype="paved", name="Kaylix Stub"),
            _make_feature([(-30, 60), (0, 60)], route_category="paths", path_subtype="paved", name="Crossing West"),
            _make_feature([(0, 60), (30, 60)], route_category="paths", path_subtype="paved", name="Crossing East"),
        ]
        out_feats, stats = prepare_curb_snapped_bike_features(bike_features, pavement_features)
        self.assertEqual(stats.get("path_curb_cut_trims"), 1)

        by_name = {f["properties"]["name"]: f["geometry"]["coordinates"] for f in out_feats}
        # Dead-end stub must be trimmed back to the west curb at x=-5 m (not poking into x=0 m!)
        stub_end_x = (by_name["Kaylix Stub"][-1][0] - LON0) * M_PER_DEG_LON
        self.assertAlmostEqual(stub_end_x, -5.0, delta=0.3)
        # Split road-crossing trail must remain completely intact at x=0 m (no hole in the crossing!)
        cross_w_end_x = (by_name["Crossing West"][-1][0] - LON0) * M_PER_DEG_LON
        cross_e_start_x = (by_name["Crossing East"][0][0] - LON0) * M_PER_DEG_LON
        self.assertAlmostEqual(cross_w_end_x, 0.0, delta=0.2)
        self.assertAlmostEqual(cross_e_start_x, 0.0, delta=0.2)

    def test_protected_separate_cycleway_never_matches_pedestrian_sidewalk(self):
        """A Protected Bike Lane conflated onto a separate highway=cycleway must never stray onto
        pedestrian footway=sidewalk or footway=crossing edges on the opposite side of the road."""
        osm = _make_osm(
            {
                # Road centerline at y=0 (x=0..120)
                1: (0, 0),
                2: (120, 0),
                # True separate protected cycleway at y=+6 (x=0..100)
                3: (0, 6),
                4: (100, 6),
                # Pedestrian sidewalk at y=-5 (x=0..120) + crosswalk stub at x=120
                5: (0, -5),
                6: (100, -5),
                7: (120, -5),
                8: (120, 5),
            },
            [
                (10, [1, 2], {"highway": "secondary", "oneway": "yes", "name": "Blake Street"}),
                (11, [3, 4], {"highway": "cycleway", "oneway": "yes", "name": "Blake Street"}),
                (12, [5, 6, 7], {"highway": "footway", "footway": "sidewalk"}),
                (13, [7, 8], {"highway": "footway", "footway": "crossing", "crossing": "traffic_signals"}),
            ],
        )
        # Road-centerline GIS Protected Bike Lane shifted 1 m south of centerline (closer to south sidewalk!)
        gis_feat = _make_feature(
            [(0, -1), (118, -1)],
            route_category="protected",
            facility_type="Protected Bike Lane",
            name="Blake St",
            source_region="drcog",
        )
        out, stats = osm_conflation.run({"type": "FeatureCollection", "features": [gis_feat]}, {"osm_data": osm})
        self.assertEqual(stats.get("protected_matched_separate_cycleway"), 1)
        prot = [f for f in out["features"] if f["properties"].get("route_category") == "protected"]
        self.assertEqual(len(prot), 1)
        self.assertTrue(prot[0]["properties"].get("separate_cycleway"))
        ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in prot[0]["geometry"]["coordinates"]]
        self.assertTrue(all(abs(y - 6.0) < 0.5 for y in ys), f"Protected lane strayed off cycleway: ys={ys}")

    def test_drcog_protected_duplicate_suppressed_beside_city_cycleway_sidepath(self):
        """Regional DRCOG on-road Protected Bike Lane on an untagged road is suppressed when a
        higher-priority city Sidepath already claims the parallel highway=cycleway."""
        osm = _make_osm(
            {
                # Northbound road carriageway at x=0 (y=0..150), untagged for bikes
                1: (0, 0),
                2: (0, 150),
                # Parallel raised concrete cycleway 9 m east at x=+9 (y=0..150)
                3: (9, 0),
                4: (9, 150),
            },
            [
                (10, [1, 2], {"highway": "secondary", "oneway": "yes", "name": "North Broadway"}),
                (11, [3, 4], {"highway": "cycleway", "oneway": "yes", "foot": "designated", "segregated": "yes"}),
            ],
        )
        city_sidepath = _make_feature(
            [(9, 0), (9, 150)],
            route_category="paths",
            path_subtype="sidepath",
            facility_type="Sidewalk",
            name="N Broadway",
            source_region="denver",
        )
        drcog_prot = _make_feature(
            [(0, 0), (0, 150)],
            route_category="protected",
            facility_type="Protected Bike Lane",
            name="BROADWAY",
            source_region="drcog",
        )
        out, stats = osm_conflation.run(
            {"type": "FeatureCollection", "features": [city_sidepath, drcog_prot]},
            {"osm_data": osm},
        )
        self.assertGreaterEqual(stats.get("suppressed_parallel_cycleway_lanes", 0), 1)
        prot = [f for f in out["features"] if f["properties"].get("route_category") == "protected"]
        paths = [f for f in out["features"] if f["properties"].get("route_category") == "paths"]
        self.assertEqual(len(prot), 0, "Expected duplicate DRCOG on-road protected lane to be suppressed")
        self.assertEqual(len(paths), 1, "Expected city sidepath on parallel cycleway to remain")

    def test_split_osm_crosswalks_merge_and_attach_slip_lane_into_throat(self):
        """Collinear split OSM crosswalk halves (7m + 6m) merge into one 13m leg and attach an
        adjacent 7.5m slip-lane crosswalk so approaching bike lanes clip cleanly outside."""
        from tile_pipeline.pavement import _build_aerial_intersection_throats, _clip_line_outside_throats

        def _cw(a, b):
            return {
                "type": "Feature",
                "properties": {"mark_kind": "crosswalk", "width_m": 2.5},
                "geometry": {"type": "LineString", "coordinates": [_pt(*a), _pt(*b)]},
            }

        markings = [
            # North crosswalk across N-S street (20 m)
            _cw((-10, 12), (10, 12)),
            # South crosswalk across N-S street (20 m)
            _cw((-10, -12), (10, -12)),
            # East crosswalk split into two halves (7.0 m + 6.0 m = 13.0 m)
            _cw((14, 7), (14, 0)),
            _cw((14, 0), (14, -6)),
            # Adjacent channelized slip-lane crosswalk (7.5 m) 6 m north of east crosswalk
            _cw((14, 13), (14, 20.5)),
        ]
        throats = _build_aerial_intersection_throats(markings)
        self.assertEqual(len(throats), 1)
        # Bike lane approaching from east at y=+16 (through slip-lane island) to x=0 must clip at x > 15.3 m
        clipped, did_clip = _clip_line_outside_throats(
            [_pt(40, 16), _pt(0, 16)],
            throats,
            require_bike_throat=False,
        )
        self.assertTrue(did_clip)
        self.assertEqual(len(clipped), 1)
        min_x = min((p[0] - LON0) * M_PER_DEG_LON for p in clipped[0])
        self.assertGreater(min_x, 15.2, f"Slip-lane approach bike lane was not clipped outside throat: min_x={min_x}")

    def test_south_denver_agency_authority_beats_drcog_on_equal_span(self):
        """South Denver municipal, SSPRD, and county claims win over DRCOG when featured status and facility class match."""
        from tile_pipeline.common import AGENCY_AUTHORITY_RANK

        for city_src in (
            "englewood",
            "sheridan",
            "littleton",
            "greenwood_village",
            "centennial",
            "ssprd",
            "aurora",
            "thornton",
            "northglenn",
            "commerce_city",
            "brighton",
            "longmont",
            "lyons",
            "berthoud",
            "loveland",
        ):
            self.assertLess(AGENCY_AUTHORITY_RANK[city_src], AGENCY_AUTHORITY_RANK["drcog"])
        for county_src in ("arapahoe_county", "douglas_county", "larimer_county", "weld_county"):
            self.assertLess(AGENCY_AUTHORITY_RANK[county_src], AGENCY_AUTHORITY_RANK["drcog"])

        osm = {
            "elements": [
                {"type": "node", "id": 1, "lat": LAT0, "lon": LON0},
                {"type": "node", "id": 2, "lat": LAT0, "lon": LON0 + 120.0 / M_PER_DEG_LON},
                {"type": "way", "id": 777, "nodes": [1, 2], "tags": {"highway": "cycleway", "surface": "asphalt"}},
            ]
        }
        local_claim = _make_feature(
            [(0.0, 0.0), (120.0, 0.0)],
            route_category="paths",
            path_subtype="paved",
            facility_type="Multi-Use Path",
            name="Willow Creek Trail",
            label_name="Willow Creek Trail",
            source_region="centennial",
        )
        drcog_claim = _make_feature(
            [(0.0, 0.0), (120.0, 0.0)],
            route_category="paths",
            path_subtype="paved",
            facility_type="Multi-Use Path",
            name="DRCOG Generic Path",
            label_name="DRCOG Generic Path",
            source_region="drcog",
        )
        out, _ = osm_conflation.run(
            {"type": "FeatureCollection", "features": [drcog_claim, local_claim]},
            {"osm_data": osm},
        )
        paths = [f for f in out["features"] if f["properties"].get("route_category") == "paths"]
        self.assertEqual(len(paths), 1)
        self.assertEqual(paths[0]["properties"].get("source_region"), "centennial")
        self.assertEqual(paths[0]["properties"].get("name"), "Willow Creek Trail")


if __name__ == "__main__":
    unittest.main()
