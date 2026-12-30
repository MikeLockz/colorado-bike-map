import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tile_pipeline import road_markings

LON0 = -105.0550
LAT0 = 39.9250
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(LAT0))
M_PER_DEG_LAT = 110540.0


def _node(nid: int, x_m: float, y_m: float) -> dict:
    return {
        "type": "node",
        "id": nid,
        "lon": round(LON0 + x_m / M_PER_DEG_LON, 6),
        "lat": round(LAT0 + y_m / M_PER_DEG_LAT, 6),
    }


def _way(wid: int, nds: list[int], tags: dict) -> dict:
    return {"type": "way", "id": wid, "nodes": nds, "tags": tags}


def _rect_pave(x0: float, y0: float, x1: float, y1: float) -> dict:
    def _pt(x, y):
        return [round(LON0 + x / M_PER_DEG_LON, 6), round(LAT0 + y / M_PER_DEG_LAT, 6)]
    return {
        "type": "Feature",
        "properties": {"pave_kind": "corridor"},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[_pt(x0, y0), _pt(x1, y0), _pt(x1, y1), _pt(x0, y1), _pt(x0, y0)]],
        },
    }


class TestRoadMarkings(unittest.TestCase):
    def test_oneway_three_lane_approach_emits_crisp_point_turn_arrows(self):
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 80, 0),
                _node(3, 80, -40),
                _node(4, 80, 40),
                _way(10, [1, 2], {
                    "highway": "secondary",
                    "oneway": "yes",
                    "lanes": "3",
                    "turn:lanes": "left|through|through;right",
                    "cycleway:right": "lane",
                }),
                _way(11, [3, 2, 4], {"highway": "secondary"}),
            ]
        }
        pave = [_rect_pave(-5, -6.5, 85, 5.5)]
        feats, stats = road_markings.build_road_markings_features(pave, osm_data=osm)
        self.assertGreater(stats["marking_features"], 0)
        self.assertEqual(stats["lane_dash"] + stats["lane_solid"], 2)
        self.assertEqual(stats["turn_arrow"], 3)

        arrows = [f for f in feats if f["properties"]["mark_kind"] == "turn_arrow"]
        self.assertEqual(len(arrows), 3)
        icons = [a["properties"]["arrow_icon"] for a in arrows]
        self.assertEqual(icons, ["turn_left", "turn_through", "turn_through_right"])
        for a in arrows:
            self.assertEqual(a["geometry"]["type"], "Point")
            # Traveling east -> compass bearing 90 deg
            self.assertAlmostEqual(a["properties"]["arrow_bearing"], 90.0, delta=1.0)
            self.assertEqual(a["tippecanoe"]["layer"], "road_markings")

        for f in feats:
            if f["properties"]["mark_kind"] in ("lane_dash", "lane_solid"):
                max_x = max((pt[0] - LON0) * M_PER_DEG_LON for pt in f["geometry"]["coordinates"])
                self.assertLess(max_x, 70.0)

    def test_undivided_two_way_with_center_turn_lane_and_crosswalk(self):
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 100, 0),
                _node(3, 95, -6),
                _node(4, 95, 6),
                _way(10, [1, 2], {
                    "highway": "secondary",
                    "oneway": "no",
                    "lanes": "3",
                    "lanes:forward": "1",
                    "lanes:backward": "1",
                    "lanes:both_ways": "1",
                    "turn:lanes:forward": "through;right",
                    "turn:lanes:backward": "left;through",
                }),
                _way(20, [3, 4], {
                    "highway": "footway",
                    "footway": "crossing",
                    "crossing": "marked",
                }),
            ]
        }
        feats, stats = road_markings.build_road_markings_features([], osm_data=osm)
        self.assertEqual(stats["center_yellow"], 2)
        self.assertEqual(stats["turn_arrow"], 4)  # 2 per direction on 100 m approach (>= 85 m repeat)
        self.assertEqual(stats["crosswalk"], 1)
        arrows = [f for f in feats if f["properties"]["mark_kind"] == "turn_arrow"]
        self.assertEqual({a["properties"]["arrow_icon"] for a in arrows}, {"turn_through_right", "turn_through_left"})

    def test_midblock_centerline_shift_generates_smooth_yellow_tapers(self):
        # Reproduces Main St where a 3-lane center-turn road (y=-60..0) meets a 4-lane
        # asymmetric approach (1 fwd / 3 bwd, y=0..60) at non-intersection node 2.
        osm = {
            "elements": [
                _node(1, 0, -60),
                _node(2, 0, 0),
                _node(3, 0, 60),
                _way(10, [1, 2], {
                    "highway": "secondary",
                    "oneway": "no",
                    "lanes": "3",
                    "lanes:forward": "1",
                    "lanes:backward": "1",
                    "lanes:both_ways": "1",
                }),
                _way(11, [2, 3], {
                    "highway": "secondary",
                    "oneway": "no",
                    "lanes": "4",
                    "lanes:forward": "1",
                    "lanes:backward": "3",
                }),
            ]
        }
        feats, stats = road_markings.build_road_markings_features([], osm_data=osm)
        self.assertEqual(stats["center_yellow_tapers"], 2)
        yellows = [f for f in feats if f["properties"]["mark_kind"] == "center_yellow"]
        # 2 yellow lines on south + 2 on north + 2 smooth S-curve tapers = 6 lines
        self.assertEqual(len(yellows), 6)

    def test_crosswalk_split_never_duplicates_arrow_rows_or_paints_inside_intersection(self):
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 68, 0),
                _node(3, 80, 0),
                _node(4, 80, -40),
                _node(5, 80, 40),
                _way(10, [1, 2], {"highway": "secondary", "oneway": "yes", "lanes": "2", "turn:lanes": "left|through"}),
                _way(11, [2, 3], {"highway": "secondary", "oneway": "yes", "lanes": "2", "turn:lanes": "left|through"}),
                _way(12, [4, 3, 5], {"highway": "secondary"}),
            ]
        }
        feats, stats = road_markings.build_road_markings_features([], osm_data=osm)
        arrows = [f for f in feats if f["properties"]["mark_kind"] == "turn_arrow"]
        self.assertEqual(len(arrows), 2)
        for a in arrows:
            lon = a["geometry"]["coordinates"][0]
            self.assertLess((lon - LON0) * M_PER_DEG_LON, 66.0)

    def test_residential_streets_are_not_cluttered_with_lane_markings(self):
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 100, 0),
                _way(10, [1, 2], {"highway": "residential", "lanes": "2"}),
            ]
        }
        feats, stats = road_markings.build_road_markings_features([], osm_data=osm)
        self.assertEqual(feats, [])
        self.assertEqual(stats["marking_features"], 0)

    def test_node_tagged_bike_zebra_plain_road_crossings_and_standalone_zebra_nodes(self):
        # 1. Iris & 15th pattern: footway=crossing way with zebra+bicycle=designated on interior node
        # 2. 13th & Spruce pattern: footway=crossing way with plain highway=crossing road node
        # 3. Standalone zebra crossing node with no footway=crossing way -> synthesized curb-to-curb
        # 4. Explicitly unmarked crossing (crossing=unmarked / crossing:markings=no) -> skipped
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 30, 0),
                _node(3, 60, 0),
                _node(4, 90, 0),
                _node(5, 120, 0),
                _node(6, 150, 0),
                # Interior crossing node #2 with zebra + bicycle=designated (Iris & 15th)
                {**_node(2, 30, 0), "tags": {"highway": "crossing", "crossing": "marked", "crossing:markings": "zebra", "bicycle": "designated", "flashing_lights": "button"}},
                # Plain highway=crossing node #3 (13th & Spruce)
                {**_node(3, 60, 0), "tags": {"highway": "crossing"}},
                # Standalone zebra node #4 (no footway=crossing way)
                {**_node(4, 90, 0), "tags": {"highway": "crossing", "crossing:markings": "zebra"}},
                # Unmarked crossing node #5 (must NOT emit)
                {**_node(5, 120, 0), "tags": {"highway": "crossing", "crossing": "unmarked", "crossing:markings": "no"}},
                _node(20, 30, -8),
                _node(21, 30, 8),
                _node(30, 60, -7),
                _node(31, 60, 7),
                _node(50, 120, -7),
                _node(51, 120, 7),
                _way(10, [1, 2, 3, 4, 5, 6], {"highway": "secondary", "lanes": "2"}),
                _way(200, [20, 2, 21], {"highway": "path", "footway": "crossing", "bicycle": "designated"}),
                _way(201, [30, 3, 31], {"highway": "footway", "footway": "crossing"}),
                _way(202, [50, 5, 51], {"highway": "footway", "footway": "crossing"}),
            ]
        }
        feats, stats = road_markings.build_road_markings_features([], osm_data=osm)
        cws = [f for f in feats if f["properties"]["mark_kind"] == "crosswalk"]
        bike_cws = [f for f in feats if f["properties"]["mark_kind"] == "bike_crosswalk"]
        # 3 crosswalks (Iris-style node-tagged, Spruce-style plain road crossing, standalone zebra node), unmarked skipped
        self.assertEqual(len(cws), 3)
        self.assertEqual(len(bike_cws), 1)
        self.assertEqual(stats["crosswalk_node_synthesized"], 1)
        for cw in cws:
            self.assertEqual(cw["properties"].get("width_m"), 2.5)
        for bcw in bike_cws:
            self.assertEqual(bcw["properties"].get("width_m"), 1.6)

    def test_aerial_markings_overlay_suppresses_osm_crossings_and_emits_parametric_features(self):
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 100, 0),
                _node(3, 50, -6),
                _node(4, 50, 6),
                _way(10, [1, 2], {"highway": "secondary", "lanes": "2"}),
                _way(20, [3, 4], {"highway": "footway", "footway": "crossing", "crossing": "marked"}),
            ]
        }
        mid_lon = round(LON0 + 50.0 / M_PER_DEG_LON, 6)
        mid_lat = round(LAT0, 6)
        aerial = {
            "intersections": [
                {"id": "test_inter", "lat": mid_lat, "lon": mid_lon, "radius_m": 28.0},
            ],
            "features": [
                {
                    "type": "Feature",
                    "properties": {"mark_kind": "crosswalk", "width_m": 2.7},
                    "geometry": {"type": "LineString", "coordinates": [[mid_lon, mid_lat - 0.00005], [mid_lon, mid_lat + 0.00005]]},
                },
                {
                    "type": "Feature",
                    "properties": {"mark_kind": "stop_bar", "width_m": 0.45},
                    "geometry": {"type": "LineString", "coordinates": [[mid_lon - 0.00004, mid_lat - 0.00005], [mid_lon - 0.00004, mid_lat]]},
                },
                {
                    "type": "Feature",
                    "properties": {"mark_kind": "bike_box"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [mid_lon - 0.00003, mid_lat - 0.00004],
                            [mid_lon - 0.00001, mid_lat - 0.00004],
                            [mid_lon - 0.00001, mid_lat - 0.00001],
                            [mid_lon - 0.00003, mid_lat - 0.00001],
                            [mid_lon - 0.00003, mid_lat - 0.00004],
                        ]],
                    },
                },
                {
                    "type": "Feature",
                    "properties": {"mark_kind": "bike_merge_zone", "width_m": 1.6},
                    "geometry": {"type": "LineString", "coordinates": [[mid_lon - 0.0002, mid_lat - 0.00003], [mid_lon - 0.00005, mid_lat - 0.00003]]},
                },
            ],
        }
        feats, stats = road_markings.build_road_markings_features(
            [],
            osm_data=osm,
            aerial_markings_data=aerial,
        )
        self.assertEqual(stats["osm_crosswalk_suppressed_by_aerial"], 1)
        self.assertEqual(stats["crosswalk"], 1)
        self.assertEqual(stats["aerial_stop_bar"], 1)
        self.assertEqual(stats["aerial_bike_box"], 1)
        self.assertEqual(stats["aerial_bike_merge_zone"], 1)
        cws = [f for f in feats if f["properties"]["mark_kind"] == "crosswalk"]
        self.assertEqual(len(cws), 1)
        self.assertEqual(cws[0]["properties"]["width_m"], 2.7)

    def test_turn_arrows_shift_upstream_of_aerial_stop_bar(self):
        # Eastbound road ending at a 4-way intersection at x=60; aerial stop bar placed right where
        # the default OSM turn arrow would sit (~x=45.5) -> arrow must shift ~5.5m upstream!
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 60, 0),
                _node(3, 120, 0),
                _node(4, 60, -40),
                _node(5, 60, 40),
                _way(10, [1, 2], {"highway": "secondary", "lanes": "2", "oneway": "yes", "turn:lanes": "left|through"}),
                _way(11, [2, 3], {"highway": "secondary", "lanes": "2", "oneway": "yes"}),
                _way(12, [4, 2, 5], {"highway": "secondary", "lanes": "2"}),
            ]
        }
        # Baseline without aerial stop bar
        base_feats, _ = road_markings.build_road_markings_features([], osm_data=osm, aerial_markings_path=None)
        base_arrows = [f for f in base_feats if f["properties"]["mark_kind"] == "turn_arrow"]
        self.assertEqual(len(base_arrows), 2)
        base_x = (base_arrows[0]["geometry"]["coordinates"][0] - LON0) * M_PER_DEG_LON

        # Place aerial stop bar right on top of base_x
        sb_lon = round(LON0 + base_x / M_PER_DEG_LON, 6)
        aerial = {
            "intersections": [{"id": "inter_sb", "lat": LAT0, "lon": round(LON0 + 60.0 / M_PER_DEG_LON, 6), "radius_m": 25.0}],
            "features": [
                {
                    "type": "Feature",
                    "properties": {"mark_kind": "stop_bar", "width_m": 0.45},
                    "geometry": {"type": "LineString", "coordinates": [[sb_lon, LAT0 - 0.00008], [sb_lon, LAT0 + 0.00008]]},
                }
            ],
        }
        adj_feats, _ = road_markings.build_road_markings_features([], osm_data=osm, aerial_markings_data=aerial)
        adj_arrows = [f for f in adj_feats if f["properties"]["mark_kind"] == "turn_arrow"]
        self.assertEqual(len(adj_arrows), 2)
        adj_x = (adj_arrows[0]["geometry"]["coordinates"][0] - LON0) * M_PER_DEG_LON
        self.assertLess(adj_x, base_x - 4.0, f"Expected arrow shifted upstream of stop bar: base={base_x}, adj={adj_x}")

    def test_internal_corridor_seam_ignored_for_lane_sizing(self):
        # Two abutting DRCOG corridor polygons meeting along an internal tile seam at y=-2.0
        # inside a 17.5 m wide 5-lane eastbound carriageway (y=-8.5..+9.0). Lanes must span
        # the full outer curb-to-curb carriageway rather than stopping at the y=-2.0 seam.
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 100, 0),
                _way(10, [1, 2], {"highway": "primary", "oneway": "yes", "lanes": "5"}),
            ]
        }
        pave = [
            _rect_pave(-5, -8.5, 105, -2.0),
            _rect_pave(-5, -2.0, 105, 9.0),
        ]
        feats, _ = road_markings.build_road_markings_features(pave, osm_data=osm, aerial_markings_path=None)
        dashes = [f for f in feats if f["properties"]["mark_kind"] == "lane_dash"]
        self.assertEqual(len(dashes), 4)
        ys = sorted((d["geometry"]["coordinates"][0][1] - LAT0) * M_PER_DEG_LAT for d in dashes)
        # Span across the 4 interior dividers of a 5-lane ~16.8 m carriageway should be ~10 m (not ~5.5 m)
        self.assertGreater(ys[-1] - ys[0], 9.0)
        self.assertLess(ys[0], -3.0)

    def test_car_lane_dividers_stop_at_aerial_stop_bar_and_never_cross_divided_intersection(self):
        # Divided intersection with a short 22 m interior connector between two major nodes (x=60, x=82)
        # and an aerial intersection with crosswalks + stop bars bounding [52..90].
        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 60, 0),
                _node(3, 82, 0),
                _node(4, 150, 0),
                _node(5, 60, -40),
                _node(6, 60, 40),
                _node(7, 82, -40),
                _node(8, 82, 40),
                _way(10, [1, 2], {"highway": "primary", "oneway": "yes", "lanes": "3"}),
                _way(11, [2, 3], {"highway": "primary", "oneway": "yes", "lanes": "3"}),
                _way(12, [3, 4], {"highway": "primary", "oneway": "yes", "lanes": "3"}),
                _way(13, [5, 2, 6], {"highway": "primary", "oneway": "yes", "lanes": "2"}),
                _way(14, [7, 3, 8], {"highway": "primary", "oneway": "yes", "lanes": "2"}),
            ]
        }
        def _ll(x, y):
            return [round(LON0 + x / M_PER_DEG_LON, 6), round(LAT0 + y / M_PER_DEG_LAT, 6)]
        aerial = {
            "intersections": [{"id": "div_inter", "lat": LAT0, "lon": round(LON0 + 71.0 / M_PER_DEG_LON, 6), "radius_m": 28.0}],
            "features": [
                {"type": "Feature", "properties": {"mark_kind": "crosswalk", "intersection_id": "div_inter", "aerial_source": "drcog_2024_3in"},
                 "geometry": {"type": "LineString", "coordinates": [_ll(55, -14), _ll(55, 14)]}},
                {"type": "Feature", "properties": {"mark_kind": "crosswalk", "intersection_id": "div_inter", "aerial_source": "drcog_2024_3in"},
                 "geometry": {"type": "LineString", "coordinates": [_ll(87, -14), _ll(87, 14)]}},
                {"type": "Feature", "properties": {"mark_kind": "stop_bar", "intersection_id": "div_inter", "aerial_source": "drcog_2024_3in"},
                 "geometry": {"type": "LineString", "coordinates": [_ll(51, -14), _ll(51, 0)]}},
            ],
        }
        feats, _ = road_markings.build_road_markings_features([], osm_data=osm, aerial_markings_data=aerial)
        # No lane_dash may cross past the x=51 stop bar or sit inside the 2D box [51..87] x [-14..+14]
        for f in feats:
            if f["properties"]["mark_kind"] in ("lane_dash", "lane_solid", "center_yellow"):
                xs = [(pt[0] - LON0) * M_PER_DEG_LON for pt in f["geometry"]["coordinates"]]
                ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in f["geometry"]["coordinates"]]
                if max(xs) < 100.0 and min(xs) < 55.0 and max(abs(y) for y in ys) < 10.0:
                    self.assertLessEqual(max(xs), 50.6, f"Lane divider crossed stop bar at x=51: xs={xs}")
                # Nothing stranded inside the 2D intersection box [51..87] x [-14..+14]
                for x, y in zip(xs, ys):
                    self.assertFalse(
                        51.0 <= x <= 87.0 and -13.5 <= y <= 13.5,
                        f"Car lane line vertex inside intersection box: ({x:.1f}, {y:.1f})",
                    )

    def test_flared_oneway_gore_anchors_lanes_to_stable_curb_and_neighbors(self):
        # Mirrors NB Sheridan Blvd approaching W 120th Ave:
        # - Way 10 (y=0..65): 5 lanes (left|left|||right), tight curbs at x=-11.5..+6.4 (w_drive~17.2m)
        # - Way 11 (y=65..95): 4 lanes (left|left||), left median steady at x=-11.4, right curb flares to +8.5
        # Lanes on Way 11 must stay anchored to the left median curb (~-11.05) and align smoothly
        # with Way 10's leftmost 3 dividers (~-7.6, -4.2, -0.7) instead of re-centering into the right gore.
        def _pt(x, y):
            return [round(LON0 + x / M_PER_DEG_LON, 6), round(LAT0 + y / M_PER_DEG_LAT, 6)]

        osm = {
            "elements": [
                _node(1, 0, 0),
                _node(2, 0, 65),
                _node(3, 0, 95),
                _way(10, [1, 2], {
                    "highway": "primary",
                    "oneway": "yes",
                    "lanes": "5",
                    "turn:lanes": "left|left|||right",
                }),
                _way(11, [2, 3], {
                    "highway": "primary",
                    "oneway": "yes",
                    "lanes": "4",
                    "turn:lanes": "left|left||",
                }),
            ]
        }
        pave = [{
            "type": "Feature",
            "properties": {"pave_kind": "corridor"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    _pt(-11.5, -5),
                    _pt(6.4, -5),
                    _pt(6.4, 65),
                    _pt(8.8, 100),
                    _pt(-11.4, 100),
                    _pt(-11.5, -5),
                ]],
            },
        }]
        feats, _ = road_markings.build_road_markings_features(pave, osm_data=osm, aerial_markings_path=None)

        # Sample lane dividers on way 10 (mid y~30) and way 11 (mid y~85)
        w10_xs = []
        w11_xs = []
        for f in feats:
            if f["properties"]["mark_kind"] not in ("lane_dash", "lane_solid"):
                continue
            coords = f["geometry"]["coordinates"]
            ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in coords]
            xs = [(pt[0] - LON0) * M_PER_DEG_LON for pt in coords]
            mid_y = 0.5 * (min(ys) + max(ys))
            mid_x = 0.5 * (xs[0] + xs[-1])
            if 15.0 <= mid_y <= 50.0:
                w10_xs.append(mid_x)
            elif 76.0 <= mid_y <= 92.0:
                w11_xs.append(mid_x)

        w10_xs.sort()
        w11_xs.sort()
        self.assertEqual(len(w10_xs), 4)
        self.assertEqual(len(w11_xs), 3)
        # All 3 continuing dividers on way 11 must align within 0.6 m of way 10's leftmost 3 dividers
        for x10, x11 in zip(w10_xs[:3], w11_xs):
            self.assertAlmostEqual(x10, x11, delta=0.6)

    def test_clip_crosswalk_to_pavement_curbs_trims_overhang_and_splits_median(self):
        """Crosswalks extending past DRCOG road curbs are trimmed flush inside pavement and split around medians."""
        from tile_pipeline.road_markings import (
            _build_road_curb_index_for_markings,
            _clip_crosswalk_to_pavement_curbs,
        )

        def _ll(xm: float, ym: float) -> list[float]:
            return [round(LON0 + xm / M_PER_DEG_LON, 6), round(LAT0 + ym / M_PER_DEG_LAT, 6)]

        # Road corridor [-10..10] x [-20..20] with a center median island hole [-1.5..1.5] x [-15..15]
        pave_feat = {
            "type": "Feature",
            "properties": {"pave_kind": "corridor"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [_ll(-10, -20), _ll(10, -20), _ll(10, 20), _ll(-10, 20), _ll(-10, -20)],
                    [_ll(-1.5, -15), _ll(-1.5, 15), _ll(1.5, 15), _ll(1.5, -15), _ll(-1.5, -15)],
                ],
            },
        }
        bbox = (LON0 - 0.0003, LAT0 - 0.0003, LON0 + 0.0003, LAT0 + 0.0003)
        curb_grid = _build_road_curb_index_for_markings([pave_feat], [bbox])

        # Crosswalk extending 4 m onto both sidewalks and across the center median
        cw = [_ll(-14, 0), _ll(14, 0)]
        clipped = _clip_crosswalk_to_pavement_curbs(cw, curb_grid, curb_inset_m=0.18, min_span_m=2.0)
        self.assertEqual(len(clipped), 2, f"Expected 2 median-split spans, got {clipped}")
        left_xs = sorted((pt[0] - LON0) * M_PER_DEG_LON for pt in clipped[0])
        right_xs = sorted((pt[0] - LON0) * M_PER_DEG_LON for pt in clipped[1])
        self.assertAlmostEqual(left_xs[0], -9.82, delta=0.15)
        self.assertAlmostEqual(left_xs[-1], -1.68, delta=0.15)
        self.assertAlmostEqual(right_xs[0], 1.68, delta=0.15)
        self.assertAlmostEqual(right_xs[-1], 9.82, delta=0.15)

    def test_cached_aerial_markings_have_zero_intersecting_crosswalks(self):
        """Committed backend/aerial_markings.json must have zero intersecting crosswalks or interior merge zones."""
        import json
        from collections import defaultdict

        aerial_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aerial_markings.json")
        if not os.path.isfile(aerial_path):
            self.skipTest("backend/aerial_markings.json not present")
        with open(aerial_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)

        by_id = defaultdict(list)
        for feat in data.get("features") or ():
            iid = str((feat.get("properties") or {}).get("intersection_id") or "")
            if iid:
                by_id[iid].append(feat)

        def _segs_intersect(a1, a2, b1, b2) -> bool:
            ax, ay = a2[0] - a1[0], a2[1] - a1[1]
            bx, by = b2[0] - b1[0], b2[1] - b1[1]
            denom = ax * by - ay * bx
            if abs(denom) < 1e-6:
                return False
            dx, dy = b1[0] - a1[0], b1[1] - a1[1]
            t = (dx * by - dy * bx) / denom
            u = (dx * ay - dy * ax) / denom
            return 0.0 <= t <= 1.0 and 0.0 <= u <= 1.0

        crossing_intersections: list[str] = []
        for inter in data.get("intersections") or ():
            iid = inter["id"]
            lon0, lat0 = float(inter["lon"]), float(inter["lat"])
            mx = 111320.0 * math.cos(math.radians(lat0))
            my = 110540.0
            cws = []
            for feat in by_id.get(iid, ()):
                if (feat.get("properties") or {}).get("mark_kind") != "crosswalk":
                    continue
                coords = (feat.get("geometry") or {}).get("coordinates") or []
                if len(coords) >= 2:
                    p0 = ((coords[0][0] - lon0) * mx, (coords[0][1] - lat0) * my)
                    p1 = ((coords[-1][0] - lon0) * mx, (coords[-1][1] - lat0) * my)
                    cws.append((p0, p1))
            for i in range(len(cws)):
                for j in range(i + 1, len(cws)):
                    if _segs_intersect(cws[i][0], cws[i][1], cws[j][0], cws[j][1]):
                        crossing_intersections.append(iid)
                        break
                else:
                    continue
                break

        self.assertEqual(
            crossing_intersections,
            [],
            f"Found intersecting crosswalks in aerial_markings.json: {crossing_intersections[:10]}",
        )

    def test_foot_no_cycleway_crossings_and_osm_throat_clipping(self):
        """Suppress cycleway=crossing routing connectors into intersection centers,
        emit bike-only (no zebra crosswalk) for foot=no crossrides, and clip center_yellow
        outside major OSM crosswalk throats (including split crosswalk halves)."""
        osm = {
            "elements": [
                # N-S arterial and E-W street meeting at center node 1 (0, 0)
                _node(1, 0, 0),
                _node(2, 0, 70),
                _node(3, 0, -70),
                _node(4, -70, 0),
                _node(5, 70, 0),
                # East crosswalk split at road centerline node 6 (15, 0) into 7m + 6m halves
                _node(6, 15, 0),
                _node(7, 15, 7),
                _node(8, 15, -6),
                # North crosswalk across N-S arterial at y=15 (16 m)
                _node(9, -8, 15),
                _node(10, 8, 15),
                # West crosswalk across E-W street at x=-15 (13 m)
                _node(11, -15, 7),
                _node(12, -15, -6),
                # Diagonal foot=no cycleway=crossing connector into intersection center node 1
                _node(13, -15, 5),
                # Genuine curb-to-curb foot=no bike-only crossride at x=45
                _node(14, 45, 6),
                _node(15, 45, -6),
                _way(100, [3, 1, 2], {"highway": "secondary", "lanes": "4", "name": "North Broadway"}),
                _way(101, [4, 1, 6, 5], {"highway": "tertiary", "lanes": "2", "name": "Blake Street"}),
                # Split east crosswalk halves (7 m and 6 m)
                _way(200, [7, 6], {"highway": "footway", "footway": "crossing", "crossing": "traffic_signals", "crossing:markings": "zebra", "bicycle": "designated"}),
                _way(201, [6, 8], {"highway": "footway", "footway": "crossing", "crossing": "traffic_signals", "crossing:markings": "zebra"}),
                # North and west crosswalks
                _way(202, [9, 10], {"highway": "footway", "footway": "crossing", "crossing": "traffic_signals", "crossing:markings": "zebra"}),
                _way(203, [11, 12], {"highway": "footway", "footway": "crossing", "crossing": "traffic_signals", "crossing:markings": "zebra"}),
                # Diagonal routing connector terminating at intersection center node 1
                _way(204, [13, 1], {"highway": "cycleway", "cycleway": "crossing", "foot": "no", "crossing": "traffic_signals", "crossing:markings": "zebra"}),
                # Mid-block curb-to-curb bike-only crossride (foot=no)
                _way(205, [14, 15], {"highway": "cycleway", "cycleway": "crossing", "foot": "no", "crossing": "traffic_signals", "crossing:markings": "zebra"}),
            ]
        }
        feats, stats = road_markings.build_road_markings_features([], osm_data=osm)
        self.assertEqual(stats.get("cycleway_connector_crossings_suppressed"), 1)

        cws = [f for f in feats if f["properties"]["mark_kind"] == "crosswalk"]
        bike_cws = [f for f in feats if f["properties"]["mark_kind"] == "bike_crosswalk"]
        # Way 204 must NOT appear in either crosswalk or bike_crosswalk
        for f in cws + bike_cws:
            xs = [(p[0] - LON0) * M_PER_DEG_LON for p in f["geometry"]["coordinates"]]
            ys = [(p[1] - LAT0) * M_PER_DEG_LAT for p in f["geometry"]["coordinates"]]
            self.assertFalse(
                any(abs(x) < 1.0 and abs(y) < 1.0 for x, y in zip(xs, ys)),
                f"Diagonal intersection-center connector leaked into markings: {f}",
            )
        # Mid-block foot=no crossride at x=45 must emit bike_crosswalk ONLY (never pedestrian crosswalk)
        cws_at_45 = [f for f in cws if all(abs((p[0] - LON0) * M_PER_DEG_LON - 45.0) < 1.0 for p in f["geometry"]["coordinates"])]
        bike_at_45 = [f for f in bike_cws if all(abs((p[0] - LON0) * M_PER_DEG_LON - 45.0) < 1.0 for p in f["geometry"]["coordinates"])]
        self.assertEqual(len(cws_at_45), 0)
        self.assertEqual(len(bike_at_45), 1)

        # Blake Street center_yellow on east leg must be clipped cleanly outside the merged east crosswalk (x > 16 m)
        east_yellows = [
            f for f in feats
            if f["properties"]["mark_kind"] == "center_yellow"
            and all(abs((p[1] - LAT0) * M_PER_DEG_LAT) < 2.0 for p in f["geometry"]["coordinates"])
            and max((p[0] - LON0) * M_PER_DEG_LON for p in f["geometry"]["coordinates"]) > 20.0
        ]
        self.assertTrue(east_yellows, "Expected east-leg Blake St center_yellow lines")
        for f in east_yellows:
            min_x = min((p[0] - LON0) * M_PER_DEG_LON for p in f["geometry"]["coordinates"])
            self.assertGreater(min_x, 15.8, f"center_yellow bled across east crosswalk: min_x={min_x}")


if __name__ == "__main__":
    unittest.main()
