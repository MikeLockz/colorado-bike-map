import json
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tile_pipeline import pavement

LON0 = -105.0550
LAT0 = 39.9250
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(LAT0))
M_PER_DEG_LAT = 110540.0


def _pt(x_m: float, y_m: float) -> list[float]:
    return [round(LON0 + x_m / M_PER_DEG_LON, 6), round(LAT0 + y_m / M_PER_DEG_LAT, 6)]


def _rect_poly(x0: float, y0: float, x1: float, y1: float, pave_kind: str = "corridor") -> dict:
    return {
        "type": "Feature",
        "properties": {"pave_kind": pave_kind},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                _pt(x0, y0), _pt(x1, y0), _pt(x1, y1), _pt(x0, y1), _pt(x0, y0),
            ]],
        },
        "tippecanoe": {"layer": "road_pavement", "minzoom": 15, "maxzoom": 15},
    }


def _lane_feature(
    pts_m: list[tuple[float, float]],
    *,
    lane_side: str = "right",
    onroad_subtype: str = "lane",
    is_oneway: bool = True,
    road_class: str = "major",
    minzoom: int = 12,
    maxzoom: int | None = None,
    divided_overview: bool = False,
) -> dict:
    tip = {"layer": "bike_routes", "minzoom": minzoom}
    if maxzoom is not None:
        tip["maxzoom"] = maxzoom
    return {
        "type": "Feature",
        "properties": {
            "route_category": "protected" if onroad_subtype == "protected" else "lanes",
            "onroad_subtype": onroad_subtype,
            "lane_side": lane_side,
            "is_oneway": is_oneway,
            "road_class": road_class,
            "divided_overview": divided_overview,
        },
        "geometry": {"type": "LineString", "coordinates": [_pt(x, y) for x, y in pts_m]},
        "tippecanoe": tip,
    }


