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


if __name__ == "__main__":
    unittest.main()
