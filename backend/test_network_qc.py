import gzip
import json
import math
import os
import struct
import sys
import tempfile
import unittest

import networkx as nx

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(REPO_ROOT, "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import audit_network_qc as qc
from pmtiles_reader import (
    COMPRESSION_GZIP,
    PMTILES_MAGIC,
    PMTILES_SPEC_VERSION,
    TILE_TYPE_MVT,
    zxy_to_tileid,
)

# Reference origin in Broomfield/Boulder Front Range corridor
BASE_LAT = 39.9500
BASE_LON = -105.0800
COS_LAT = math.cos(math.radians(BASE_LAT))


def _pt(x_m: float, y_m: float, base_lon: float = BASE_LON, base_lat: float = BASE_LAT) -> list[float]:
    """Convert local meter offsets (east, north) to [lon, lat]."""
    return [
        round(base_lon + x_m / (111320.0 * COS_LAT), 7),
        round(base_lat + y_m / 110540.0, 7),
    ]


def _feat(
    coords: list[list[float]],
    *,
    minzoom: int = 12,
    route_category: str = "paths",
    path_subtype: str = "paved",
    bike_tier: int = 2,
    featured_route: str = "",
    label_name: str = "Test Trail",
    name: str = "Test Trail",
    facility_type: str = "Multi-Use Path",
    source_region: str = "broomfield",
) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coords},
        "properties": {
            "route_category": route_category,
            "path_subtype": path_subtype,
            "bike_tier": bike_tier,
            "featured_route": featured_route,
            "label_name": label_name,
            "name": name,
            "FACILITYTYPE": facility_type,
            "source_region": source_region,
        },
        "tippecanoe": {"minzoom": minzoom, "layer": "bike_routes"},
    }


def _fc(*features: dict) -> dict:
    return {"type": "FeatureCollection", "features": list(features)}


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def _encode_mvt_tile(layer_name: str, feature_props_list: list[dict]) -> bytes:
    """Build a minimal valid MVT v2 protobuf payload with keys/values/features."""
    keys = []
    key_idx = {}
    values = []
    val_idx = {}

    def get_key(k: str) -> int:
        if k not in key_idx:
            key_idx[k] = len(keys)
            keys.append(k)
        return key_idx[k]

    def get_val(v) -> int:
        if v not in val_idx:
            val_idx[v] = len(values)
            values.append(v)
        return val_idx[v]

    feat_msgs = []
    for props in feature_props_list:
        tags = bytearray()
        for k, v in props.items():
            tags.extend(_encode_varint(get_key(k)))
            tags.extend(_encode_varint(get_val(v)))
        feat_msgs.append(_pb_bytes(2, bytes(tags)))

    layer_buf = bytearray()
    layer_buf.extend(_pb_bytes(1, layer_name.encode("utf-8")))
    for fm in feat_msgs:
        layer_buf.extend(_pb_bytes(2, fm))
    for k in keys:
        layer_buf.extend(_pb_bytes(3, k.encode("utf-8")))
    for v in values:
        if isinstance(v, str):
            val_msg = _pb_bytes(1, v.encode("utf-8"))
        elif isinstance(v, int):
            val_msg = _encode_varint((4 << 3) | 0) + _encode_varint(v)
        else:
            val_msg = _pb_bytes(1, str(v).encode("utf-8"))
        layer_buf.extend(_pb_bytes(4, val_msg))

    return _pb_bytes(3, bytes(layer_buf))


def _write_synthetic_pmtiles(path: str, tiles_by_zxy: dict, layer_name: str = "bike_routes") -> None:
    """Write a minimal valid PMTiles v3 archive for Detector 10 testing."""
    sorted_items = sorted(
        ((zxy_to_tileid(z, x, y), payload) for (z, x, y), payload in tiles_by_zxy.items()),
        key=lambda item: item[0],
    )
    tile_data = bytearray()
    entries = []
    for tile_id, raw_payload in sorted_items:
        gz = gzip.compress(raw_payload)
        offset = len(tile_data)
        tile_data.extend(gz)
        entries.append((tile_id, offset, len(gz), 1))

    # Encode root directory
    dir_buf = bytearray()
    dir_buf.extend(_encode_varint(len(entries)))
    last_id = 0
    for tid, _, _, _ in entries:
        dir_buf.extend(_encode_varint(tid - last_id))
        last_id = tid
    for _, _, _, rl in entries:
        dir_buf.extend(_encode_varint(rl))
    for _, _, ln, _ in entries:
        dir_buf.extend(_encode_varint(ln))
    for idx, (_, off, _, _) in enumerate(entries):
        if idx > 0 and off == entries[idx - 1][1] + entries[idx - 1][2]:
            dir_buf.extend(_encode_varint(0))
        else:
            dir_buf.extend(_encode_varint(off + 1))

    root_dir_bytes = gzip.compress(bytes(dir_buf))
    meta_bytes = gzip.compress(
        json.dumps(
            {
                "name": "Synthetic Bike Routes",
                "vector_layers": [{"id": layer_name, "minzoom": 8, "maxzoom": 15, "fields": {}}],
            }
        ).encode("utf-8")
    )
    root_off = 127
    meta_off = root_off + len(root_dir_bytes)
    leaf_off = meta_off + len(meta_bytes)
    data_off = leaf_off

    header = bytearray()
    header.extend(PMTILES_MAGIC)
    header.append(PMTILES_SPEC_VERSION)
    header.extend(
        struct.pack(
            "<11Q6B4iB2i",
            root_off,
            len(root_dir_bytes),
            meta_off,
            len(meta_bytes),
            leaf_off,
            0,
            data_off,
            len(tile_data),
            len(entries),
            len(entries),
            len(entries),
            1,
            COMPRESSION_GZIP,
            COMPRESSION_GZIP,
            TILE_TYPE_MVT,
            8,
            15,
            int(-105.3 * 1e7),
            int(39.85 * 1e7),
            int(-104.98 * 1e7),
            int(40.105 * 1e7),
            12,
            int(-105.16 * 1e7),
            int(39.98 * 1e7),
        )
    )
    with open(path, "wb") as handle:
        handle.write(header)
        handle.write(root_dir_bytes)
        handle.write(meta_bytes)
        handle.write(tile_data)