class TestPavementAndCurbSnapping(unittest.TestCase):
    def test_wb_and_eb_oneway_lanes_snap_to_opposite_outer_curbs(self):
        # Surveyed WB carriageway (y in [0.5, 9.5], width 9 m) and EB carriageway (y in [-10.5, -1.5], width 9 m)
        pave = [
            _rect_poly(-100, 0.5, 100, 9.5, "corridor"),
            _rect_poly(-100, -10.5, 100, -1.5, "corridor"),
            _rect_poly(-100, -1.5, 100, 0.5, "median_green"),
        ]
        wb = _lane_feature([(80, 5.0), (-80, 5.0)], lane_side="right", is_oneway=True)
        eb = _lane_feature([(-80, -6.0), (80, -6.0)], lane_side="right", is_oneway=True)

        out, stats = pavement.prepare_curb_snapped_bike_features([wb, eb], pave)
        self.assertEqual(stats["curb_snapped_features"], 2)
        self.assertEqual(stats["curb_snapped_from_pavement"], 2)

        snapped = [f for f in out if f["properties"].get("curb_snapped")]
        overview = [f for f in out if not f["properties"].get("curb_snapped")]
        self.assertEqual(len(snapped), 2)
        self.assertEqual(len(overview), 2)
        for ov in overview:
            self.assertEqual(ov["tippecanoe"]["maxzoom"], 14)

        # WB travels west (-x) along y=5 -> outer right curb is NORTH at y=9.5, inset 0.85 m -> y ~= 8.65 m
        wb_snap = snapped[0]
        self.assertEqual(wb_snap["tippecanoe"]["minzoom"], 15)
        wb_ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in wb_snap["geometry"]["coordinates"]]
        self.assertAlmostEqual(sum(wb_ys) / len(wb_ys), 8.65, delta=0.25)

        # EB travels east (+x) along y=-6 -> outer right curb is SOUTH at y=-10.5, inset 0.85 m -> y ~= -9.65 m
        eb_snap = snapped[1]
        eb_ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in eb_snap["geometry"]["coordinates"]]
        self.assertAlmostEqual(sum(eb_ys) / len(eb_ys), -9.65, delta=0.25)

    def test_undivided_both_sides_emits_two_curb_snapped_lines_and_bridges_intersection_gap(self):
        # Two blocks separated by a 20 m cross-street gap (x in [-10, 10])
        pave = [
            _rect_poly(-90, -5.0, -10, 5.0, "corridor"),
            _rect_poly(10, -5.0, 90, 5.0, "corridor"),
        ]
        street = _lane_feature([(-80, 0.0), (80, 0.0)], lane_side="both", is_oneway=False)

        out, stats = pavement.prepare_curb_snapped_bike_features([street], pave)
        snapped = [f for f in out if f["properties"].get("curb_snapped")]
        self.assertEqual(len(snapped), 2)
        self.assertEqual(stats["curb_snapped_from_pavement"], 2)

        avg_ys = sorted(
            sum((pt[1] - LAT0) * M_PER_DEG_LAT for pt in feat["geometry"]["coordinates"])
            / len(feat["geometry"]["coordinates"])
            for feat in snapped
        )
        # One line hugs south curb (~-4.15 m), the reversed line hugs north curb (~+4.15 m)
        self.assertAlmostEqual(avg_ys[0], -4.15, delta=0.35)
        self.assertAlmostEqual(avg_ys[1], 4.15, delta=0.35)
        for feat in snapped:
            ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in feat["geometry"]["coordinates"]]
            expected = -4.15 if sum(ys) < 0 else 4.15
            # Even across the intersection gap at x=0, curb distance stays smoothly bridged
            for y in ys:
                self.assertAlmostEqual(y, expected, delta=0.35)

    def test_undivided_to_divided_split_chains_continuously_and_trims_t_overshoot(self):
        # Reproduces East Midway Blvd (EB along y=50) & Spader Way (N-S along x=0):
        # - Spader Way south of y=0 is undivided two-way (lane_side="both")
        # - Spader Way north of y=0 splits into divided NB (x=0 -> y=55, overshooting EB Midway)
        #   and SB (y=55 -> x=0)
        # - EB East Midway is split into west (x=-80..0) and east (x=0..80) segments at x=0
        pave = [
            _rect_poly(-90, 44.0, 90, 56.0, "corridor"),   # EB East Midway (south curb at y=44)
            _rect_poly(-5.5, -80.0, 5.5, 44.0, "corridor"),  # Spader Way (curbs at x=-5.5 and x=+5.5)
        ]
        midway_w = _lane_feature([(-80, 50), (0, 50)], lane_side="right", is_oneway=True)
        midway_e = _lane_feature([(0, 50), (80, 50)], lane_side="right", is_oneway=True)
        spader_south = _lane_feature([(0, -70), (0, 0)], lane_side="both", is_oneway=False)
        spader_nb = _lane_feature([(0, 0), (0, 54)], lane_side="right", is_oneway=True)
        spader_sb = _lane_feature([(0, 54), (0, 0)], lane_side="right", is_oneway=True)

        out, stats = pavement.prepare_curb_snapped_bike_features(
            [midway_w, midway_e, spader_south, spader_nb, spader_sb], pave
        )
        self.assertGreaterEqual(stats["curb_chains_merged"], 3)
        self.assertGreaterEqual(stats["curb_t_overshoots_trimmed"], 2)

        snapped = [f for f in out if f["properties"].get("curb_snapped")]
        # Should collapse into 3 clean continuous curb lines: EB Midway, NB Spader, SB Spader
        self.assertEqual(len(snapped), 3)

        # Verify both NB and SB Spader Way were trimmed right at EB East Midway's curb (~y=44.85)
        # instead of poking up to y=54 in the middle of the intersection!
        for feat in snapped:
            coords = feat["geometry"]["coordinates"]
            xs = [(pt[0] - LON0) * M_PER_DEG_LON for pt in coords]
            ys = [(pt[1] - LAT0) * M_PER_DEG_LAT for pt in coords]
            if max(xs) - min(xs) < 20.0:  # N-S Spader Way curb line
                self.assertLessEqual(max(ys), 46.0)
                self.assertGreaterEqual(max(ys), 43.5)

    def test_divided_overview_and_sharrows_are_untouched_and_fallback_works_outside_coverage(self):
        ov_only = _lane_feature([(0, 0), (50, 0)], maxzoom=14, divided_overview=True)
        sharrow = _lane_feature([(0, 0), (50, 0)], onroad_subtype="sharrow", lane_side="center")
        outside = _lane_feature([(500, 500), (600, 500)], lane_side="right", road_class="minor", is_oneway=False)

        out, stats = pavement.prepare_curb_snapped_bike_features([ov_only, sharrow, outside], [])
        self.assertEqual(stats["curb_snapped_features"], 1)
        self.assertEqual(stats["curb_snapped_fallback"], 1)
        # Overview-only passes through; z12-14 & z15+ centered sharrow + ribbon polygon; outside(z12-14) + outside(z15+ fallback)
        self.assertEqual(len(out), 6)
        self.assertEqual(stats["sharrow_polygon_features"], 1)

    def test_load_pavement_features_normalizes_drcog_type_and_surface(self):
        sample = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"Type": "Corridor", "Surface": "Paved"},
                    "geometry": {"type": "Polygon", "coordinates": [[_pt(0, 0), _pt(10, 0), _pt(10, 10), _pt(0, 0)]]},
                },
                {
                    "type": "Feature",
                    "properties": {"Type": "Median", "Surface": "Mixed"},
                    "geometry": {"type": "Polygon", "coordinates": [[_pt(0, 0), _pt(5, 0), _pt(5, 5), _pt(0, 0)]]},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            p = os.path.join(tmpdir, "pave.json")
            with open(p, "w", encoding="utf-8") as handle:
                json.dump(sample, handle)
            feats = pavement.load_pavement_features(p)
        self.assertEqual(len(feats), 2)
        self.assertEqual([f["properties"]["pave_kind"] for f in feats], ["corridor", "median_green"])
        self.assertEqual(feats[0]["tippecanoe"], {"layer": "road_pavement", "minzoom": 15, "maxzoom": 15})


if __name__ == "__main__":
    unittest.main()
