import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import sync_gis_data
import sync_osm_data
from tools import data_bundle


def _make_tar_bytes(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as archive:
        for name, content in entries:
            if isinstance(content, tuple) and content[0] == "symlink":
                info = tarfile.TarInfo(name=name)
                info.type = tarfile.SYMTYPE
                info.linkname = content[1]
                archive.addfile(info)
            else:
                raw = content if isinstance(content, bytes) else content.encode("utf-8")
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                archive.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class DataBundleAndSlimmingTests(unittest.TestCase):
    def test_slim_boulder_dataset_strips_unused_properties_and_rounds_coords(self):
        raw_offstreet = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[-105.2701234567, 40.0151234567], [-105.2699876543, 40.0159876543]],
                    },
                    "properties": {
                        "FACILITYTYPE": "Multi-Use Path",
                        "BICYCLES": "Yes",
                        "EBIKE": "Yes",
                        "OBJECTID": 123,
                        "GLOBALID": "unused-guid",
                        "DETACHMAX": 99,
                    },
                }
            ],
        }
        slim = sync_gis_data.slim_boulder_dataset("boulder_bike_offstreet_data.json", raw_offstreet)
        feat = slim["features"][0]
        self.assertEqual(feat["geometry"]["coordinates"], [[-105.270123, 40.015123], [-105.269988, 40.015988]])
        self.assertEqual(
            feat["properties"],
            {
                "FACILITYTYPE": "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "SOURCE_REGION": "boulder",
                "SOURCE_PRIORITY": sync_gis_data.SOURCE_PRIORITY_CITY,
            },
        )

        raw_playground = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [-105.250123456, 40.010123456],
                            [-105.250223456, 40.010223456],
                            [-105.250123456, 40.010123456],
                        ]],
                    },
                    "properties": {
                        "OBJECTID": 7,
                        "PROPNAME": "North Boulder Park",
                        "NAME": "North Boulder Park Playground",
                        "PLAYTYPE": "Park Playground",
                        "SHAPE_AREA": 1234.56,
                    },
                }
            ],
        }
        slim_pg = sync_gis_data.slim_boulder_dataset("boulder_playground_data.json", raw_playground)
        pg_feat = slim_pg["features"][0]
        self.assertEqual(pg_feat["geometry"]["coordinates"][0][0], [-105.250123, 40.010123])
        self.assertNotIn("SHAPE_AREA", pg_feat["properties"])
        self.assertEqual(pg_feat["properties"]["PROPNAME"], "North Boulder Park")
        self.assertEqual(pg_feat["properties"]["SOURCE_REGION"], "boulder")

    def test_normalize_broomfield_trail_strips_raw_arcgis_properties(self):
        raw = {
            "geometry": {"type": "LineString", "coordinates": [[-105.051234567, 39.951234567], [-105.041234567, 39.961234567]]},
            "properties": {
                "OBJECTID": 42,
                "GlobalID": "{abc}",
                "GIS_ID": "TR-1",
                "STATUS": "EXISTING",
                "BAT_BIKE": "Yes",
                "TRAIL_TYPE": "Multi-Use Path",
                "BAT_SURTYPE": "Concrete",
                "SITE_NAME": "Big Dry Creek Trail",
            },
        }
        normalized = sync_gis_data.normalize_broomfield_trail(raw)
        self.assertIsNotNone(normalized)
        self.assertNotIn("OBJECTID", normalized["properties"])
        self.assertNotIn("GlobalID", normalized["properties"])
        self.assertNotIn("GIS_ID", normalized["properties"])
        self.assertEqual(normalized["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(normalized["properties"]["NAME"], "Big Dry Creek Trail")
        self.assertEqual(normalized["geometry"]["coordinates"][0], [-105.051235, 39.951235])

    def test_compact_osm_element_rounds_node_coords(self):
        node = sync_osm_data.compact_osm_element({
            "type": "node",
            "id": 123,
            "lat": 40.0151234567,
            "lon": -105.2709876543,
            "user": "ignored",
            "tags": {"highway": "crossing"},
        })
        self.assertEqual(
            node,
            {"type": "node", "id": 123, "lat": 40.015123, "lon": -105.270988, "tags": {"highway": "crossing"}},
        )

    def test_data_bundle_manifest_is_valid_and_complete(self):
        manifest = data_bundle.load_manifest(data_bundle.DEFAULT_MANIFEST_PATH)
        self.assertTrue(manifest["url"].startswith("https://github.com/"))
        self.assertEqual(len(manifest["sha256"]), 64)
        manifest_keys = set(manifest["files"].keys())
        self.assertTrue(set(data_bundle.BUNDLE_FILENAMES).issubset(manifest_keys))
        self.assertTrue(manifest_keys.issubset(set(data_bundle.ALL_BUNDLE_FILENAMES)))
        for filename, digest in manifest["files"].items():
            self.assertEqual(len(digest), 64, f"Bad SHA256 length for {filename}")

    def test_normalize_cotrex_trail_surface_and_bike_flags(self):
        paved = sync_gis_data.normalize_cotrex_trail({
            "id": 101,
            "geometry": {"type": "LineString", "coordinates": [[-105.25123456, 40.01123456], [-105.252, 40.012]]},
            "properties": {
                "name": "Boulder Creek Path",
                "surface": "paved",
                "bike": "yes",
                "manager": "City of Boulder",
                "plowed": "yes",
                "seasonalit": "year-round",
            },
        })
        self.assertIsNotNone(paved)
        self.assertEqual(paved["properties"]["FACILITYTYPE"], "Multi-Use Path")
        self.assertEqual(paved["properties"]["BICYCLES"], "Yes")
        self.assertEqual(paved["properties"]["SOURCE_PRIORITY"], sync_gis_data.SOURCE_PRIORITY_REGIONAL)
        self.assertEqual(paved["properties"]["MANAGER"], "City of Boulder")
        self.assertEqual(paved["properties"]["PLOWED"], "yes")
        self.assertEqual(paved["properties"]["SEASONALITY"], "year-round")

        prohibited = sync_gis_data.normalize_cotrex_trail({
            "id": 102,
            "geometry": {"type": "LineString", "coordinates": [[-105.28, 40.00], [-105.29, 40.00]]},
            "properties": {"name": "Royal Arch Trail", "surface": "dirt", "bike": "no", "manager": "OSMP"},
        })
        self.assertEqual(prohibited["properties"]["FACILITYTYPE"], "Soft Surface Trail")
        self.assertEqual(prohibited["properties"]["BICYCLES"], "No")

    def test_aggregate_drcog_bike_counts_and_corridors(self):
        raw_counts = [
            {
                "geometry": {"type": "Point", "coordinates": [-105.27, 40.015]},
                "properties": {
                    "COUNT_LOC_ID": "001",
                    "NAME": "Boulder Creek",
                    "COUNTY": "Boulder",
                    "COUNT_TYPE": "Bicycle",
                    "COUNT_TOTAL": 400,
                    "HOURS": 24,
                    "YEAR": "2022",
                },
            },
            {
                "geometry": {"type": "Point", "coordinates": [-105.27, 40.015]},
                "properties": {
                    "COUNT_LOC_ID": "001",
                    "NAME": "Boulder Creek",
                    "COUNTY": "Boulder",
                    "COUNT_TYPE": "Bicycle",
                    "COUNT_TOTAL": 600,
                    "HOURS": 24,
                    "YEAR": "2023",
                },
            },
            {
                "geometry": {"type": "Point", "coordinates": [-105.27, 40.015]},
                "properties": {
                    "COUNT_LOC_ID": "001",
                    "NAME": "Boulder Creek",
                    "COUNT_TYPE": "Pedestrian",
                    "COUNT_TOTAL": 9999,
                    "HOURS": 24,
                },
            },
        ]
        agg = sync_gis_data.aggregate_drcog_bike_counts(raw_counts)
        self.assertEqual(len(agg), 1)
        self.assertEqual(agg[0]["properties"]["MEDIAN_DAILY_BIKES"], 500.0)
        self.assertEqual(agg[0]["properties"]["MEAN_DAILY_BIKES"], 500.0)
        self.assertEqual(agg[0]["properties"]["SAMPLE_COUNT"], 2)
        self.assertEqual(agg[0]["properties"]["LATEST_YEAR"], 2023)

    def test_osm_bike_route_relation_propagation(self):
        elements = [
            {"type": "node", "id": 1, "lat": 40.01, "lon": -105.27},
            {"type": "node", "id": 2, "lat": 40.02, "lon": -105.27},
            {"type": "way", "id": 500, "nodes": [1, 2], "tags": {"highway": "cycleway", "name": "US 36 Path"}},
            {
                "type": "relation",
                "id": 99,
                "members": [{"type": "way", "ref": 500, "role": ""}],
                "tags": {"type": "route", "route": "bicycle", "network": "rcn", "name": "US 36 Bikeway", "ref": "B36"},
            },
        ]
        merged = sync_osm_data.merge_and_dedupe_elements([elements])
        ways = [el for el in merged if el["type"] == "way"]
        self.assertEqual(len(ways), 1)
        self.assertEqual(ways[0]["tags"]["bike_route_network"], "rcn")
        self.assertEqual(ways[0]["tags"]["bike_route_name"], "US 36 Bikeway")
        self.assertEqual(ways[0]["tags"]["bike_route_ref"], "B36")

    def test_elevation_grid_round_trip_and_grade_smoothing(self):
        from array import array
        from elevation_grid import (
            ElevationGrid,
            compute_grade_modifier,
            compute_smoothed_edge_grade,
            quantize_elevation_m,
        )

        # 2x2 grid: SW=1600m, SE=1620m, NW=1640m, NE=1660m
        q = array("H", [
            quantize_elevation_m(1600.0),
            quantize_elevation_m(1620.0),
            quantize_elevation_m(1640.0),
            quantize_elevation_m(1660.0),
        ])
        grid = ElevationGrid(2, 2, 40.0, -105.3, 0.01, 0.01, 1000.0, 0.1, q)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "test_elev.bin")
            grid.save(path)
            loaded = ElevationGrid.load(path)
            self.assertIsNotNone(loaded)
            self.assertAlmostEqual(loaded.sample(40.005, -105.295), 1630.0, places=2)
            self.assertIsNone(loaded.sample(39.0, -105.0))

        # Short edge (<15m) should smooth grade over 15m run
        grade_short, gain_short = compute_smoothed_edge_grade(1600.0, 1601.5, 5.0)
        self.assertAlmostEqual(grade_short, 10.0, places=2)
        self.assertAlmostEqual(gain_short, 1.5, places=2)
        # Flat/downhill has 1.0 modifier; steep uphill >6% has penalty
        self.assertEqual(compute_grade_modifier(2.5, 1.0), 1.0)
        self.assertEqual(compute_grade_modifier(-5.0, 1.0), 1.0)
        self.assertGreater(compute_grade_modifier(7.5, 1.0), 1.5)

    def test_extract_and_verify_tar_round_trip_and_security_rejections(self):
        sample_a = b'{"elements":[]}'
        sample_b = b'{"type":"FeatureCollection","features":[]}'
        expected = {
            "a.json": hashlib.sha256(sample_a).hexdigest(),
            "b.json": hashlib.sha256(sample_b).hexdigest(),
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            # Valid extraction
            tar_path = os.path.join(tmpdir, "valid.tar")
            with open(tar_path, "wb") as f:
                f.write(_make_tar_bytes([("a.json", sample_a), ("b.json", sample_b)]))
            dest = os.path.join(tmpdir, "out")
            data_bundle.extract_and_verify_tar(tar_path, dest, expected)
            ok, mismatches = data_bundle.verify_directory(dest, {"files": expected})
            self.assertTrue(ok)
            self.assertEqual(mismatches, [])

            # Tampered content rejected
            bad_hash_tar = os.path.join(tmpdir, "tampered.tar")
            with open(bad_hash_tar, "wb") as f:
                f.write(_make_tar_bytes([("a.json", b'{"tampered":true}'), ("b.json", sample_b)]))
            with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
                data_bundle.extract_and_verify_tar(bad_hash_tar, os.path.join(tmpdir, "out_tampered"), expected)

            # Traversal path rejected
            traversal_tar = os.path.join(tmpdir, "traversal.tar")
            with open(traversal_tar, "wb") as f:
                f.write(_make_tar_bytes([("../a.json", sample_a), ("b.json", sample_b)]))
            with self.assertRaisesRegex(ValueError, "traversal"):
                data_bundle.extract_and_verify_tar(traversal_tar, os.path.join(tmpdir, "out_trav"), expected)

            # Symlink rejected
            symlink_tar = os.path.join(tmpdir, "symlink.tar")
            with open(symlink_tar, "wb") as f:
                f.write(_make_tar_bytes([("a.json", ("symlink", "/etc/passwd")), ("b.json", sample_b)]))
            with self.assertRaisesRegex(ValueError, "non-regular"):
                data_bundle.extract_and_verify_tar(symlink_tar, os.path.join(tmpdir, "out_sym"), expected)

            # Missing expected file rejected
            missing_tar = os.path.join(tmpdir, "missing.tar")
            with open(missing_tar, "wb") as f:
                f.write(_make_tar_bytes([("a.json", sample_a)]))
            with self.assertRaisesRegex(ValueError, "missing expected files"):
                data_bundle.extract_and_verify_tar(missing_tar, os.path.join(tmpdir, "out_miss"), expected)

    def test_fetch_skips_download_when_local_files_already_match(self):
        sample = b'{"ok":true}'
        expected_sha = hashlib.sha256(sample).hexdigest()
        with tempfile.TemporaryDirectory() as tmpdir:
            data_path = os.path.join(tmpdir, "a.json")
            with open(data_path, "wb") as f:
                f.write(sample)
            manifest_path = os.path.join(tmpdir, "data_bundle.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-test",
                    "asset": "front-range-data-test.tar.zst",
                    "url": "https://example.com/front-range-data-test.tar.zst",
                    "sha256": "0" * 64,
                    "files": {"a.json": expected_sha},
                }, f)

            with patch.object(data_bundle, "download_file", side_effect=AssertionError("should not download")):
                rc = data_bundle.main(["fetch", "--manifest", manifest_path, "--dest", tmpdir])
            self.assertEqual(rc, 0)

    def test_pack_tiles_updates_pmtiles_override_preserving_base_bundle(self):
        gis_bytes = b'{"elements":[]}'
        old_pmtiles = b"PMTiles\x03old-tiles"
        new_pmtiles = b"PMTiles\x03new-standalone-tiles-v4"
        gis_sha = hashlib.sha256(gis_bytes).hexdigest()
        old_sha = hashlib.sha256(old_pmtiles).hexdigest()
        new_sha = hashlib.sha256(new_pmtiles).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            src_dir = os.path.join(tmpdir, "backend")
            os.makedirs(src_dir)
            with open(os.path.join(src_dir, "bike-routes.pmtiles"), "wb") as f:
                f.write(new_pmtiles)

            manifest_path = os.path.join(src_dir, "data_bundle.json")
            base_manifest = {
                "version": "2026-12-28-v3",
                "tag": "front-range-data-2026-12-28-v3",
                "asset": "front-range-data-2026-12-28-v3.tar.zst",
                "url": "https://github.com/MikeLockz/colorado-bike-map/releases/download/front-range-data-2026-12-28-v3/front-range-data-2026-12-28-v3.tar.zst",
                "sha256": "a" * 64,
                "compressed_bytes": 12345,
                "uncompressed_bytes": 67890,
                "files": {
                    "a.json": gis_sha,
                    "bike-routes.pmtiles": old_sha,
                },
            }
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(base_manifest, f)

            out_asset = os.path.join(tmpdir, "custom-bike-tiles-v4.pmtiles")
            rc = data_bundle.main([
                "pack-tiles",
                "--source-dir", src_dir,
                "--manifest", manifest_path,
                "--version", "2026-12-28-v4",
                "--output", out_asset,
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.isfile(out_asset))
            with open(out_asset, "rb") as f:
                self.assertEqual(f.read(), new_pmtiles)
            with open(f"{out_asset}.sha256", "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), f"{new_sha}  custom-bike-tiles-v4.pmtiles")

            updated = data_bundle.load_manifest(manifest_path)
            # Base bundle metadata and non-pmtiles file hashes remain intact.
            self.assertEqual(updated["tag"], base_manifest["tag"])
            self.assertEqual(updated["asset"], base_manifest["asset"])
            self.assertEqual(updated["url"], base_manifest["url"])
            self.assertEqual(updated["sha256"], base_manifest["sha256"])
            self.assertEqual(updated["files"]["a.json"], gis_sha)
            # Both files["bike-routes.pmtiles"] and pmtiles block reflect new asset.
            self.assertEqual(updated["files"]["bike-routes.pmtiles"], new_sha)
            self.assertEqual(updated["pmtiles"]["tag"], "bike-tiles-2026-12-28-v4")
            self.assertEqual(updated["pmtiles"]["asset"], "custom-bike-tiles-v4.pmtiles")
            self.assertEqual(
                updated["pmtiles"]["url"],
                "https://github.com/MikeLockz/colorado-bike-map/releases/download/bike-tiles-2026-12-28-v4/custom-bike-tiles-v4.pmtiles",
            )
            self.assertEqual(updated["pmtiles"]["sha256"], new_sha)
            self.assertEqual(updated["pmtiles"]["bytes"], len(new_pmtiles))

    def test_fetch_with_pmtiles_override_extracts_base_and_downloads_standalone_pmtiles(self):
        gis_bytes = b'{"elements":[{"id":1}]}'
        old_pmtiles = b"PMTiles\x03stale-in-base-tar"
        new_pmtiles = b"PMTiles\x03fresh-standalone"
        gis_sha = hashlib.sha256(gis_bytes).hexdigest()
        new_sha = hashlib.sha256(new_pmtiles).hexdigest()

        tar_bytes = _make_tar_bytes([
            ("a.json", gis_bytes),
            ("bike-routes.pmtiles", old_pmtiles),
        ])
        fake_zst_bytes = b"FAKEZST:" + tar_bytes
        zst_sha = hashlib.sha256(fake_zst_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            manifest_path = os.path.join(tmpdir, "data_bundle.json")
            dest_dir = os.path.join(tmpdir, "dest")
            base_url = "https://example.com/base.tar.zst"
            pmtiles_url = "https://example.com/bike-tiles-v4.pmtiles"
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-base",
                    "asset": "base.tar.zst",
                    "url": base_url,
                    "sha256": zst_sha,
                    "files": {
                        "a.json": gis_sha,
                        "bike-routes.pmtiles": new_sha,
                    },
                    "pmtiles": {
                        "tag": "bike-tiles-v4",
                        "asset": "bike-tiles-v4.pmtiles",
                        "url": pmtiles_url,
                        "sha256": new_sha,
                        "bytes": len(new_pmtiles),
                    },
                }, f)

            downloads = []

            def fake_download(url, dest_path, timeout=180):
                downloads.append(url)
                payload = fake_zst_bytes if url == base_url else new_pmtiles
                with open(dest_path, "wb") as out:
                    out.write(payload)

            def fake_decompress(zst_path, tar_path):
                with open(zst_path, "rb") as src:
                    raw = src.read()
                self.assertTrue(raw.startswith(b"FAKEZST:"))
                with open(tar_path, "wb") as out:
                    out.write(raw[len(b"FAKEZST:"):])

            with patch.object(data_bundle, "download_file", side_effect=fake_download), \
                 patch.object(data_bundle, "_decompress_zst_to_tar", side_effect=fake_decompress):
                rc = data_bundle.main(["fetch", "--manifest", manifest_path, "--dest", dest_dir])

            self.assertEqual(rc, 0)
            self.assertEqual(downloads, [base_url, pmtiles_url])
            with open(os.path.join(dest_dir, "a.json"), "rb") as f:
                self.assertEqual(f.read(), gis_bytes)
            with open(os.path.join(dest_dir, "bike-routes.pmtiles"), "rb") as f:
                self.assertEqual(f.read(), new_pmtiles)

    def test_fetch_with_pmtiles_override_skips_base_archive_when_gis_files_already_match(self):
        gis_bytes = b'{"elements":[{"id":2}]}'
        old_pmtiles = b"PMTiles\x03old-local"
        new_pmtiles = b"PMTiles\x03fresh-standalone-only"
        gis_sha = hashlib.sha256(gis_bytes).hexdigest()
        new_sha = hashlib.sha256(new_pmtiles).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            dest_dir = os.path.join(tmpdir, "dest")
            os.makedirs(dest_dir)
            with open(os.path.join(dest_dir, "a.json"), "wb") as f:
                f.write(gis_bytes)
            with open(os.path.join(dest_dir, "bike-routes.pmtiles"), "wb") as f:
                f.write(old_pmtiles)

            manifest_path = os.path.join(tmpdir, "data_bundle.json")
            base_url = "https://example.com/base-should-not-download.tar.zst"
            pmtiles_url = "https://example.com/bike-tiles-v5.pmtiles"
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-base",
                    "asset": "base.tar.zst",
                    "url": base_url,
                    "sha256": "b" * 64,
                    "files": {
                        "a.json": gis_sha,
                        "bike-routes.pmtiles": new_sha,
                    },
                    "pmtiles": {
                        "tag": "bike-tiles-v5",
                        "asset": "bike-tiles-v5.pmtiles",
                        "url": pmtiles_url,
                        "sha256": new_sha,
                        "bytes": len(new_pmtiles),
                    },
                }, f)

            downloads = []

            def fake_download(url, dest_path, timeout=180):
                downloads.append(url)
                if url == base_url:
                    raise AssertionError("Base .tar.zst should not be downloaded when GIS files already match")
                with open(dest_path, "wb") as out:
                    out.write(new_pmtiles)

            with patch.object(data_bundle, "download_file", side_effect=fake_download):
                rc = data_bundle.main(["fetch", "--manifest", manifest_path, "--dest", dest_dir])

            self.assertEqual(rc, 0)
            self.assertEqual(downloads, [pmtiles_url])
            with open(os.path.join(dest_dir, "bike-routes.pmtiles"), "rb") as f:
                self.assertEqual(f.read(), new_pmtiles)

    def test_fetch_with_pmtiles_override_rejects_tampered_pmtiles_sha256(self):
        gis_bytes = b'{"elements":[]}'
        expected_pmtiles = b"PMTiles\x03expected"
        gis_sha = hashlib.sha256(gis_bytes).hexdigest()
        expected_sha = hashlib.sha256(expected_pmtiles).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            dest_dir = os.path.join(tmpdir, "dest")
            os.makedirs(dest_dir)
            with open(os.path.join(dest_dir, "a.json"), "wb") as f:
                f.write(gis_bytes)

            manifest_path = os.path.join(tmpdir, "data_bundle.json")
            pmtiles_url = "https://example.com/bike-tiles-tampered.pmtiles"
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-base",
                    "asset": "base.tar.zst",
                    "url": "https://example.com/base.tar.zst",
                    "sha256": "c" * 64,
                    "files": {
                        "a.json": gis_sha,
                        "bike-routes.pmtiles": expected_sha,
                    },
                    "pmtiles": {
                        "tag": "bike-tiles-tampered",
                        "asset": "bike-tiles-tampered.pmtiles",
                        "url": pmtiles_url,
                        "sha256": expected_sha,
                        "bytes": len(expected_pmtiles),
                    },
                }, f)

            def fake_download(url, dest_path, timeout=180):
                with open(dest_path, "wb") as out:
                    out.write(b"PMTiles\x03TAMPERED-BYTES")

            with patch.object(data_bundle, "download_file", side_effect=fake_download):
                with self.assertRaisesRegex(ValueError, "PMTiles SHA256 mismatch"):
                    data_bundle.main(["fetch", "--manifest", manifest_path, "--dest", dest_dir])
            self.assertFalse(os.path.exists(os.path.join(dest_dir, "bike-routes.pmtiles")))

    def test_load_manifest_rejects_mismatched_pmtiles_override_sha256(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            manifest_path = os.path.join(tmpdir, "bad_manifest.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-base",
                    "asset": "base.tar.zst",
                    "url": "https://example.com/base.tar.zst",
                    "sha256": "d" * 64,
                    "files": {"bike-routes.pmtiles": "1" * 64},
                    "pmtiles": {
                        "tag": "bike-tiles-v1",
                        "asset": "bike-tiles-v1.pmtiles",
                        "url": "https://example.com/bike-tiles-v1.pmtiles",
                        "sha256": "2" * 64,
                        "bytes": 128,
                    },
                }, f)
            with self.assertRaisesRegex(ValueError, "does not match"):
                data_bundle.load_manifest(manifest_path)

    def test_pack_tiles_and_fetch_road_pavement_override(self):
        gis_bytes = b'{"elements":[]}'
        bike_bytes = b"PMTiles\x03bike-v1"
        pave_bytes = b"PMTiles\x03pavement-v2"
        gis_sha = hashlib.sha256(gis_bytes).hexdigest()
        bike_sha = hashlib.sha256(bike_bytes).hexdigest()
        pave_sha = hashlib.sha256(pave_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            src_dir = os.path.join(tmpdir, "src")
            dest_dir = os.path.join(tmpdir, "dest")
            os.makedirs(src_dir)
            os.makedirs(dest_dir)
            with open(os.path.join(src_dir, "road-pavement.pmtiles"), "wb") as f:
                f.write(pave_bytes)
            with open(os.path.join(dest_dir, "a.json"), "wb") as f:
                f.write(gis_bytes)
            with open(os.path.join(dest_dir, "bike-routes.pmtiles"), "wb") as f:
                f.write(bike_bytes)

            manifest_path = os.path.join(tmpdir, "data_bundle.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-base",
                    "asset": "base.tar.zst",
                    "url": "https://example.com/base.tar.zst",
                    "sha256": "e" * 64,
                    "files": {
                        "a.json": gis_sha,
                        "bike-routes.pmtiles": bike_sha,
                    },
                }, f)

            out_pave = os.path.join(tmpdir, "pavement-tiles-v2.pmtiles")
            rc = data_bundle.main([
                "pack-tiles",
                "--target", "road-pavement",
                "--source-dir", src_dir,
                "--manifest", manifest_path,
                "--output", out_pave,
                "--version", "2026-12-30-v1",
            ])
            self.assertEqual(rc, 0)
            updated = data_bundle.load_manifest(manifest_path)
            self.assertEqual(updated["files"]["road-pavement.pmtiles"], pave_sha)
            self.assertEqual(updated["road_pavement_pmtiles"]["tag"], "pavement-tiles-2026-12-30-v1")

            rc_fetch = data_bundle.main([
                "fetch",
                "--manifest", manifest_path,
                "--dest", dest_dir,
                "--local-pavement-pmtiles", out_pave,
            ])
            self.assertEqual(rc_fetch, 0)
            with open(os.path.join(dest_dir, "road-pavement.pmtiles"), "rb") as f:
                self.assertEqual(f.read(), pave_bytes)

    def test_pack_tiles_basemap_stays_outside_files_and_fetches_opt_in_only(self):
        gis_bytes = b'{"elements":[]}'
        bike_bytes = b"PMTiles\x03bike-v1"
        basemap_bytes = b"PMTiles\x03colorado-basemap-v1"
        gis_sha = hashlib.sha256(gis_bytes).hexdigest()
        bike_sha = hashlib.sha256(bike_bytes).hexdigest()
        basemap_sha = hashlib.sha256(basemap_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmpdir:
            src_dir = os.path.join(tmpdir, "src")
            dest_dir = os.path.join(tmpdir, "dest")
            os.makedirs(src_dir)
            os.makedirs(dest_dir)
            with open(os.path.join(src_dir, "basemap.pmtiles"), "wb") as f:
                f.write(basemap_bytes)
            with open(os.path.join(dest_dir, "a.json"), "wb") as f:
                f.write(gis_bytes)
            with open(os.path.join(dest_dir, "bike-routes.pmtiles"), "wb") as f:
                f.write(bike_bytes)

            manifest_path = os.path.join(tmpdir, "data_bundle.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump({
                    "tag": "front-range-data-base",
                    "asset": "base.tar.zst",
                    "url": "https://example.com/base.tar.zst",
                    "sha256": "e" * 64,
                    "files": {
                        "a.json": gis_sha,
                        "bike-routes.pmtiles": bike_sha,
                    },
                }, f)

            out_bm = os.path.join(tmpdir, "basemap-tiles-2026-12-30-v1.pmtiles")
            rc = data_bundle.main([
                "pack-tiles",
                "--target", "basemap",
                "--source-dir", src_dir,
                "--manifest", manifest_path,
                "--output", out_bm,
                "--version", "2026-12-30-v1",
            ])
            self.assertEqual(rc, 0)
            updated = data_bundle.load_manifest(manifest_path)
            # Basemap must stay outside manifest["files"] so Docker builds never download it.
            self.assertNotIn("basemap.pmtiles", updated["files"])
            self.assertEqual(updated["basemap_pmtiles"]["tag"], "basemap-tiles-2026-12-30-v1")
            self.assertEqual(updated["basemap_pmtiles"]["sha256"], basemap_sha)
            self.assertEqual(updated["basemap_pmtiles"]["version"], f"bm-{basemap_sha[:10]}")

            # Default fetch must NOT download basemap.pmtiles.
            with patch.object(data_bundle, "download_file", side_effect=AssertionError("should not download basemap")):
                rc_default = data_bundle.main(["fetch", "--manifest", manifest_path, "--dest", dest_dir])
            self.assertEqual(rc_default, 0)
            self.assertFalse(os.path.exists(os.path.join(dest_dir, "basemap.pmtiles")))

            # Opt-in --include-basemap fetches & verifies basemap.pmtiles.
            rc_optin = data_bundle.main([
                "fetch",
                "--manifest", manifest_path,
                "--dest", dest_dir,
                "--local-basemap-pmtiles", out_bm,
            ])
            self.assertEqual(rc_optin, 0)
            with open(os.path.join(dest_dir, "basemap.pmtiles"), "rb") as f:
                self.assertEqual(f.read(), basemap_bytes)

            # load_manifest rejects manifests that put basemap.pmtiles inside files.
            bad_manifest = dict(updated)
            bad_manifest["files"] = {**updated["files"], "basemap.pmtiles": basemap_sha}
            bad_path = os.path.join(tmpdir, "bad.json")
            with open(bad_path, "w", encoding="utf-8") as f:
                json.dump(bad_manifest, f)
            with self.assertRaisesRegex(ValueError, "must not include 'basemap.pmtiles'"):
                data_bundle.load_manifest(bad_path)

    def test_clip_unified_pbf_runs_osmium_extract_and_tags_filter(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            src_pbf = os.path.join(tmpdir, "colorado-latest.osm.pbf")
            out_pbf = os.path.join(tmpdir, "front_range.osm.pbf")
            with open(src_pbf, "wb") as f:
                f.write(b"fake-colorado-pbf")

            calls = []

            def fake_run_osmium(args, mount_dirs):
                calls.append(list(args))
                out_idx = args.index("-o") + 1
                with open(args[out_idx], "wb") as handle:
                    handle.write(b"filtered-pbf-bytes")

            with patch.object(sync_osm_data, "_run_osmium", side_effect=fake_run_osmium):
                result = sync_osm_data.clip_unified_pbf(
                    src_pbf, bbox=(39.65, -105.30, 40.105, -104.88), out_path=out_pbf
                )

            self.assertEqual(result, out_pbf)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], "extract")
            self.assertIn("-105.3,39.65,-104.88,40.105", calls[0])
            self.assertIn("--strategy=complete_ways", calls[0])
            self.assertEqual(calls[1][0], "tags-filter")
            self.assertIn("w/highway", calls[1])
            self.assertIn("r/route=bicycle", calls[1])
            with open(out_pbf, "rb") as f:
                self.assertEqual(f.read(), b"filtered-pbf-bytes")
            self.assertIn("front_range.osm.pbf", data_bundle.BUNDLE_FILENAMES)


if __name__ == "__main__":
    unittest.main()
