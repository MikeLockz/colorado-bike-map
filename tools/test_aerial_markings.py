#!/usr/bin/env python3
"""Unit tests for Front Range aerial crosswalk & bike-crossing extraction hygiene."""

from __future__ import annotations

import math
import os
import sys
import unittest

import numpy as np
from shapely.geometry import Polygon

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
for p in (BACKEND_DIR, TOOLS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

from aerial_markings_prototype import angle_diff_rad, extract_white_markings
from extract_aerial_markings import (
    _clip_crosswalk_ray_bounded,
    _clip_osm_crosswalk_bounded,
    _sanitize_intersection_crosswalks,
)


class AerialCrosswalkExtractionTests(unittest.TestCase):
    def test_skewed_crosswalk_axis_follows_bar_centroids_not_bar_normal(self):
        """Bars painted parallel to traffic (90 deg) on a 16-deg skewed crosswalk must yield ~164 deg axis."""
        m_per_px = 0.10
        h, w = 400, 400
        rgb = np.full((h, w, 3), 85, dtype=np.uint8)
        pave_mask = np.ones((h, w), dtype=np.bool_)
        green_mask = np.zeros((h, w), dtype=np.bool_)

        # Paint 7 vertical zebra bars (2.8m tall x 0.6m wide) staggered along a 164-deg line
        # (dx=+18 px, dy=-5 px per bar -> true crosswalk angle = atan2(-5, 18) % pi = 164.5 deg)
        for k in range(7):
            cx = 110 + k * 18
            cy = 230 - k * 5
            rgb[cy - 14 : cy + 15, cx - 3 : cx + 4, :] = 235

        res = extract_white_markings(rgb, pave_mask, green_mask, m_per_px)
        self.assertEqual(len(res["crosswalks"]), 1, f"Expected 1 skewed crosswalk, got {res['crosswalks']}")
        cw = res["crosswalks"][0]
        self.assertGreaterEqual(cw["bar_count"], 6)
        expected_ang = math.atan2(-5.0, 18.0) % math.pi
        diff_deg = math.degrees(angle_diff_rad(cw["cross_angle"], expected_ang))
        self.assertLessEqual(
            diff_deg,
            3.0,
            f"Expected skewed crosswalk axis ~{math.degrees(expected_ang):.1f} deg, got {math.degrees(cw['cross_angle']):.1f} deg",
        )

    def test_bounded_clip_clamps_runaway_tail_and_bridges_median_only_with_evidence(self):
        """Bounded curb clip prevents shooting into open intersection and gates median bridging on evidence."""
        m_per_px = 0.10
        # Open intersection corridor [100..500] x [100..500] with a center median hole [290..330] x [150..250]
        corridor_u = Polygon(
            [(100, 100), (500, 100), (500, 500), (100, 500)],
            [[(290, 150), (330, 150), (330, 250), (290, 250)]],
        )
        median_u = Polygon([(290, 150), (330, 150), (330, 250), (290, 250)])

        # Case 1: West carriageway bars [210..270, y=200] with NO east evidence -> must NOT bridge median
        res_no_ev = _clip_crosswalk_ray_bounded(
            240.0, 200.0, 1.0, 0.0, -30.0, 30.0,
            corridor_u, median_u, [], [], math.pi * 0.5, m_per_px,
        )
        self.assertIsNotNone(res_no_ev)
        p0, p1, segs = res_no_ev
        self.assertEqual(len(segs), 1)
        self.assertLessEqual(p1[0], 295.0, f"Unexpectedly bridged median without evidence: {segs}")
        # Left side has 110 px (> 10.5 m) to curb at x=100 -> must clamp near real bars (~198) instead of shooting to 108!
        self.assertGreaterEqual(p0[0], 190.0, f"Runaway empty tail was not clamped: {p0}")

        # Case 2: Add 2 orphan white bars on east carriageway [355, 375] -> MUST bridge median cleanly!
        east_bars = [
            {"cx": 355.0, "cy": 200.0, "angle": math.pi * 0.5, "length_m": 2.8},
            {"cx": 375.0, "cy": 200.0, "angle": math.pi * 0.5, "length_m": 2.8},
        ]
        res_ev = _clip_crosswalk_ray_bounded(
            240.0, 200.0, 1.0, 0.0, -30.0, 30.0,
            corridor_u, median_u, [], east_bars, math.pi * 0.5, m_per_px,
        )
        self.assertIsNotNone(res_ev)
        _p0e, _p1e, segs_e = res_ev
        self.assertEqual(len(segs_e), 2, f"Expected 2 median-split carriageways with east bar evidence, got {segs_e}")

    def test_osm_fallback_bounded_never_shoots_past_endpoints(self):
        """OSM fallback clipping must stay near OSM endpoints rather than shooting +/-24m across intersection."""
        m_per_px = 0.10
        corridor_u = Polygon([(50, 50), (650, 50), (650, 650), (50, 650)])
        pts = [[250.0, 300.0], [250.0, 410.0]]  # 11 m OSM crosswalk
        res = _clip_osm_crosswalk_bounded(pts, corridor_u, None, m_per_px, pad_px=25.0, inset_px=7.0)
        self.assertIsNotNone(res)
        p0, p1, _segs = res
        length_m = math.hypot(p1[0] - p0[0], p1[1] - p0[1]) * m_per_px
        self.assertLessEqual(length_m, 16.5, f"OSM fallback blew up to {length_m:.1f}m")

    def test_sanitize_trims_extrapolated_x_crossing_and_corner_tip_overlap(self):
        """Transverse crosswalks intersecting in an extrapolated tail or corner tip must be trimmed cleanly."""
        m_per_px = 0.10
        # Horizontal north crosswalk at y=250 spanning x=[250..450], bars observed across [260..440]
        cw_h = {
            "p0_px": [250.0, 250.0],
            "p1_px": [450.0, 250.0],
            "mid_px": [350.0, 250.0],
            "origin_px": [350.0, 250.0],
            "ux": 1.0,
            "uy": 0.0,
            "nx": 0.0,
            "ny": -1.0,
            "angle": 0.0,
            "span_lo": -100.0,
            "span_hi": 100.0,
            "det_lo": -90.0,
            "det_hi": 90.0,
            "det_len_m": 18.0,
            "bar_depth_m": 2.8,
            "length_m": 20.0,
            "segs_px": [[[250.0, 250.0], [450.0, 250.0]]],
            "bars": 10,
            "source": "aerial_completed",
        }
        # Vertical east crosswalk at x=435 whose extrapolated north tail shoots across cw_h to y=200!
        cw_v = {
            "p0_px": [435.0, 200.0],
            "p1_px": [435.0, 440.0],
            "mid_px": [435.0, 320.0],
            "origin_px": [435.0, 350.0],
            "ux": 0.0,
            "uy": 1.0,
            "nx": 1.0,
            "ny": 0.0,
            "angle": math.pi * 0.5,
            "span_lo": -150.0,
            "span_hi": 90.0,
            "det_lo": -60.0,  # bars only observed y=[290..430]
            "det_hi": 80.0,
            "det_len_m": 14.0,
            "bar_depth_m": 2.8,
            "length_m": 24.0,
            "segs_px": [[[435.0, 200.0], [435.0, 440.0]]],
            "bars": 7,
            "source": "aerial_completed",
        }
        cleaned = _sanitize_intersection_crosswalks([cw_h, cw_v], img_c=350.0, m_per_px=m_per_px)
        self.assertEqual(len(cleaned), 2)
        vert = next(c for c in cleaned if abs(c["uy"]) > 0.9)
        self.assertGreaterEqual(
            vert["p0_px"][1],
            268.0,
            f"Vertical crosswalk extrapolated tail still crosses horizontal crosswalk: {vert['p0_px']}",
        )


if __name__ == "__main__":
    unittest.main()