class NetworkQCAuditTests(unittest.TestCase):
    # --- Detector 1: Zoom-induced component splits ---
    def test_detector_01_zoom_component_split(self):
        fc = _fc(
            _feat([_pt(0, 0), _pt(200, 0)], minzoom=12, label_name="Split Path"),
            _feat([_pt(200, 0), _pt(250, 0)], minzoom=15, label_name="Split Path"),  # hidden at z12-z14
            _feat([_pt(250, 0), _pt(450, 0)], minzoom=12, label_name="Split Path"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 13, 14, 15])
        splits = [f for f in rep["findings"] if f["detector"] == "zoom_component_splits"]
        self.assertGreaterEqual(len(splits), 3)  # split at z12, z13, z14
        self.assertTrue(all(f["root_cause"] == qc.ROOT_CAUSE_GEN for f in splits))
        self.assertTrue(all(f["metrics"]["hidden_bridge_count"] >= 1 for f in splits))

    # --- Detector 2: Floating short islands, micro-slivers, exact duplicates, 180° hairpins ---
    def test_detector_02_floating_islands_and_slivers(self):
        # 2a: Short 120m island connected at z15 via deferred segment (generalization_bug)
        #     + standalone 100m island disconnected even at z15 (raw_gis_gap)
        # 2b: 0.8 m micro-sliver
        # 2c: exact duplicate
        # 2d: 180° hairpin spike
        fc = _fc(
            # Connected at z15 -> 600 m total, but isolated 120 m at z12
            _feat([_pt(0, 0), _pt(120, 0)], minzoom=12, route_category="paths", path_subtype="sidepath", label_name=""),
            _feat([_pt(120, 0), _pt(600, 0)], minzoom=15, route_category="paths", path_subtype="sidepath", label_name=""),
            # Raw floating island (100 m even at z15)
            _feat([_pt(0, 500), _pt(100, 500)], minzoom=12, route_category="lanes", path_subtype="", label_name="Orphan Lane"),
            # Micro-sliver (< 2 m)
            _feat([_pt(500, 500), _pt(500.8, 500)], minzoom=15, label_name="Sliver"),
            # Exact duplicate (reversed vertex order too)
            _feat([_pt(800, 0), _pt(950, 0)], minzoom=12, label_name="Dup Line"),
            _feat([_pt(950, 0), _pt(800, 0)], minzoom=12, label_name="Dup Line"),
            # 180° hairpin spike
            _feat([_pt(1200, 0), _pt(1260, 0), _pt(1210, 0)], minzoom=12, label_name="Hairpin Path"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 13, 15])
        f2 = [f for f in rep["findings"] if f["detector"] == "floating_islands_and_slivers"]
        subtypes = {f["subtype"] for f in f2}
        self.assertIn("floating_short_island", subtypes)
        self.assertIn("micro_sliver", subtypes)
        self.assertIn("exact_duplicate", subtypes)
        self.assertIn("hairpin_spike", subtypes)

        z12_islands = [f for f in f2 if f["subtype"] == "floating_short_island" and f["zoom"] == 12]
        rcs = {f["root_cause"] for f in z12_islands}
        self.assertIn(qc.ROOT_CAUSE_GEN, rcs)
        self.assertIn(qc.ROOT_CAUSE_RAW, rcs)
        self.assertIn("12", rep["scorecard"]["floating_islands_breakdown"])

    # --- Detector 3: Collinear corridor gaps ("dashed lines") ---
    def test_detector_03_collinear_corridor_gaps(self):
        fc = _fc(
            # Generalization-bridged 30 m gap (high/critical severity)
            _feat([_pt(0, 0), _pt(150, 0)], minzoom=12, label_name="Dashed Gen"),
            _feat([_pt(150, 0), _pt(180, 0)], minzoom=15, label_name="Dashed Gen"),
            _feat([_pt(180, 0), _pt(350, 0)], minzoom=12, label_name="Dashed Gen"),
            # Raw GIS 25 m gap (unbridged even at z15)
            _feat([_pt(0, 400), _pt(150, 400)], minzoom=12, label_name="Dashed Raw"),
            _feat([_pt(175, 400), _pt(350, 400)], minzoom=12, label_name="Dashed Raw"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 15])
        gaps = [f for f in rep["findings"] if f["detector"] == "collinear_corridor_gaps"]
        gen_gaps = [f for f in gaps if f["root_cause"] == qc.ROOT_CAUSE_GEN and f["zoom"] == 12]
        raw_gaps = [f for f in gaps if f["root_cause"] == qc.ROOT_CAUSE_RAW and f["zoom"] == 15]
        self.assertEqual(len(gen_gaps), 1)
        self.assertEqual(gen_gaps[0]["severity"], "critical")
        self.assertEqual(len(raw_gaps), 1)

    # --- Detector 4: Cross-street side flips ---
    def test_detector_04_cross_street_side_flips(self):
        fc = _fc(
            # South sidewalk (y=0) stops at x=200; north sidewalk (y=18m) continues x=205..400
            # At z15, south sidewalk continues straight x=200..400 -> generalization_bug at z12!
            _feat([_pt(0, 0), _pt(200, 0)], minzoom=12, path_subtype="sidepath", label_name="Main St Sidepath"),
            _feat([_pt(200, 0), _pt(400, 0)], minzoom=15, path_subtype="sidepath", label_name="Main St Sidepath"),
            _feat([_pt(205, 18), _pt(400, 18)], minzoom=12, path_subtype="sidepath", label_name="Main St Sidepath"),
            # Pure raw side flip (no z15 continuation anywhere)
            _feat([_pt(0, 500), _pt(200, 500)], minzoom=12, path_subtype="sidepath", label_name="Raw Flip"),
            _feat([_pt(205, 520), _pt(400, 520)], minzoom=12, path_subtype="sidepath", label_name="Raw Flip"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 15])
        flips = [f for f in rep["findings"] if f["detector"] == "cross_street_side_flips"]
        gen_flips = [f for f in flips if f["root_cause"] == qc.ROOT_CAUSE_GEN and f["zoom"] == 12]
        raw_flips = [f for f in flips if f["root_cause"] == qc.ROOT_CAUSE_RAW and f["zoom"] == 15]
        self.assertEqual(len(gen_flips), 1)
        self.assertGreaterEqual(gen_flips[0]["metrics"]["lateral_shift_m"], 15.0)
        self.assertEqual(len(raw_flips), 1)

    # --- Detector 5: Parallel double/triple lines at overview zooms ---
    def test_detector_05_parallel_overview_lines(self):
        fc = _fc(
            _feat([_pt(0, 0), _pt(250, 0)], minzoom=12, route_category="lanes", path_subtype="", label_name="Arterial Lane"),
            _feat([_pt(0, 14), _pt(250, 14)], minzoom=12, route_category="paths", path_subtype="sidepath", label_name="North Sidewalk"),
            _feat([_pt(0, -14), _pt(250, -14)], minzoom=12, route_category="paths", path_subtype="sidepath", label_name="South Sidewalk"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 13, 15])
        par = [f for f in rep["findings"] if f["detector"] == "parallel_overview_lines" and f["zoom"] == 12]
        self.assertEqual(len(par), 1)
        self.assertEqual(par[0]["subtype"], "triple_plus_parallel")
        self.assertEqual(par[0]["metrics"]["parallel_count"], 3)
        self.assertEqual(par[0]["root_cause"], qc.ROOT_CAUSE_GEN)

    # --- Detector 6: Category / color flicker ("barber-pole corridors") ---
    def test_detector_06_category_color_flicker(self):
        fc = _fc(
            _feat([_pt(0, 0), _pt(150, 0)], minzoom=12, route_category="paths", path_subtype="paved", label_name="Flicker Trail"),
            _feat([_pt(150, 0), _pt(230, 0)], minzoom=12, route_category="paths", path_subtype="sidepath", label_name="Flicker Trail"),
            _feat([_pt(230, 0), _pt(310, 0)], minzoom=12, route_category="paths", path_subtype="soft", label_name="Flicker Trail"),
            _feat([_pt(310, 0), _pt(480, 0)], minzoom=12, route_category="paths", path_subtype="paved", label_name="Flicker Trail"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 15])
        flick = [f for f in rep["findings"] if f["detector"] == "category_color_flicker"]
        self.assertGreaterEqual(len(flick), 1)
        self.assertGreaterEqual(flick[0]["metrics"]["transitions"], 3)
        self.assertEqual(flick[0]["root_cause"], qc.ROOT_CAUSE_RAW)

    # --- Detector 7: Dangling spurs & T-junction undershoots ---
    def test_detector_07_dangling_spurs_and_undershoots(self):
        fc = _fc(
            # Main E-W corridor
            _feat([_pt(0, 0), _pt(300, 0)], minzoom=12, label_name="Main Spine"),
            # 20 m dead-end whisker sticking north at x=100
            _feat([_pt(100, 0), _pt(100, 20)], minzoom=12, path_subtype="sidepath", label_name=""),
            # T-junction undershoot: N-S path approaching from south stops 9 m short of Main Spine
            _feat([_pt(220, -150), _pt(220, -9)], minzoom=12, label_name="Approach Trail"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 15])
        f7 = [f for f in rep["findings"] if f["detector"] == "dangling_spurs_and_undershoots" and f["zoom"] == 12]
        subtypes = {f["subtype"] for f in f7}
        self.assertIn("dangling_spur", subtypes)
        self.assertIn("t_junction_undershoot", subtypes)

    # --- Detector 8: Jurisdiction seam anomalies ---
    def test_detector_08_jurisdiction_seam_anomalies(self):
        fc = _fc(
            # 8a: Seam gap (20 m) between boulder and boulder_county
            _feat([_pt(0, 0), _pt(150, 0)], minzoom=12, source_region="boulder", label_name="County Seam Trail"),
            _feat([_pt(170, 0), _pt(320, 0)], minzoom=12, source_region="boulder_county", label_name="County Seam Trail"),
            # 8b: Seam overlap (100 m parallel within 5 m) between broomfield and drcog
            _feat([_pt(0, 400), _pt(160, 400)], minzoom=12, source_region="broomfield", label_name="Overlap Seam"),
            _feat([_pt(0, 405), _pt(160, 405)], minzoom=12, source_region="drcog", label_name="Overlap Seam"),
            # 8c: Seam tier/category drop (paved T1 -> soft T4) touching at x=150
            _feat([_pt(0, 800), _pt(150, 800)], minzoom=12, bike_tier=1, route_category="paths", path_subtype="paved", source_region="boulder", label_name="Drop Seam"),
            _feat([_pt(150, 800), _pt(300, 800)], minzoom=12, bike_tier=4, route_category="paths", path_subtype="soft", source_region="drcog", label_name="Drop Seam"),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[13, 15])
        f8 = [f for f in rep["findings"] if f["detector"] == "jurisdiction_seam_anomalies"]
        subtypes = {f["subtype"] for f in f8}
        self.assertIn("seam_gap", subtypes)
        self.assertIn("seam_overlap", subtypes)
        self.assertIn("seam_tier_or_category_drop", subtypes)

    # --- Detector 9: Featured-route continuity & label hygiene ---
    def test_detector_09_featured_continuity_and_labels(self):
        fc = _fc(
            # Featured route broomfield_trail connected at z15, broken at z12
            _feat([_pt(0, 0), _pt(200, 0)], minzoom=10, bike_tier=1, featured_route="broomfield_trail", label_name="Broomfield Trail"),
            _feat([_pt(200, 0), _pt(240, 0)], minzoom=15, bike_tier=1, featured_route="broomfield_trail", label_name="Broomfield Trail"),
            _feat([_pt(240, 0), _pt(440, 0)], minzoom=10, bike_tier=1, featured_route="broomfield_trail", label_name="Broomfield Trail"),
            # Junk labels
            _feat([_pt(0, 300), _pt(150, 300)], minzoom=12, label_name="Not Applicable"),
            _feat([_pt(0, 400), _pt(150, 400)], minzoom=12, label_name="Unnamed Path"),
            _feat([_pt(0, 500), _pt(150, 500)], minzoom=12, featured_route="lake_link", label_name=""),
        )
        rep = qc.run_network_qc_audit(fc, zooms=[12, 15])
        f9 = [f for f in rep["findings"] if f["detector"] == "featured_continuity_and_labels"]
        feat_gaps = [f for f in f9 if f["subtype"] == "featured_route_gap"]
        junk_lbls = [f for f in f9 if f["subtype"] == "junk_label"]
        self.assertGreaterEqual(len(feat_gaps), 1)
        self.assertEqual(feat_gaps[0]["root_cause"], qc.ROOT_CAUSE_GEN)
        self.assertEqual(len(junk_lbls), 3)

    # --- Detector 10: Compiled PMTiles sanity check ---
    def test_detector_10_pmtiles_sanity(self):
        p0 = _pt(0, 0)
        p1 = _pt(200, 0)
        fc = _fc(
            _feat([p0, p1], minzoom=10, bike_tier=1, featured_route="boulder_creek", label_name="Boulder Creek Path"),
            _feat([_pt(0, 40), _pt(200, 40)], minzoom=10, bike_tier=1, featured_route="us36_bikeway", label_name="US 36 Bikeway"),
        )
        tx, ty = qc.lonlat_to_tile_xy(0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]), 12)
        # Put boulder_creek in the compiled tile, deliberately omit us36_bikeway -> tile_compile_drop!
        mvt_payload = _encode_mvt_tile(
            "bike_routes",
            [{"route_category": "paths", "featured_route": "boulder_creek", "bike_tier": 1}],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            pm_path = os.path.join(tmpdir, "test.pmtiles")
            _write_synthetic_pmtiles(pm_path, {(12, tx, ty): mvt_payload})
            rep = qc.run_network_qc_audit(fc, zooms=[12, 15], pmtiles_path=pm_path)
            f10 = [f for f in rep["findings"] if f["detector"] == "pmtiles_sanity"]
            drops = [f for f in f10 if f["subtype"] == "missing_featured_in_tile"]
            self.assertEqual(len(drops), 1)
            self.assertEqual(drops[0]["featured_route"], "us36_bikeway")
            self.assertEqual(drops[0]["root_cause"], qc.ROOT_CAUSE_TILE)

    # --- Phase B Detectors 11..15: Routing Graph & Display-vs-Router Alignment ---
    def test_phase_b_routing_detectors_11_to_15(self):
        G = nx.DiGraph()

        def add_node(nid, x_m, y_m):
            lon, lat = _pt(x_m, y_m)
            G.add_node(nid, lat=lat, lon=lon)

        def add_edge(u, v, *, bidir=True, length=100.0, etype="separated_path", mult=0.5, name="Good Path",
                     bikestress="Low", facility_type="None", offstreet_type="Multi-Use Path",
                     bicycles_allowed="Yes", grade_pct=0.0, is_major=False, tags=None):
            attrs = dict(
                length=length,
                type=etype,
                multiplier=mult,
                name=name,
                bikestress=bikestress,
                facility_type=facility_type,
                offstreet_type=offstreet_type,
                bicycles_allowed=bicycles_allowed,
                grade_pct=grade_pct,
                is_major=is_major,
                tags=tags or {"highway": "cycleway"},
            )
            G.add_edge(u, v, **attrs)
            if bidir:
                G.add_edge(v, u, **attrs)

        # Main bidirectional connected backbone
        add_node("m0", 0, 0)
        add_node("m1", 100, 0)
        add_node("m2", 200, 0)
        add_node("m3", 300, 0)
        add_edge("m0", "m1", name="Main Creek Path")
        add_edge("m1", "m2", name="Main Creek Path")
        add_edge("m2", "m3", name="Main Creek Path")

        # 11. Near-miss unlinked junction: dead-end approaches m1..m2 stopping 6 m south
        add_node("nm0", 150, -80)
        add_node("nm1", 150, -6)
        add_edge("nm0", "nm1", length=74.0, name="Unlinked Feeder")

        # 12a. Disconnected routing island (3 nodes far away)
        add_node("isl0", 800, 800)
        add_node("isl1", 860, 800)
        add_node("isl2", 920, 800)
        add_edge("isl0", "isl1", length=60.0, name="Island Path")
        add_edge("isl1", "isl2", length=60.0, name="Island Path")

        # 12b. One-way sink trap attached to m3
        add_node("ow1", 360, 0)
        add_node("ow2", 420, 0)
        add_edge("m3", "ow1", bidir=False, length=60.0, name="One-Way Trap", etype="residential", tags={"highway": "residential", "oneway": "yes"})
        add_edge("ow1", "ow2", bidir=False, length=60.0, name="One-Way Trap", etype="residential", tags={"highway": "residential", "oneway": "yes"})

        # 13. Illegal / dangerous edge leakage: routable motorway_link + steps
        add_node("ill1", 0, 100)
        add_edge("m0", "ill1", length=100.0, etype="busy_undesignated", mult=15.0, name="US 36 Ramp",
                 bikestress="High", offstreet_type="None", tags={"highway": "motorway_link"})
        add_node("stp1", 100, 100)
        add_edge("m1", "stp1", length=30.0, etype="sidewalk", mult=2.0, name="Park Stairs",
                 offstreet_type="None", tags={"highway": "steps"})

        # 14a. False grade-separation snap: tunnel (layer=-1) shares node m2 with primary arterial (layer=0)
        add_node("tun1", 200, -50)
        add_node("art1", 200, 50)
        add_edge("m2", "tun1", length=50.0, name="Creek Underpass", tags={"highway": "cycleway", "tunnel": "yes", "layer": "-1"})
        add_edge("m2", "art1", length=50.0, etype="busy_undesignated", mult=15.0, name="Broadway",
                 bikestress="High", offstreet_type="None", is_major=True, tags={"highway": "primary", "layer": "0"})

        # 14a-negative. Normal road bridge abutment (same arterial transitioning layer=0 -> layer=1) must NOT flag
        add_node("br0", 200, 120)
        add_node("br1", 200, 170)
        add_edge("art1", "br0", length=70.0, etype="busy_undesignated", mult=15.0, name="Broadway",
                 bikestress="High", offstreet_type="None", is_major=True, tags={"highway": "primary", "layer": "0"})
        add_edge("br0", "br1", length=50.0, etype="busy_undesignated", mult=15.0, name="Broadway",
                 bikestress="High", offstreet_type="None", is_major=True, tags={"highway": "primary", "bridge": "yes", "layer": "1"})

        # 14b. Elevation spike on creek multi-use path (18% grade over 40 m)
        add_node("el1", 300, 40)
        add_edge("m3", "el1", length=40.0, name="Creek Path Spike", grade_pct=18.5)

        # 15. Display-vs-router conflation miss: prominent display path at y=-400 with NO low-stress routing edges
        display_fc = _fc(
            _feat([_pt(0, -400), _pt(250, -400)], minzoom=12, bike_tier=2, route_category="paths", path_subtype="paved", label_name="Unconflated Greenway"),
        )

        rep = qc.run_network_qc_audit(display_fc, zooms=[12, 15], routing_graph=G)
        dets = {f["detector"] for f in rep["findings"] if f["phase"] == "routing"}
        for expected in qc.ALL_PHASE_B_DETECTORS:
            self.assertIn(expected, dets, f"Expected Phase B detector {expected} to fire")

        subtypes_12 = {f["subtype"] for f in rep["findings"] if f["detector"] == "disconnected_islands_and_oneway_traps"}
        self.assertIn("disconnected_routing_island", subtypes_12)
        self.assertIn("oneway_sink_trap", subtypes_12)

        subtypes_14 = [f["subtype"] for f in rep["findings"] if f["detector"] == "false_grade_separation_and_elevation_spikes"]
        self.assertEqual(subtypes_14.count("false_grade_separation_snap"), 1)
        self.assertIn("elevation_spike", subtypes_14)

    # --- Hotspot clustering, HTML gallery generation, and Baseline Ratchet ---
    def test_hotspot_clustering_html_and_regression_ratchet(self):
        clean_fc = _fc(
            _feat([_pt(0, 0), _pt(500, 0)], minzoom=12, bike_tier=1, featured_route="boulder_creek", label_name="Boulder Creek Path"),
        )
        broken_fc = _fc(
            _feat([_pt(0, 0), _pt(200, 0)], minzoom=12, bike_tier=1, featured_route="boulder_creek", label_name="Boulder Creek Path"),
            _feat([_pt(200, 0), _pt(240, 0)], minzoom=15, bike_tier=1, featured_route="boulder_creek", label_name="Boulder Creek Path"),
            _feat([_pt(240, 0), _pt(500, 0)], minzoom=12, bike_tier=1, featured_route="boulder_creek", label_name="Boulder Creek Path"),
        )
        base_rep = qc.run_network_qc_audit(clean_fc, zooms=[12, 13, 14, 15])
        cur_rep = qc.run_network_qc_audit(broken_fc, zooms=[12, 13, 14, 15], baseline_report=base_rep)

        self.assertFalse(cur_rep["baseline_comparison"]["passed"])
        self.assertGreater(len(cur_rep["baseline_comparison"]["regressions"]), 0)
        self.assertGreaterEqual(len(cur_rep["hotspots"]), 1)
        self.assertEqual(cur_rep["hotspots"][0]["rank"], 1)

        # Ratchet passes when comparing broken -> clean (improvements only)
        imp_rep = qc.run_network_qc_audit(clean_fc, zooms=[12, 13, 14, 15], baseline_report=cur_rep)
        self.assertTrue(imp_rep["baseline_comparison"]["passed"])
        self.assertGreater(len(imp_rep["baseline_comparison"]["improvements"]), 0)

        # HTML report renders cleanly with MapLibre styles, zoom toggles, and deep links
        html_doc = qc.generate_qc_html_report(cur_rep, api_base="http://localhost:8081")
        self.assertIn("/map-styles/dark.json", html_doc)
        self.assertIn("/map-styles/daylight.json", html_doc)
        self.assertIn("https://bike.lockdev.com", html_doc)
        self.assertIn("data-card-zoom", html_doc)
        self.assertIn("RATCHET REGRESSION", html_doc)

        # CLI --fail-on-regression returns exit code 1 on regression, 0 on pass
        with tempfile.TemporaryDirectory() as tmpdir:
            base_path = os.path.join(tmpdir, "base.json")
            gj_path = os.path.join(tmpdir, "broken.geojson")
            out_json = os.path.join(tmpdir, "out.json")
            out_html = os.path.join(tmpdir, "out.html")
            with open(base_path, "w", encoding="utf-8") as h:
                json.dump(base_rep, h)
            with open(gj_path, "w", encoding="utf-8") as h:
                json.dump(broken_fc, h)
            rc_fail = qc.main([
                "--geojson", gj_path,
                "--no-pmtiles",
                "--zooms", "12,13,14,15",
                "--baseline", base_path,
                "--fail-on-regression",
                "--json", out_json,
                "--html", out_html,
            ])
            self.assertEqual(rc_fail, 1)
            self.assertTrue(os.path.exists(out_json))
            self.assertTrue(os.path.exists(out_html))

            # Clean against broken baseline passes with exit code 0
            clean_gj = os.path.join(tmpdir, "clean.geojson")
            with open(clean_gj, "w", encoding="utf-8") as h:
                json.dump(clean_fc, h)
            rc_pass = qc.main([
                "--geojson", clean_gj,
                "--no-pmtiles",
                "--zooms", "12,13,14,15",
                "--baseline", out_json,
                "--fail-on-regression",
            ])
            self.assertEqual(rc_pass, 0)

    def test_review_hardening_edge_cases(self):
        # 1. Missing PMTiles archive emits critical tile_compile_drop and fails ratchet
        fc = _fc(_feat([_pt(0, 0), _pt(200, 0)], minzoom=12, label_name="Clean Trail"))
        rep_missing = qc.run_network_qc_audit(fc, zooms=[12, 15], pmtiles_path="/nonexistent/bike-routes.pmtiles")
        missing_f = [f for f in rep_missing["findings"] if f["subtype"] == "missing_pmtiles_archive"]
        self.assertEqual(len(missing_f), 1)
        self.assertEqual(missing_f[0]["root_cause"], qc.ROOT_CAUSE_TILE)

        # 2. Truncated MVT payload must raise ValueError instead of silently decoding
        valid_mvt = _encode_mvt_tile("bike_routes", [{"route_category": "paths", "featured_route": "boulder_creek"}])
        with self.assertRaises(ValueError):
            qc.decode_mvt_tile_summary(valid_mvt[:-4])

        # 3. Partial backbone drop in non-empty tile triggers partial_backbone_drop
        p0, p1 = _pt(0, 0), _pt(200, 0)
        tx, ty = qc.lonlat_to_tile_xy(0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]), 12)
        bb_feats = [
            _feat([_pt(0, i * 25), _pt(200, i * 25)], minzoom=12, bike_tier=2, label_name=f"Spine {i}")
            for i in range(4)
        ]
        empty_layer_mvt = _encode_mvt_tile("bike_routes", [])
        with tempfile.TemporaryDirectory() as tmpdir:
            pm_path = os.path.join(tmpdir, "partial.pmtiles")
            _write_synthetic_pmtiles(pm_path, {(12, tx, ty): empty_layer_mvt})
            rep_partial = qc.run_network_qc_audit(_fc(*bb_feats), zooms=[12, 15], pmtiles_path=pm_path)
            partial_f = [f for f in rep_partial["findings"] if f["subtype"] == "partial_backbone_drop"]
            self.assertEqual(len(partial_f), 1)
            self.assertEqual(partial_f[0]["root_cause"], qc.ROOT_CAUSE_TILE)

        # 4. Real 9 m raw GIS collinear gap must be tagged raw_gis_gap (not snapped at z15)
        fc_9m = _fc(
            _feat([_pt(0, 0), _pt(150, 0)], minzoom=12, label_name="9m Raw Gap"),
            _feat([_pt(159, 0), _pt(300, 0)], minzoom=12, label_name="9m Raw Gap"),
        )
        rep_9m = qc.run_network_qc_audit(fc_9m, zooms=[12, 15])
        gaps_9m = [f for f in rep_9m["findings"] if f["detector"] == "collinear_corridor_gaps" and f["zoom"] == 12]
        self.assertEqual(len(gaps_9m), 1)
        self.assertEqual(gaps_9m[0]["root_cause"], qc.ROOT_CAUSE_RAW)

        # 5. One-way disconnected island of 30 m keeps full 30 m length (>= 20 m threshold)
        G = nx.DiGraph()
        for nid, x, y in (("a", 0, 0), ("b", 100, 0), ("c", 200, 0), ("i1", 600, 600), ("i2", 630, 600)):
            lon, lat = _pt(x, y)
            G.add_node(nid, lat=lat, lon=lon)
        for u, v in (("a", "b"), ("b", "a"), ("b", "c"), ("c", "b")):
            G.add_edge(u, v, length=100.0, type="separated_path", multiplier=0.5, name="Main", tags={"highway": "cycleway"})
        G.add_edge("i1", "i2", length=30.0, type="residential", multiplier=0.7, name="OneWay Island", tags={"highway": "residential", "oneway": "yes"})
        rep_ow = qc.run_network_qc_audit(fc, zooms=[12, 15], routing_graph=G)
        islands = [f for f in rep_ow["findings"] if f["subtype"] == "disconnected_routing_island"]
        self.assertEqual(len(islands), 1)
        self.assertAlmostEqual(islands[0]["metrics"]["approx_length_m"], 30.0, places=1)

        # 6. Crafted --api-base with XSS/javascript scheme is sanitized to safe default origin
        html_xss = qc.generate_qc_html_report(rep_9m, api_base='javascript:alert(1)" onclick="x()')
        self.assertNotIn("javascript:alert", html_xss)
        self.assertIn("http://localhost:8081", html_xss)
        self.assertIn("escapeHtml(localUrl)", html_xss)

    def test_coverage_floor_and_spatial_churn_diff_guardrails(self):
        # Baseline has 1000 m visible at z12 (including a 500 m featured trail)
        base_fc = _fc(
            _feat([_pt(0, 0), _pt(500, 0)], minzoom=12, bike_tier=1, featured_route="boulder_creek", label_name="Boulder Creek Path"),
            _feat([_pt(0, 200), _pt(500, 200)], minzoom=12, bike_tier=2, label_name="Arterial Lane", route_category="lanes", path_subtype=""),
        )
        # Over-hidden candidate defers the 500 m arterial to z15 (50% visible_km drop at z12!)
        over_hidden_fc = _fc(
            _feat([_pt(0, 0), _pt(500, 0)], minzoom=12, bike_tier=1, featured_route="boulder_creek", label_name="Boulder Creek Path"),
            _feat([_pt(0, 200), _pt(500, 200)], minzoom=15, bike_tier=2, label_name="Arterial Lane", route_category="lanes", path_subtype=""),
        )
        base_rep = qc.run_network_qc_audit(base_fc, zooms=[12, 15])
        cov_rep = qc.run_network_qc_audit(
            over_hidden_fc,
            zooms=[12, 15],
            baseline_report=base_rep,
            max_coverage_drop_pct=2.0,
        )
        self.assertFalse(cov_rep["baseline_comparison"]["passed"])
        reg_metrics = {r["metric"] for r in cov_rep["baseline_comparison"]["regressions"]}
        self.assertIn("coverage.z12.visible_km", reg_metrics)
        self.assertIn("coverage.z12.tier12_km", reg_metrics)

        # Spatial churn diff matches persisted defects within 35 m and separates resolved vs introduced
        p_lat, p_lon = _pt(0, 0)[1], _pt(0, 0)[0]
        r_lat, r_lon = _pt(300, 0)[1], _pt(300, 0)[0]
        n_lat, n_lon = _pt(600, 0)[1], _pt(600, 0)[0]
        prev_f = [
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=p_lat, lon=p_lon, corridor_name="A", message="persisted"),
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=r_lat, lon=r_lon, corridor_name="B", message="resolved"),
        ]
        cur_f = [
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=p_lat, lon=p_lon, corridor_name="A", message="persisted"),
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=n_lat, lon=n_lon, corridor_name="C", message="introduced"),
        ]
        fdiff = qc.diff_findings(cur_f, prev_f, match_radius_m=35.0)
        self.assertEqual(fdiff["persisted_count"], 1)
        self.assertEqual(fdiff["resolved_summary"]["total"], 1)
        self.assertEqual(fdiff["introduced_summary"]["total"], 1)
        self.assertEqual(fdiff["top_introduced_generalization_bugs"][0]["corridor_name"], "C")

        # Ambiguous neighbor order-independence: prev at 0 m and 30 m; cur at 14 m and -30 m (radius=35 m)
        # Greedy nearest-neighbor would pair 14m->0m and leave -30m unmatched; bipartite matching pairs both!
        p0_lon, p0_lat = _pt(0, 0)
        p30_lon, p30_lat = _pt(30, 0)
        c14_lon, c14_lat = _pt(14, 0)
        cm30_lon, cm30_lat = _pt(-30, 0)
        prev_amb = [
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=p0_lat, lon=p0_lon, corridor_name="P0", message="p0"),
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=p30_lat, lon=p30_lon, corridor_name="P30", message="p30"),
        ]
        cur_amb = [
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=c14_lat, lon=c14_lon, corridor_name="C14", message="c14"),
            qc.make_finding(detector="zoom_component_splits", subtype="pop_in_cliff", phase="display", root_cause=qc.ROOT_CAUSE_GEN, severity="high", zoom=12, lat=cm30_lat, lon=cm30_lon, corridor_name="CM30", message="cm30"),
        ]
        fdiff_amb = qc.diff_findings(cur_amb, prev_amb, match_radius_m=35.0)
        self.assertEqual(fdiff_amb["persisted_count"], 2)
        self.assertEqual(fdiff_amb["resolved_summary"]["total"], 0)
        self.assertEqual(fdiff_amb["introduced_summary"]["total"], 0)

        # Legacy baseline lacking visibility_coverage emits an explicit warning
        legacy_base = json.loads(json.dumps(base_rep))
        legacy_base["scorecard"].pop("visibility_coverage", None)
        legacy_cmp = qc.compare_against_baseline(cov_rep, legacy_base)
        self.assertTrue(any("visibility_coverage" in w for w in legacy_cmp["warnings"]))


if __name__ == "__main__":
    unittest.main()
