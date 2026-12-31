import gzip
import json
import os
import struct
import tempfile
import unittest
from unittest.mock import patch

import app as router
import build_tiles
import map_tiles
import tile_generalization
from pmtiles_reader import (
    COMPRESSION_GZIP,
    COMPRESSION_NONE,
    PMTILES_MAGIC,
    PMTILES_SPEC_VERSION,
    TILE_TYPE_MVT,
    PMTilesReader,
    zxy_to_tileid,
)


def _encode_varint(value):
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


def _encode_directory(entries):
    """Encode list of (tile_id, offset, length, run_length) in PMTiles v3 directory format."""
    buf = bytearray()
    buf.extend(_encode_varint(len(entries)))
    last_id = 0
    for tile_id, _, _, _ in entries:
        buf.extend(_encode_varint(tile_id - last_id))
        last_id = tile_id
    for _, _, _, run_length in entries:
        buf.extend(_encode_varint(run_length))
    for _, _, length, _ in entries:
        buf.extend(_encode_varint(length))
    for idx, (_, offset, _, _) in enumerate(entries):
        if idx > 0 and offset == entries[idx - 1][1] + entries[idx - 1][2]:
            buf.extend(_encode_varint(0))
        else:
            buf.extend(_encode_varint(offset + 1))
    return bytes(buf)


def _write_synthetic_pmtiles(path, tiles_by_zxy, use_leaf=False, tile_compression=COMPRESSION_GZIP):
    """Write a valid minimal PMTiles v3 archive for unit tests."""
    sorted_items = sorted(
        ((zxy_to_tileid(z, x, y), payload) for (z, x, y), payload in tiles_by_zxy.items()),
        key=lambda item: item[0],
    )
    tile_data = bytearray()
    leaf_entries = []
    for tile_id, raw_payload in sorted_items:
        encoded_payload = (
            gzip.compress(raw_payload) if tile_compression == COMPRESSION_GZIP else raw_payload
        )
        offset = len(tile_data)
        tile_data.extend(encoded_payload)
        leaf_entries.append((tile_id, offset, len(encoded_payload), 1))

    metadata_bytes = gzip.compress(
        json.dumps(
            {
                "name": "Test Bike Routes",
                "vector_layers": [
                    {
                        "id": "bike_routes",
                        "minzoom": 8,
                        "maxzoom": 14,
                        "fields": {
                            "route_category": "String",
                            "FACILITYTYPE": "String",
                            "name": "String",
                        },
                    }
                ],
            }
        ).encode("utf-8")
    )

    if use_leaf and leaf_entries:
        leaf_dir_bytes = gzip.compress(_encode_directory(leaf_entries))
        root_dir_bytes = gzip.compress(
            _encode_directory([(leaf_entries[0][0], 0, len(leaf_dir_bytes), 0)])
        )
    else:
        leaf_dir_bytes = b""
        root_dir_bytes = gzip.compress(_encode_directory(leaf_entries))

    root_dir_offset = 127
    metadata_offset = root_dir_offset + len(root_dir_bytes)
    leaf_dirs_offset = metadata_offset + len(metadata_bytes)
    tile_data_offset = leaf_dirs_offset + len(leaf_dir_bytes)

    header = bytearray()
    header.extend(PMTILES_MAGIC)
    header.append(PMTILES_SPEC_VERSION)
    header.extend(
        struct.pack(
            "<11Q6B4iB2i",
            root_dir_offset,
            len(root_dir_bytes),
            metadata_offset,
            len(metadata_bytes),
            leaf_dirs_offset,
            len(leaf_dir_bytes),
            tile_data_offset,
            len(tile_data),
            len(leaf_entries),
            len(leaf_entries),
            len(leaf_entries),
            1,  # clustered
            COMPRESSION_GZIP,
            tile_compression,
            TILE_TYPE_MVT,
            8,  # min_zoom
            14,  # max_zoom
            int(-105.30 * 1e7),
            int(39.85 * 1e7),
            int(-104.98 * 1e7),
            int(40.105 * 1e7),
            12,
            int(-105.16 * 1e7),
            int(39.98 * 1e7),
        )
    )
    assert len(header) == 127

    with open(path, "wb") as handle:
        handle.write(header)
        handle.write(root_dir_bytes)
        handle.write(metadata_bytes)
        handle.write(leaf_dir_bytes)
        handle.write(tile_data)


class PMTilesReaderTests(unittest.TestCase):
    def test_hilbert_zxy_to_tileid_reference_values(self):
        self.assertEqual(zxy_to_tileid(0, 0, 0), 0)
        self.assertEqual(zxy_to_tileid(1, 0, 0), 1)
        self.assertEqual(zxy_to_tileid(1, 0, 1), 2)
        self.assertEqual(zxy_to_tileid(1, 1, 1), 3)
        self.assertEqual(zxy_to_tileid(1, 1, 0), 4)
        self.assertEqual(zxy_to_tileid(2, 0, 0), 5)
        with self.assertRaises(ValueError):
            zxy_to_tileid(1, 2, 0)
        with self.assertRaises(ValueError):
            zxy_to_tileid(-1, 0, 0)

    def test_read_synthetic_root_and_leaf_directories(self):
        sample_tiles = {
            (8, 53, 97): b"fake-mvt-z8-boulder",
            (12, 850, 1551): b"fake-mvt-z12-boulder",
            (14, 3401, 6200): b"fake-mvt-z14-boulder",
        }
        for use_leaf in (False, True):
            for compression in (COMPRESSION_GZIP, COMPRESSION_NONE):
                with tempfile.TemporaryDirectory() as tmpdir:
                    pm_path = os.path.join(tmpdir, "test.pmtiles")
                    _write_synthetic_pmtiles(
                        pm_path, sample_tiles, use_leaf=use_leaf, tile_compression=compression
                    )
                    with PMTilesReader(pm_path) as reader:
                        self.assertEqual(reader.header.spec_version, 3)
                        self.assertEqual(reader.header.min_zoom, 8)
                        self.assertEqual(reader.header.max_zoom, 14)
                        self.assertEqual(reader.metadata["name"], "Test Bike Routes")
                        for (z, x, y), expected in sample_tiles.items():
                            gz = reader.get_tile_gzipped(z, x, y)
                            self.assertIsNotNone(gz)
                            self.assertEqual(gzip.decompress(gz), expected)
                        self.assertIsNone(reader.get_tile_gzipped(14, 0, 0))


class MapTilesEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = router.app.test_client()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.pmtiles_path = os.path.join(self._tmpdir.name, "bike-routes.pmtiles")
        _write_synthetic_pmtiles(
            self.pmtiles_path,
            {
                (12, 850, 1551): b"mvt-boulder-payload",
                (14, 3401, 6200): b"mvt-boulder-z14-payload",
            },
        )
        self._orig_store = map_tiles._default_tile_store
        self._orig_basemap_store = map_tiles._default_basemap_tile_store
        map_tiles.set_tile_store_path(self.pmtiles_path)
        map_tiles.set_basemap_tile_store_path(os.path.join(self._tmpdir.name, "missing-basemap.pmtiles"))
        _, self.version = map_tiles.get_tile_store().get_reader_and_version()
        self.assertTrue(self.version.startswith("br-"))

    def tearDown(self):
        map_tiles._default_tile_store.close()
        map_tiles._default_tile_store = self._orig_store
        map_tiles._default_basemap_tile_store.close()
        map_tiles._default_basemap_tile_store = self._orig_basemap_store
        self._tmpdir.cleanup()

    def test_tile_200_304_204_404_and_immutable_headers(self):
        resp = self.client.get(f"/tiles/{self.version}/bike-routes/12/850/1551.pbf")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Content-Type"), "application/vnd.mapbox-vector-tile")
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(
            resp.headers.get("Cache-Control"), "public, max-age=31536000, immutable"
        )
        etag = resp.headers.get("ETag")
        self.assertTrue(etag)
        self.assertEqual(gzip.decompress(resp.data), b"mvt-boulder-payload")

        # Conditional 304
        resp_304 = self.client.get(
            f"/tiles/{self.version}/bike-routes/12/850/1551.pbf",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(resp_304.status_code, 304)
        self.assertEqual(resp_304.headers.get("ETag"), etag)

        # Empty tile -> 204
        resp_204 = self.client.get(f"/tiles/{self.version}/bike-routes/12/0/0.pbf")
        self.assertEqual(resp_204.status_code, 204)
        self.assertEqual(
            resp_204.headers.get("Cache-Control"), "public, max-age=31536000, immutable"
        )

        # Wrong version -> 404
        resp_bad_ver = self.client.get("/tiles/br-deadbeef00/bike-routes/12/850/1551.pbf")
        self.assertEqual(resp_bad_ver.status_code, 404)

        # Out of bounds coords -> 404
        resp_oob = self.client.get(f"/tiles/{self.version}/bike-routes/12/99999/0.pbf")
        self.assertEqual(resp_oob.status_code, 404)

    def test_tilejson_uses_dynamic_forwarded_origin(self):
        resp = self.client.get(
            f"/tiles/{self.version}/bike-routes/tilejson.json",
            headers={"Host": "bike.lockdev.com", "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.headers.get("Cache-Control"), "public, max-age=31536000, immutable"
        )
        data = resp.get_json()
        self.assertEqual(data["tilejson"], "3.0.0")
        self.assertEqual(data["minzoom"], 8)
        self.assertEqual(data["maxzoom"], 14)
        self.assertEqual(
            data["tiles"],
            [f"https://bike.lockdev.com/tiles/{self.version}/bike-routes/{{z}}/{{x}}/{{y}}.pbf"],
        )

    def test_missing_pmtiles_returns_503_without_crashing(self):
        missing_path = os.path.join(self._tmpdir.name, "does-not-exist.pmtiles")
        map_tiles.set_tile_store_path(missing_path)

        resp_tile = self.client.get("/tiles/br-0000000000/bike-routes/12/850/1551.pbf")
        self.assertEqual(resp_tile.status_code, 503)

        resp_tj = self.client.get("/tiles/br-0000000000/bike-routes/tilejson.json")
        self.assertEqual(resp_tj.status_code, 503)

        # Styles still render gracefully with fallback unavailable version
        resp_style = self.client.get("/map-styles/dark.json")
        self.assertEqual(resp_style.status_code, 200)

    def test_styles_dark_and_daylight_schema_and_layer_ordering(self):
        expected_minzooms = {
            "bike-routes-featured-halo": 8,
            "bike-routes-featured": 8,
            "bike-routes-featured-labels": 10,
            "bike-routes-paths": 10,
            "bike-routes-protected": 10,
            "bike-routes-protected-opposite": 14,
            "bike-routes-protected-barrier": 15,
            "bike-routes-protected-barrier-opposite": 15,
            "bike-routes-protected-icons": 16,
            "bike-routes-lanes": 10,
            "bike-routes-lanes-opposite": 14,
            "bike-routes-lanes-icons": 16,
            "bike-routes-sidepaths": 10,
            "bike-routes-designated": 12,
            "bike-routes-sharrows-band": 12,
            "bike-routes-sharrows-fill": 17,
            "bike-routes-sharrows": 15,
            "bike-routes-soft-trails": 12,
            "bike-routes-labels": 12,
            "bike-routes-lanes-casing": 13,
            "bike-routes-connectors": 15,
        }
        expected_fixed_colors_by_theme = {
            "dark": {
                "bike-routes-paths": "#2dd4bf",
                "bike-routes-protected": "#818cf8",
                "bike-routes-protected-opposite": "#818cf8",
                "bike-routes-connectors": "#94a3b8",
            },
            "daylight": {
                "bike-routes-paths": "#0d9488",
                "bike-routes-protected": "#4f46e5",
                "bike-routes-protected-opposite": "#4f46e5",
                "bike-routes-connectors": "#475569",
            },
        }
        tier_driven_layers = {
            "bike-routes-lanes",
            "bike-routes-lanes-opposite",
            "bike-routes-sidepaths",
            "bike-routes-soft-trails",
            "bike-routes-designated",
        }
        for theme, expected_colors in expected_fixed_colors_by_theme.items():
            resp = self.client.get(
                f"/map-styles/{theme}.json",
                headers={"Host": "localhost:8081", "X-Forwarded-Proto": "http"},
            )
            self.assertEqual(resp.status_code, 200)
            style = resp.get_json()
            self.assertEqual(style["version"], 8)
            self.assertEqual(set(style["sources"].keys()), {"openmaptiles", "bike-routes", "road-pavement"})
            self.assertEqual(
                style["sources"]["openmaptiles"]["url"],
                "https://tiles.openfreemap.org/planet",
            )
            self.assertEqual(
                style["sources"]["bike-routes"]["url"],
                f"http://localhost:8081/tiles/{self.version}/bike-routes/tilejson.json",
            )
            self.assertTrue(style["glyphs"].startswith("https://"))
            self.assertEqual(style["sprite"], "http://localhost:8081/map-sprites/cbm")

            # Verify 100% vector (no raster sources)
            for src in style["sources"].values():
                self.assertEqual(src["type"], "vector")

            layers = style["layers"]
            layer_ids = [l["id"] for l in layers]
            bike_indices = []
            for lid in map_tiles.BIKE_ROUTES_LAYER_IDS:
                self.assertIn(lid, layer_ids)
                idx = layer_ids.index(lid)
                bike_indices.append(idx)
                layer = layers[idx]
                self.assertEqual(layer["source"], "bike-routes")
                self.assertEqual(layer["source-layer"], "bike_routes")
                self.assertEqual(layer.get("minzoom"), expected_minzooms[lid], f"{theme}:{lid}")
                if lid in expected_colors:
                    lc = layer["paint"]["line-color"]
                    actual_hex = lc[-1] if isinstance(lc, list) else lc
                    self.assertEqual(actual_hex, expected_colors[lid])
                if lid in tier_driven_layers:
                    self.assertIsInstance(layer["paint"]["line-color"], list)
                    self.assertEqual(layer["paint"]["line-color"][0], "match")
                    self.assertIsInstance(layer["paint"]["line-width"], list)
                    self.assertEqual(layer["paint"]["line-width"][0], "interpolate")

            # Verify bike line layers are above roads and below street/place labels,
            # while bike symbol labels sit above road names (for collision priority) and below place labels.
            road_idx = max(
                i
                for i, l in enumerate(layers)
                if l.get("source-layer") == "transportation" and l.get("type") == "line"
            )
            street_label_indices = [
                i
                for i, l in enumerate(layers)
                if l.get("source-layer") == "transportation_name"
                and l.get("type") == "symbol"
            ]
            road_name_indices = [
                i
                for i in street_label_indices
                if "shield" not in str(layers[i].get("id") or "")
            ]
            place_label_indices = [
                i
                for i, l in enumerate(layers)
                if l.get("source-layer") == "place"
                and l.get("type") == "symbol"
            ]
            inline_icon_ids = {
                "bike-routes-sharrows",
                "bike-routes-lanes-icons",
                "bike-routes-protected-icons",
            }
            bike_line_indices = [
                i for i in bike_indices if layers[i].get("type") in ("line", "fill") or layers[i].get("id") in inline_icon_ids
            ]
            bike_label_indices = [
                i for i in bike_indices if layers[i].get("type") == "symbol" and layers[i].get("id") not in inline_icon_ids
            ]

            self.assertGreater(min(bike_line_indices), road_idx)
            self.assertLess(max(bike_line_indices), min(street_label_indices))
            self.assertGreater(min(bike_label_indices), max(road_name_indices))
            self.assertLess(max(bike_label_indices), min(place_label_indices))
            self.assertGreater(
                layer_ids.index("bike-routes-featured-labels"),
                layer_ids.index("bike-routes-labels"),
            )

            # Verify surveyed road-pavement layers sit above major roads and below bike routes,
            # with curb casing beneath opaque fill so internal DRCOG survey seams stay hidden.
            pavement_ids = (
                "road-pavement-curb",
                "road-pavement-corridor",
                "road-pavement-median-curb",
                "road-pavement-median",
            )
            for pid in pavement_ids:
                self.assertIn(pid, layer_ids, f"{theme}:{pid}")
                player = layers[layer_ids.index(pid)]
                self.assertEqual(player["source"], "road-pavement")
                self.assertEqual(player["source-layer"], "road_pavement")
                self.assertEqual(player.get("minzoom"), 15)
            self.assertLess(layer_ids.index("road-pavement-curb"), layer_ids.index("road-pavement-corridor"))
            self.assertLess(layer_ids.index("road-pavement-median-curb"), layer_ids.index("road-pavement-median"))
            self.assertGreater(layer_ids.index("road-pavement-curb"), layer_ids.index("highway_major_inner"))
            self.assertLess(layer_ids.index("road-pavement-median"), min(bike_line_indices))

            # Verify Apple-Maps-style road markings sit above surveyed pavement and below bike routes
            marking_ids = (
                "road-markings-bike-crosswalk",
                "road-markings-crosswalk",
                "road-markings-center-yellow",
                "road-markings-lane-dash",
                "road-markings-lane-solid",
                "road-markings-turn-arrow",
            )
            for mid in marking_ids:
                self.assertIn(mid, layer_ids, f"{theme}:{mid}")
                mlayer = layers[layer_ids.index(mid)]
                self.assertEqual(mlayer["source"], "road-pavement")
                self.assertEqual(mlayer["source-layer"], "road_markings")
                self.assertGreater(layer_ids.index(mid), layer_ids.index("road-pavement-median"))
                self.assertLess(layer_ids.index(mid), min(bike_line_indices))

            # Verify edge-offset expressions for dedicated/protected lanes and inline iconography
            lanes_layer = layers[layer_ids.index("bike-routes-lanes")]
            self.assertEqual(lanes_layer["paint"]["line-offset"][0], "interpolate")
            prot_layer = layers[layer_ids.index("bike-routes-protected")]
            self.assertEqual(prot_layer["paint"]["line-offset"][0], "interpolate")
            sharrow_layer = layers[layer_ids.index("bike-routes-sharrows")]
            self.assertEqual(sharrow_layer["layout"]["text-field"], "»")
            self.assertEqual(sharrow_layer["layout"]["symbol-placement"], "line")
            lanes_icon_layer = layers[layer_ids.index("bike-routes-lanes-icons")]
            self.assertEqual(lanes_icon_layer["layout"]["text-field"], "→")
            self.assertEqual(lanes_icon_layer["layout"]["symbol-placement"], "line")
            self.assertIn(["==", ["get", "curb_snapped"], True], lanes_icon_layer["filter"])
            prot_icon_layer = layers[layer_ids.index("bike-routes-protected-icons")]
            self.assertEqual(prot_icon_layer["layout"]["text-field"], "→")
            self.assertEqual(prot_icon_layer["layout"]["symbol-placement"], "line")
            self.assertIn("curb_snapped", json.dumps(prot_icon_layer["filter"]))
            self.assertIn("separate_cycleway", json.dumps(prot_icon_layer["filter"]))

            # Verify distinct visual differentiation across parallel bike facility types:
            # multi-use paths, roadside sidepaths (dashed + distinct color), protected lanes, and painted lanes
            paths_layer = layers[layer_ids.index("bike-routes-paths")]
            sidepaths_layer = layers[layer_ids.index("bike-routes-sidepaths")]
            self.assertNotEqual(paths_layer["paint"]["line-color"], lanes_layer["paint"]["line-color"])
            self.assertNotEqual(sidepaths_layer["paint"]["line-color"], lanes_layer["paint"]["line-color"])
            self.assertNotEqual(sidepaths_layer["paint"]["line-color"], paths_layer["paint"]["line-color"])
            self.assertIn("line-dasharray", sidepaths_layer["paint"])
            self.assertNotIn("line-dasharray", paths_layer["paint"])
            self.assertNotIn("line-dasharray", lanes_layer["paint"])
            # Paved multi-use paths use one solid teal color & full opacity at z14.5+ (no multi-shade overlap dots)
            self.assertIsInstance(paths_layer["paint"]["line-color"], str)
            path_op = paths_layer["paint"]["line-opacity"]
            self.assertEqual(path_op[-2:], [14.5, 1.0])
            featured_layer = layers[layer_ids.index("bike-routes-featured")]
            self.assertEqual(featured_layer["paint"]["line-opacity"], 1.0)
            # Prevent duplicate road-name labels on z15+ curb-snapped bike lanes
            bike_lbl = layers[layer_ids.index("bike-routes-labels")]
            self.assertIn(["!=", ["get", "curb_snapped"], True], bike_lbl["filter"])

            # Verify basemap path labels are suppressed and road/trail labels share unified halos
            if theme == "dark":
                road_name = layers[layer_ids.index("highway_name_other")]
                self.assertIn(["!=", ["get", "class"], "path"], road_name.get("filter") or [])
                self.assertNotIn("text-transform", road_name.get("layout") or {})
                self.assertEqual(road_name["paint"]["text-halo-width"], 1.9)
            else:
                path_name = layers[layer_ids.index("highway-name-path")]
                self.assertEqual((path_name.get("layout") or {}).get("visibility"), "none")
                minor_name = layers[layer_ids.index("highway-name-minor")]
                self.assertEqual(minor_name["paint"]["text-halo-width"], 1.9)

            featured_lbl = layers[layer_ids.index("bike-routes-featured-labels")]
            self.assertEqual(featured_lbl["layout"]["text-font"], ["Noto Sans Bold"])
            self.assertEqual(featured_lbl["paint"]["text-halo-width"], 1.9)

        # Unknown theme -> 404
        resp_404 = self.client.get("/map-styles/satellite.json")
        self.assertEqual(resp_404.status_code, 404)

    def test_road_pavement_split_pmtiles_endpoints_and_style_source(self):
        pave_path = os.path.join(self._tmpdir.name, "road-pavement.pmtiles")
        pave_tile = b"pavement-mvt-z15"
        _write_synthetic_pmtiles(pave_path, {(15, 6827, 12435): pave_tile})
        prev_store = map_tiles._default_pavement_tile_store
        map_tiles.set_pavement_tile_store_path(pave_path)
        try:
            _, pave_ver = map_tiles.get_pavement_tile_store().get_reader_and_version()
            self.assertTrue(pave_ver.startswith("rp-"))

            style_resp = self.client.get("/map-styles/dark.json")
            self.assertEqual(style_resp.status_code, 200)
            self.assertEqual(style_resp.headers.get("X-Road-Pavement-Tile-Version"), pave_ver)
            style = style_resp.get_json()
            self.assertIn("road-pavement", style["sources"])
            self.assertIn(f"/tiles/{pave_ver}/road-pavement/tilejson.json", style["sources"]["road-pavement"]["url"])

            tj_resp = self.client.get(f"/tiles/{pave_ver}/road-pavement/tilejson.json")
            self.assertEqual(tj_resp.status_code, 200)
            tj = tj_resp.get_json()
            self.assertEqual(tj["version"], pave_ver)
            self.assertIn(f"/tiles/{pave_ver}/road-pavement/{{z}}/{{x}}/{{y}}.pbf", tj["tiles"][0])

            tile_resp = self.client.get(f"/tiles/{pave_ver}/road-pavement/15/6827/12435.pbf")
            self.assertEqual(tile_resp.status_code, 200)
            self.assertEqual(tile_resp.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(tile_resp.data), pave_tile)

            miss_resp = self.client.get(f"/tiles/{pave_ver}/road-pavement/15/0/0.pbf")
            self.assertEqual(miss_resp.status_code, 204)

            bad_ver = self.client.get("/tiles/rp-0000000000/road-pavement/tilejson.json")
            self.assertEqual(bad_ver.status_code, 404)
        finally:
            map_tiles._default_pavement_tile_store.close()
            map_tiles._default_pavement_tile_store = prev_store

    def test_basemap_pmtiles_endpoints_style_source_and_fallback(self):
        # Missing basemap gracefully falls back to OpenFreeMap and returns 503 on tile endpoints.
        miss_tj = self.client.get("/tiles/bm-0000000000/basemap/tilejson.json")
        self.assertEqual(miss_tj.status_code, 503)
        fallback_style = self.client.get("/map-styles/dark.json")
        self.assertEqual(fallback_style.status_code, 200)
        self.assertEqual(fallback_style.headers.get("X-Basemap-Tile-Version"), "external")
        self.assertEqual(
            fallback_style.get_json()["sources"]["openmaptiles"]["url"],
            map_tiles.DEFAULT_BASEMAP_TILEJSON_URL,
        )

        # When local basemap.pmtiles is present, styles resolve openmaptiles to local /tiles/<ver>/basemap/tilejson.json.
        bm_path = os.path.join(self._tmpdir.name, "basemap.pmtiles")
        bm_tile = b"colorado-basemap-mvt-z12"
        _write_synthetic_pmtiles(bm_path, {(12, 850, 1551): bm_tile})
        map_tiles.set_basemap_tile_store_path(bm_path)
        _, bm_ver = map_tiles.get_basemap_tile_store().get_reader_and_version()
        self.assertTrue(bm_ver.startswith("bm-"))

        style_resp = self.client.get(
            "/map-styles/dark.json",
            headers={"Host": "localhost:8081", "X-Forwarded-Proto": "http"},
        )
        self.assertEqual(style_resp.status_code, 200)
        self.assertEqual(style_resp.headers.get("X-Basemap-Tile-Version"), bm_ver)
        self.assertEqual(
            style_resp.get_json()["sources"]["openmaptiles"]["url"],
            f"http://localhost:8081/tiles/{bm_ver}/basemap/tilejson.json",
        )

        tj_resp = self.client.get(
            f"/tiles/{bm_ver}/basemap/tilejson.json",
            headers={"Host": "localhost:8081", "X-Forwarded-Proto": "http"},
        )
        self.assertEqual(tj_resp.status_code, 200)
        tj = tj_resp.get_json()
        self.assertEqual(tj["version"], bm_ver)
        self.assertEqual(tj["tiles"], [f"http://localhost:8081/tiles/{bm_ver}/basemap/{{z}}/{{x}}/{{y}}.pbf"])

        tile_resp = self.client.get(f"/tiles/{bm_ver}/basemap/12/850/1551.pbf")
        self.assertEqual(tile_resp.status_code, 200)
        self.assertEqual(tile_resp.headers.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(tile_resp.data), bm_tile)

        empty_resp = self.client.get(f"/tiles/{bm_ver}/basemap/12/0/0.pbf")
        self.assertEqual(empty_resp.status_code, 204)

        bad_ver = self.client.get("/tiles/bm-0000000000/basemap/tilejson.json")
        self.assertEqual(bad_ver.status_code, 404)

        cfg = self.client.get(
            "/api/config",
            headers={"Host": "localhost:8081", "X-Forwarded-Proto": "http"},
        ).get_json()
        self.assertEqual(cfg["tile_versions"]["basemap"], bm_ver)
        self.assertTrue(cfg["tile_versions"]["basemap_available"])
        self.assertEqual(
            cfg["tile_versions"]["basemap_tilejson_url"],
            f"http://localhost:8081/tiles/{bm_ver}/basemap/tilejson.json",
        )

    def test_bike_tier_classification_and_tippecanoe_minzoom(self):
        # Tier 1: Featured regional spine / loops + OSM rcn
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", featured_route="us36_bikeway"),
            1,
        )
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", osm_network="rcn"),
            1,
        )
        # Neighborhood HOA network trails & access spurs must not match featured spine specs
        self.assertIsNone(router.match_featured_bike_route("Rock Creek Network Trail"))
        self.assertIsNone(router.match_featured_bike_route("Big Dry Creek Park Trail"))
        self.assertIsNone(router.match_featured_bike_route("US-36 Bikeway Trail Access"))
        self.assertIsNotNone(router.match_featured_bike_route("Rock Creek Trail"))
        # Tier 2: Protected lanes, DRCOG ATC corridors, OSM lcn bikeways, high daily bike counts, wide named paths
        self.assertEqual(router.classify_bike_route_tier("protected"), 2)
        self.assertEqual(router.classify_bike_route_tier("paths", "paved", is_atc=True), 2)
        self.assertEqual(router.classify_bike_route_tier("paths", "paved", osm_network="lcn"), 2)
        self.assertEqual(router.classify_bike_route_tier("lanes", daily_bikes=220.0), 2)
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", label_name="Broad Path", width_ft=10.0),
            2,
        )
        # Tier 3: Named paved paths, sidepaths, standard bike lanes, ATC soft/designated
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", label_name="Park Trail"),
            3,
        )
        self.assertEqual(router.classify_bike_route_tier("paths", "sidepath"), 3)
        self.assertEqual(router.classify_bike_route_tier("lanes"), 3)
        self.assertEqual(router.classify_bike_route_tier("paths", "soft", is_atc=True), 3)
        self.assertEqual(router.classify_bike_route_tier("designated", daily_bikes=90.0), 3)
        # Tier 4: Unnamed local paved paths, local soft trails, local designated streets, demoted spurs
        self.assertEqual(router.classify_bike_route_tier("paths", "paved"), 4)
        self.assertEqual(router.classify_bike_route_tier("paths", "soft"), 4)
        self.assertEqual(router.classify_bike_route_tier("designated"), 4)
        self.assertEqual(
            router.classify_bike_route_tier("paths", "paved", is_atc=True, osm_network="lcn", is_spur=True),
            4,
        )
        # Tier 5: Crosswalk connectors
        self.assertEqual(router.classify_bike_route_tier("connectors", "crosswalk"), 5)

        # Topological spur pruner: prunes a 55m side-spur off a primary trail while keeping main stem & road crossing
        main_west = {
            "featured_route": "se_community_loop",
            "category": "paths",
            "line": [[-105.0700, 39.9200], [-105.0660, 39.9200]],  # ~340m west segment
        }
        main_east = {
            "featured_route": "se_community_loop",
            "category": "paths",
            "line": [[-105.0657, 39.9200], [-105.0610, 39.9200]],  # ~400m east segment across 25m road gap
        }
        short_spur = {
            "featured_route": "se_community_loop",
            "category": "paths",
            "line": [[-105.0680, 39.9200], [-105.0680, 39.9205]],  # ~55m perpendicular dead-end stub
        }
        spurs = router._identify_featured_route_spurs([main_west, main_east, short_spur])
        self.assertEqual(spurs, {2})

        sample_fc = {
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "properties": {"bike_tier": tier}, "geometry": None}
                for tier in (1, 2, 3, 4, 5)
            ],
        }
        build_tiles.attach_tippecanoe_zooms(sample_fc, layer_name="bike_routes", min_zoom=8)
        zooms = [f["tippecanoe"]["minzoom"] for f in sample_fc["features"]]
        self.assertEqual(zooms, [8, 10, 12, 13, 15])

    def test_basemap_tilejson_url_env_override(self):
        custom_url = "https://tiles.lockdev.com/basemap/tilejson.json"
        with patch.dict(os.environ, {"BASEMAP_TILEJSON_URL": custom_url}):
            resp = self.client.get(
                "/map-styles/dark.json",
                headers={"Host": "bike.lockdev.com", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(resp.status_code, 200)
            style = resp.get_json()
            self.assertEqual(style["sources"]["openmaptiles"]["url"], custom_url)

    def test_api_config_exposes_map_styles_and_tile_versions(self):
        resp = self.client.get(
            "/api/config",
            headers={"Host": "localhost:8081", "X-Forwarded-Proto": "http"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("map_styles", data)
        self.assertIn("tile_versions", data)
        self.assertEqual(data["map_styles"]["default"], "dark")
        theme_ids = [t["id"] for t in data["map_styles"]["themes"]]
        self.assertEqual(theme_ids, ["dark", "daylight"])
        self.assertEqual(
            data["map_styles"]["themes"][0]["url"],
            "http://localhost:8081/map-styles/dark.json",
        )
        self.assertEqual(data["tile_versions"]["bike_routes"], self.version)
        self.assertTrue(data["tile_versions"]["bike_routes_available"])

    def test_merge_bike_route_labels(self):
        self.assertEqual(
            router._merge_bike_route_labels("Broomfield Trail", "Community Ditch Trail"),
            "Broomfield Trail / Community Ditch Trail",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Foothills Pkwy Path", "Foothills Parkway Multi-Use Path"),
            "Foothills Pkwy Path",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Fourmile Creek Path", "Four Mile Creek Path"),
            "Fourmile Creek Path",
        )
        self.assertEqual(
            router._merge_bike_route_labels("EBCP - Multi-Use Path", "East Boulder Community Park path"),
            "EBCP - Multi-Use Path",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Southeast Community Loop", "Country Vista Park"),
            "Southeast Community Loop",
        )
        self.assertEqual(
            router._merge_bike_route_labels("Civic Park Multi-Use Path", "Boulder Creek Path"),
            "Boulder Creek Path / Civic Park Multi-Use Path",
        )


class MultiscaleCorridorGeneralizationTests(unittest.TestCase):
    @staticmethod
    def _feat(coords, cat="paths", sub="sidepath", tier=3, name="Test", featured="", base_z=None, label_name=None):
        mz = base_z if base_z is not None else tile_generalization.DEFAULT_TIER_MIN_ZOOM[tier]
        resolved_label = name if label_name is None else label_name
        return {
            "type": "Feature",
            "properties": {
                "route_category": cat,
                "path_subtype": sub,
                "bike_tier": tier,
                "name": name,
                "label_name": resolved_label,
                "featured_route": featured,
            },
            "geometry": {"type": "LineString", "coordinates": coords},
            "tippecanoe": {"minzoom": mz, "layer": "bike_routes"},
        }

    def test_sheridan_style_three_track_corridor_collapses_until_z15(self):
        # At lat 39.93, 0.00025 deg lon ~= 21.3 m; 0.005 deg lat ~= 553 m.
        center_lane = self._feat(
            [[-105.05300, 39.920], [-105.05300, 39.927]],
            cat="lanes",
            sub="",
            tier=2,
            name="SHERIDAN BLVD",
        )
        west_sidepath = self._feat(
            [[-105.05325, 39.920], [-105.05325, 39.927]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
        )
        east_sidepath = self._feat(
            [[-105.05275, 39.920], [-105.05275, 39.927]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
        )
        # Orphaned 42m crosswalk connecting west & east sidepaths across Sheridan
        crosswalk_stub = self._feat(
            [[-105.05325, 39.9235], [-105.05275, 39.9235]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Unnamed Broomfield Trail",
        )

        fc = {
            "type": "FeatureCollection",
            "features": [west_sidepath, center_lane, east_sidepath, crosswalk_stub],
        }
        out = tile_generalization.apply_multiscale_corridor_generalization(fc)
        by_name_zoom = [
            (f["properties"]["name"], f["properties"]["route_category"], f["tippecanoe"]["minzoom"])
            for f in out["features"]
        ]
        # Original draw order preserved: west_sidepath, center_lane, east_sidepath, crosswalk_stub
        self.assertEqual(
            by_name_zoom,
            [
                ("Broomfield Trail Links", "paths", 15),
                ("SHERIDAN BLVD", "lanes", 10),
                ("Broomfield Trail Links", "paths", 15),
                ("Unnamed Broomfield Trail", "paths", 15),
            ],
        )

    def test_wide_dual_paths_defer_to_z14_not_z15(self):
        # 0.00038 deg lat ~= 42 m separation (between z14_radius_m=28 and z13_radius_m=52)
        north_path = self._feat(
            [[-105.255, 40.01480], [-105.245, 40.01480]],
            cat="paths",
            sub="paved",
            tier=2,
            name="Arapahoe N Path",
        )
        south_path = self._feat(
            [[-105.255, 40.01442], [-105.245, 40.01442]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Arapahoe S Path",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [north_path, south_path]}
        )
        zooms = {f["properties"]["name"]: f["tippecanoe"]["minzoom"] for f in out["features"]}
        self.assertEqual(zooms["Arapahoe N Path"], 10)
        self.assertEqual(zooms["Arapahoe S Path"], 14)

    def test_collinear_end_to_end_segments_never_suppress_each_other(self):
        seg1 = self._feat([[-105.260, 40.000], [-105.258, 40.000]], cat="lanes", sub="", tier=2, name="Baseline Rd")
        seg2 = self._feat([[-105.258, 40.000], [-105.256, 40.000]], cat="lanes", sub="", tier=2, name="Baseline Rd")
        seg3 = self._feat([[-105.256, 40.000], [-105.254, 40.000]], cat="lanes", sub="", tier=2, name="Baseline Rd")
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [seg1, seg2, seg3]}
        )
        self.assertEqual(len(out["features"]), 3)
        self.assertEqual([f["tippecanoe"]["minzoom"] for f in out["features"]], [10, 10, 10])

    def test_partial_parallel_sidepath_splits_preserving_unique_branch_and_total_length(self):
        # Sheridan centerline N-S from 39.920 to 39.925 (~553 m)
        center = self._feat(
            [[-105.05300, 39.920], [-105.05300, 39.925]],
            cat="lanes",
            sub="",
            tier=2,
            name="SHERIDAN BLVD",
        )
        # Sidepath runs parallel 21m east from 39.920 to 39.923 (~330 m), then turns east ~250 m
        branching_sidepath = self._feat(
            [[-105.05275, 39.920], [-105.05275, 39.923], [-105.04980, 39.923]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Neighborhood Connector",
        )
        orig_len = tile_generalization.polyline_length_m(branching_sidepath["geometry"]["coordinates"])
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [center, branching_sidepath]}
        )
        branch_pieces = [f for f in out["features"] if f["properties"]["name"] == "Neighborhood Connector"]
        self.assertEqual(len(branch_pieces), 2)
        self.assertEqual([f["tippecanoe"]["minzoom"] for f in branch_pieces], [15, 12])
        reconstructed_len = sum(
            tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) for f in branch_pieces
        )
        self.assertAlmostEqual(reconstructed_len, orig_len, delta=1.0)

    def test_intersection_bridge_connecting_cross_street_is_not_deferred_as_stub(self):
        # Continuous N-S arterial
        ns_arterial = self._feat(
            [[-105.05300, 39.920], [-105.05300, 39.926]],
            cat="lanes",
            sub="",
            tier=2,
            name="SHERIDAN BLVD",
        )
        # Continuous E-W cross-trail split into west leg, 34m crossing bridge, and east leg
        west_leg = self._feat(
            [[-105.05600, 39.923], [-105.05320, 39.923]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Cross Trail",
        )
        crossing_bridge = self._feat(
            [[-105.05320, 39.923], [-105.05280, 39.923]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Cross Trail Bridge",
        )
        east_leg = self._feat(
            [[-105.05280, 39.923], [-105.05000, 39.923]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Cross Trail",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [ns_arterial, west_leg, crossing_bridge, east_leg]}
        )
        bridge = [f for f in out["features"] if f["properties"]["name"] == "Cross Trail Bridge"][0]
        self.assertEqual(bridge["tippecanoe"]["minzoom"], 12)

    def test_distinct_featured_routes_do_not_suppress_each_other(self):
        creek = self._feat(
            [[-105.260, 40.01500], [-105.250, 40.01500]],
            cat="paths",
            sub="paved",
            tier=1,
            name="Boulder Creek Path",
            featured="boulder_creek",
        )
        loop = self._feat(
            [[-105.260, 40.01508], [-105.250, 40.01508]],
            cat="featured",
            sub="",
            tier=1,
            name="Boulder B-360 Loop",
            featured="b360",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [creek, loop]}
        )
        self.assertEqual([f["tippecanoe"]["minzoom"] for f in out["features"]], [8, 8])

    def test_ridge_parkway_four_track_corridor_collapses_until_z15_without_losing_geometry(self):
        # Dual curb-edge Broomfield bike lanes (~16 m apart) + generic detached sidewalks (~5 m outside each curb)
        west_lane = self._feat(
            [[-105.15300, 39.9090], [-105.15300, 39.9130]],
            cat="lanes",
            sub="",
            tier=3,
            name="Broomfield Bike Lane",
            label_name="",
        )
        east_lane = self._feat(
            [[-105.15281, 39.9090], [-105.15281, 39.9130]],
            cat="lanes",
            sub="",
            tier=3,
            name="Broomfield Bike Lane",
            label_name="",
        )
        west_sidepath = self._feat(
            [[-105.15306, 39.9090], [-105.15306, 39.9130]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )
        # East sidepath runs parallel along the road then turns east along a side street (~180 m)
        east_sidepath_with_branch = self._feat(
            [[-105.15275, 39.9090], [-105.15275, 39.9110], [-105.15060, 39.9110]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )
        input_features = [west_sidepath, west_lane, east_lane, east_sidepath_with_branch]
        orig_total_len = sum(
            tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) for f in input_features
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": input_features}
        )
        lanes_z14 = [
            f
            for f in out["features"]
            if f["properties"]["route_category"] == "lanes" and f["tippecanoe"]["minzoom"] <= 14
        ]
        sidepaths_z14 = [
            f
            for f in out["features"]
            if f["properties"]["path_subtype"] == "sidepath" and f["tippecanoe"]["minzoom"] <= 14
        ]
        # At z<=14: dual curb-edge lanes collapse to 1 single lane and ONLY the unique eastbound branch renders
        self.assertEqual(len(lanes_z14), 1)
        self.assertEqual(len(sidepaths_z14), 1)
        branch_coords = sidepaths_z14[0]["geometry"]["coordinates"]
        self.assertGreater(tile_generalization.polyline_length_m(branch_coords), 150.0)
        self.assertAlmostEqual(branch_coords[-1][0], -105.15060, places=4)
        # At z15+: 100% of original geometry is preserved (zero permanently deleted tracks)
        out_total_len = sum(
            tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) for f in out["features"]
        )
        self.assertAlmostEqual(out_total_len, orig_total_len, delta=1.0)

    def test_opposite_side_sidepaths_prefer_through_connector_at_z14_and_preserve_both_sides_at_z15(self):
        # Road bike lane anchor on west end + named trail anchor on northeast end
        west_road = self._feat(
            [[-105.15280, 39.9095], [-105.15280, 39.9120]],
            cat="lanes",
            sub="",
            tier=3,
            name="Ridge Parkway",
            label_name="Ridge Parkway",
        )
        east_trail = self._feat(
            [[-105.15020, 39.9115], [-105.14920, 39.9125]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Ridge Trail",
            label_name="Ridge Trail",
        )
        # North sidepath split into short collinear segments connecting Ridge Pkwy -> Ridge Trail
        north_seg1 = self._feat(
            [[-105.15265, 39.91082], [-105.15185, 39.91082]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )
        north_tiny_conn = self._feat(
            [[-105.15185, 39.91082], [-105.15173, 39.91082]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Unnamed Broomfield Trail",
            label_name="",
        )
        north_seg2 = self._feat(
            [[-105.15173, 39.91082], [-105.15075, 39.91085], [-105.15020, 39.91150]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Unnamed Broomfield Trail",
            label_name="",
        )
        # South opposite-side sidewalk (20 m south): LONGER individual segment + 65 m dead-end tail past the curve
        south_parallel = self._feat(
            [[-105.15265, 39.91064], [-105.15100, 39.91064]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )
        south_dead_end_tail = self._feat(
            [[-105.15100, 39.91064], [-105.15025, 39.91064]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )

        input_features = [
            west_road,
            east_trail,
            north_seg1,
            north_tiny_conn,
            north_seg2,
            south_parallel,
            south_dead_end_tail,
        ]
        orig_total_len = sum(
            tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) for f in input_features
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": input_features}
        )
        surviving_sp_z14 = [
            f
            for f in out["features"]
            if f["properties"]["path_subtype"] == "sidepath" and f["tippecanoe"]["minzoom"] <= 14
        ]
        # At z<=14: all 3 collinear north through-segments stay visible; both south dead-end pieces defer to z15
        self.assertEqual(len(surviving_sp_z14), 3)
        lats = [round(pt[1], 5) for f in surviving_sp_z14 for pt in f["geometry"]["coordinates"]]
        self.assertTrue(all(lat >= 39.91080 for lat in lats))
        # At z15+: 100% of both sides' geometry is preserved
        out_total_len = sum(
            tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) for f in out["features"]
        )
        self.assertAlmostEqual(out_total_len, orig_total_len, delta=1.0)

    def test_east_10th_ave_sidepath_continuity_avoids_cross_street_zigzag_and_preserves_both_sides_at_z15(self):
        # Models East 10th Ave (Main St -> Ash St, Broomfield):
        # - Main St N-S bike lane on the west
        # - North side: one continuous 838 m generic detached sidewalk
        # - South side: west generic sidepath -> named Field Open Space Trail (paved) -> east generic sidepath
        # - 20 m perpendicular crosswalk at Main St connecting north & south sidewalks
        main_st = self._feat(
            [[-105.07188, 39.92786], [-105.07188, 39.93100]],
            cat="lanes",
            sub="",
            tier=3,
            name="MAIN ST",
            label_name="Main St",
        )
        north_sidepath = self._feat(
            [[-105.07177, 39.92896], [-105.06198, 39.92896]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )
        south_west_sidepath = self._feat(
            [[-105.07172, 39.92881], [-105.06736, 39.92881]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Unnamed Broomfield Trail",
            label_name="",
        )
        south_field_trail = self._feat(
            [[-105.06736, 39.92881], [-105.06266, 39.92881]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Field Open Space Trail",
            label_name="Field Open Space Trail",
        )
        south_east_sidepath = self._feat(
            [[-105.06266, 39.92881], [-105.06197, 39.92881]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Neighborhood Trail",
            label_name="",
        )
        main_crosswalk = self._feat(
            [[-105.07175, 39.92881], [-105.07175, 39.92896]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )
        input_features = [
            main_st,
            north_sidepath,
            south_west_sidepath,
            south_field_trail,
            south_east_sidepath,
            main_crosswalk,
        ]
        orig_total_len = sum(
            tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) for f in input_features
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": input_features}
        )
        ew_z14 = [
            f
            for f in out["features"]
            if f["properties"]["name"] != "MAIN ST" and f["tippecanoe"]["minzoom"] <= 14
        ]
        # At z<=14: ONLY the unbroken south chain renders (zero cross-street zigzag!)
        self.assertEqual(
            [f["properties"]["name"] for f in ew_z14],
            ["Unnamed Broomfield Trail", "Field Open Space Trail", "Neighborhood Trail"],
        )
        self.assertTrue(
            all(abs(pt[1] - 39.92881) < 1e-5 for f in ew_z14 for pt in f["geometry"]["coordinates"])
        )
        # North sidepath stays completely intact as ONE unbroken feature deferred to z15+
        north_pieces = [
            f
            for f in out["features"]
            if f["properties"]["name"] == "Broomfield Trail Links"
            and tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) > 500.0
        ]
        self.assertEqual(len(north_pieces), 1)
        self.assertEqual(north_pieces[0]["tippecanoe"]["minzoom"], 15)
        self.assertAlmostEqual(
            tile_generalization.polyline_length_m(north_pieces[0]["geometry"]["coordinates"]),
            tile_generalization.polyline_length_m(north_sidepath["geometry"]["coordinates"]),
            delta=1.0,
        )
        # At z15+: 100% of original geometry is preserved
        out_total_len = sum(
            tile_generalization.polyline_length_m(f["geometry"]["coordinates"]) for f in out["features"]
        )
        self.assertAlmostEqual(out_total_len, orig_total_len, delta=1.0)

    def test_short_sidepath_crossing_primary_interior_is_not_deferred_as_orphan(self):
        # Primary N-S corridor crosses the interior midpoint of a 140 m E-W generic sidepath
        # whose endpoints are each ~70 m away (> 32 m anchor radius).
        primary_ns = self._feat(
            [[-105.08000, 39.9200], [-105.08000, 39.9240]],
            cat="lanes",
            sub="",
            tier=2,
            name="Arterial Bike Lane",
            label_name="Arterial Bike Lane",
        )
        crossing_sidepath = self._feat(
            [[-105.08080, 39.9220], [-105.07920, 39.9220]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Broomfield Trail Links",
            label_name="",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [primary_ns, crossing_sidepath]}
        )
        sp = [f for f in out["features"] if f["properties"]["path_subtype"] == "sidepath"][0]
        self.assertEqual(sp["tippecanoe"]["minzoom"], 12)

    def test_preexisting_short_orphan_sidepath_cannot_hide_longer_parallel_sidewalk(self):
        # Unrelated distant anchor enables orphan pass
        distant_anchor = self._feat(
            [[-105.09000, 39.9300], [-105.09000, 39.9320]],
            cat="lanes",
            sub="",
            tier=2,
            name="Distant Lane",
            label_name="Distant Lane",
        )
        # Short disconnected 90 m north orphan (north side_key would normally sort ahead of south)
        short_north_orphan = self._feat(
            [[-105.07000, 39.92015], [-105.06895, 39.92015]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="North Orphan",
            label_name="",
        )
        # Longer 350 m south sidewalk running parallel 16 m south
        long_south_sidewalk = self._feat(
            [[-105.07150, 39.92000], [-105.06740, 39.92000]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Long South Sidewalk",
            label_name="",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {
                "type": "FeatureCollection",
                "features": [distant_anchor, short_north_orphan, long_south_sidewalk],
            }
        )
        north = [f for f in out["features"] if f["properties"]["name"] == "North Orphan"]
        south = [f for f in out["features"] if f["properties"]["name"] == "Long South Sidewalk"]
        # North orphan defers to z15; entire long south sidewalk stays unbroken at z12
        self.assertTrue(all(f["tippecanoe"]["minzoom"] == 15 for f in north))
        self.assertEqual(len(south), 1)
        self.assertEqual(south[0]["tippecanoe"]["minzoom"], 12)

    def test_snapped_node_anchor_is_independent_of_feature_order(self):
        # Anchor lane at lon -105.08000; two connecting sidepaths snap at a shared node ~20 m east:
        # seg_a ends at 21.5 m (> 20 m), seg_b starts at 18.0 m (< 20 m, within 5 m of seg_a).
        west_lane = self._feat(
            [[-105.08000, 39.9180], [-105.08000, 39.9220]],
            cat="lanes",
            sub="",
            tier=2,
            name="West Lane",
            label_name="West Lane",
        )
        east_lane = self._feat(
            [[-105.07500, 39.9180], [-105.07500, 39.9220]],
            cat="lanes",
            sub="",
            tier=2,
            name="East Lane",
            label_name="East Lane",
        )
        south_a = self._feat(
            [[-105.07975, 39.92000], [-105.07750, 39.92000]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="South A",
            label_name="",
        )
        south_b = self._feat(
            [[-105.07979, 39.92000], [-105.07750, 39.92000]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="South B",
            label_name="",
        )
        # Continuation to east_lane so south chain is through-connected whenever west node is anchored
        south_east = self._feat(
            [[-105.07750, 39.92000], [-105.07510, 39.92000]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="South East",
            label_name="",
        )
        north_dead_end = self._feat(
            [[-105.07979, 39.92016], [-105.07700, 39.92016]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="North Dead End",
            label_name="",
        )
        for pair in ([south_a, south_b], [south_b, south_a]):
            out = tile_generalization.apply_multiscale_corridor_generalization(
                {
                    "type": "FeatureCollection",
                    "features": [west_lane, east_lane, *pair, south_east, north_dead_end],
                }
            )
            north_z14 = [
                f
                for f in out["features"]
                if f["properties"]["name"] == "North Dead End" and f["tippecanoe"]["minzoom"] <= 14
            ]
            self.assertEqual(north_z14, [])

    def test_lower_tier_designated_route_and_isolated_lane_stub_never_chop_higher_tier_sidepath(self):
        # Models Midway Blvd / 136th Ave west of Main St (Broomfield):
        # - Continuous tier-3 (z12) north & south generic detached sidewalks (multi-segment chains)
        # - Overlapping tier-4 (z13) designated low-stress bikeway (lower prominence)
        # - Isolated 32 m tier-3 bike-lane turn-pocket stub in the middle of the corridor
        main_st = self._feat(
            [[-105.07200, 39.9410], [-105.07200, 39.9450]],
            cat="lanes",
            sub="",
            tier=3,
            name="MAIN ST",
            label_name="Main St",
        )
        # South chain (3 segments, 950 m total, reaches Main St)
        south_1 = self._feat(
            [[-105.07210, 39.94320], [-105.07500, 39.94320]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="South Seg 1",
            label_name="",
        )
        south_2 = self._feat(
            [[-105.07500, 39.94320], [-105.07900, 39.94320]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="South Seg 2",
            label_name="",
        )
        south_3 = self._feat(
            [[-105.07900, 39.94320], [-105.08300, 39.94320]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="South Seg 3",
            label_name="",
        )
        # Shorter north chain (700 m, starts 250 m west of Main St)
        north_1 = self._feat(
            [[-105.07500, 39.94336], [-105.07900, 39.94336]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="North Seg 1",
            label_name="",
        )
        north_2 = self._feat(
            [[-105.07900, 39.94336], [-105.08300, 39.94336]],
            cat="paths",
            sub="sidepath",
            tier=3,
            name="North Seg 2",
            label_name="",
        )
        # Tier-4 (z13) designated bikeway running down the centerline
        designated_route = self._feat(
            [[-105.07210, 39.94328], [-105.07950, 39.94328]],
            cat="designated",
            sub="",
            tier=4,
            name="Broomfield Low-Stress Bikeway",
            label_name="Broomfield Low-Stress Bikeway",
        )
        # Isolated 32 m turn-pocket bike-lane stub mid-corridor
        tiny_lane_stub = self._feat(
            [[-105.07680, 39.94328], [-105.07643, 39.94328]],
            cat="lanes",
            sub="",
            tier=3,
            name="Broomfield Bike Lane",
            label_name="",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {
                "type": "FeatureCollection",
                "features": [
                    main_st,
                    designated_route,
                    tiny_lane_stub,
                    north_1,
                    north_2,
                    south_1,
                    south_2,
                    south_3,
                ],
            }
        )
        ew_z13 = [
            f
            for f in out["features"]
            if f["properties"]["name"] != "MAIN ST" and f["tippecanoe"]["minzoom"] <= 13
        ]
        # At z<=13: ONLY the unbroken longer south chain renders — zero designated confetti,
        # zero 32 m bike-lane hole, and zero mid-corridor side-flipping!
        self.assertEqual(
            [f["properties"]["name"] for f in ew_z13],
            ["South Seg 1", "South Seg 2", "South Seg 3"],
        )
        # Designated route and tiny lane stub defer intact to z15 (no permanent data loss)
        des = [f for f in out["features"] if f["properties"]["route_category"] == "designated"]
        self.assertEqual(len(des), 1)
        self.assertEqual(des[0]["tippecanoe"]["minzoom"], 15)
        stub = [f for f in out["features"] if f["properties"]["name"] == "Broomfield Bike Lane"]
        self.assertEqual(len(stub), 1)
        self.assertEqual(stub[0]["tippecanoe"]["minzoom"], 15)

    def test_named_and_featured_sidepaths_next_to_bike_lanes_are_preserved(self):
        lane = self._feat(
            [[-105.03462, 39.9760], [-105.03462, 39.9785]],
            cat="lanes",
            sub="",
            tier=2,
            name="LOWELL BLVD",
            label_name="Lowell Blvd",
        )
        featured_sidepath = self._feat(
            [[-105.03444, 39.9760], [-105.03444, 39.9785]],
            cat="paths",
            sub="sidepath",
            tier=1,
            name="Broomfield Trail",
            label_name="Broomfield Trail",
            featured="broomfield_trail",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [lane, featured_sidepath]}
        )
        self.assertEqual(len(out["features"]), 2)
        self.assertEqual(
            [f["properties"]["name"] for f in out["features"]],
            ["LOWELL BLVD", "Broomfield Trail"],
        )

    def test_dual_curb_lanes_preserve_same_side_across_intersections_without_zigzag(self):
        # Two blocks of dual curb-edge bike lanes (north curb vs south curb, 16 m apart)
        # separated by a 15 m cross-street gap. Block 1 north is slightly longer, block 2 south
        # is slightly longer, but chain-level grouping keeps the ENTIRE continuous curb together.
        n1 = self._feat(
            [[-105.08000, 39.95015], [-105.07600, 39.95015]],  # ~340 m
            cat="lanes",
            sub="",
            tier=3,
            name="120th Ave",
            label_name="120th Ave",
        )
        n2 = self._feat(
            [[-105.07582, 39.95015], [-105.07250, 39.95015]],  # ~285 m (15 m gap after n1)
            cat="lanes",
            sub="",
            tier=3,
            name="120th Ave",
            label_name="120th Ave",
        )
        s1 = self._feat(
            [[-105.07980, 39.95000], [-105.07600, 39.95000]],  # ~325 m (16 m south of n1)
            cat="lanes",
            sub="",
            tier=3,
            name="120th Ave",
            label_name="120th Ave",
        )
        s2 = self._feat(
            [[-105.07582, 39.95000], [-105.07240, 39.95000]],  # ~293 m (slightly longer than n2)
            cat="lanes",
            sub="",
            tier=3,
            name="120th Ave",
            label_name="120th Ave",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [s2, n1, s1, n2]}
        )
        z12_lats = {
            round(f["geometry"]["coordinates"][0][1], 5)
            for f in out["features"]
            if f["tippecanoe"]["minzoom"] <= 12
        }
        # Both blocks at z12 must stay on ONE single curb instead of flipping north <-> south
        self.assertEqual(len(z12_lats), 1)
        # All 4 segments are preserved at z15+
        self.assertEqual(len(out["features"]), 4)

    def test_topological_bridge_restoration_heals_short_deferred_component_bridge(self):
        # Continuous E-W paved spine with a short 28 m middle segment next to a parallel lane.
        # Pass 2c must restore the 28 m bridge at z12 so the paved spine never splits into two
        # disconnected components at overview zoom.
        parallel_lane = self._feat(
            [[-105.07920, 39.95018], [-105.07888, 39.95018]],
            cat="lanes",
            sub="",
            tier=2,
            name="Main St",
            label_name="Main St",
        )
        west_trail = self._feat(
            [[-105.08400, 39.95000], [-105.07920, 39.95000]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Greenway",
            label_name="Greenway",
        )
        mid_bridge = self._feat(
            [[-105.07920, 39.95000], [-105.07888, 39.95000]],  # ~27 m bridge within 20 m of lane
            cat="paths",
            sub="paved",
            tier=3,
            name="Greenway Bridge",
            label_name="Greenway",
        )
        east_trail = self._feat(
            [[-105.07888, 39.95000], [-105.07400, 39.95000]],
            cat="paths",
            sub="paved",
            tier=3,
            name="Greenway",
            label_name="Greenway",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [parallel_lane, west_trail, mid_bridge, east_trail]}
        )
        bridge_feats = [f for f in out["features"] if f["properties"]["name"] == "Greenway Bridge"]
        self.assertTrue(any(f["tippecanoe"]["minzoom"] <= 12 for f in bridge_feats))

    def test_truncated_whisker_deferred_when_continuation_defers_to_z15(self):
        # Main spine + a 25 m sidepath whisker attached at one end whose continuation runs parallel
        # to the main spine (so the continuation defers to z15, leaving a dangling 25 m whisker).
        spine = self._feat(
            [[-105.08400, 39.95000], [-105.07600, 39.95000]],
            cat="lanes",
            sub="",
            tier=2,
            name="Arterial",
            label_name="Arterial",
        )
        whisker = self._feat(
            [[-105.08000, 39.95000], [-105.08000, 39.95022]],  # ~24 m perpendicular stub
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Connector Stub",
            label_name="",
        )
        deferred_cont = self._feat(
            [[-105.08000, 39.95022], [-105.07700, 39.95022]],  # ~255 m parallel 24 m north of spine -> z15
            cat="paths",
            sub="sidepath",
            tier=3,
            name="Parallel Sidewalk",
            label_name="",
        )
        out = tile_generalization.apply_multiscale_corridor_generalization(
            {"type": "FeatureCollection", "features": [spine, whisker, deferred_cont]}
        )
        whisker_out = [f for f in out["features"] if f["properties"]["name"] == "Connector Stub"]
        self.assertEqual(len(whisker_out), 1)
        self.assertEqual(whisker_out[0]["tippecanoe"]["minzoom"], 15)

    def test_optimizer_resolves_cross_street_side_flip_via_atomic_swap(self):
        from minzoom_optimizer import optimize_minzoom_assignments

        # North block 1 (visible z12) + South block 2 (visible z12, 18 m south -> side flip!)
        # + North block 2 (deferred z15, orig_base_z=12, parallel to South block 2 and touching North block 1).
        # A perpendicular crosswalk connects both sides at z15 so z15 is one connected component.
        n1 = self._feat([[-105.0840, 39.95016], [-105.0800, 39.95016]], cat="lanes", sub="", tier=2, name="Corridor N1", base_z=12)
        n2 = self._feat([[-105.0800, 39.95016], [-105.0760, 39.95016]], cat="lanes", sub="", tier=2, name="Corridor N2", base_z=15)
        s2 = self._feat([[-105.0800, 39.95000], [-105.0760, 39.95000]], cat="lanes", sub="", tier=2, name="Corridor S2", base_z=12)
        xw = self._feat([[-105.0800, 39.95016], [-105.0800, 39.95000]], cat="paths", sub="paved", tier=4, name="Crosswalk", base_z=15)
        emitted = [(i, 0, feat) for i, feat in enumerate([n1, n2, s2, xw])]
        orig_base = [12, 12, 12, 15]

        stats = optimize_minzoom_assignments(emitted, orig_base, floor_z=8, ceil_z=15)
        self.assertGreaterEqual(stats.get("opt_side_flip_swap_z12", 0), 1)
        self.assertLessEqual(n1["tippecanoe"]["minzoom"], 12)
        self.assertLessEqual(n2["tippecanoe"]["minzoom"], 12)
        self.assertEqual(s2["tippecanoe"]["minzoom"], 15)

    def test_optimizer_featured_bridge_jointly_defers_nonfeatured_parallel_blocker(self):
        from minzoom_optimizer import optimize_minzoom_assignments

        # Featured trail split by a 95 m deferred middle segment because a non-featured T3 path
        # runs 20 m parallel alongside the gap. Move Family A must jointly promote the featured
        # bridge and defer the non-featured parallel blocker to z14.
        f_west = self._feat([[-105.0850, 39.95000], [-105.0810, 39.95000]], cat="paths", sub="paved", tier=1, name="US 36 Bikeway", featured="us36_bikeway", base_z=8)
        f_mid = self._feat([[-105.0810, 39.95000], [-105.0799, 39.95000]], cat="paths", sub="paved", tier=1, name="US 36 Bikeway", featured="us36_bikeway", base_z=14)
        f_east = self._feat([[-105.0799, 39.95000], [-105.0750, 39.95000]], cat="paths", sub="paved", tier=1, name="US 36 Bikeway", featured="us36_bikeway", base_z=8)
        blocker = self._feat([[-105.0810, 39.95018], [-105.0799, 39.95018]], cat="paths", sub="sidepath", tier=3, name="Sidepath", base_z=12)
        emitted = [(i, 0, feat) for i, feat in enumerate([f_west, f_mid, f_east, blocker])]
        orig_base = [8, 8, 8, 12]

        stats = optimize_minzoom_assignments(emitted, orig_base, floor_z=8, ceil_z=15)
        self.assertGreaterEqual(stats.get("opt_featured_bridge_z12", 0), 1)
        self.assertLessEqual(f_mid["tippecanoe"]["minzoom"], 12)
        self.assertGreaterEqual(blocker["tippecanoe"]["minzoom"], 14)

    def test_optimizer_rejects_barber_pole_bridge_and_is_idempotent(self):
        from minzoom_optimizer import optimize_minzoom_assignments

        # Two visible bike lanes separated by a 60 m deferred soft path (lanes -> paths:soft -> lanes).
        # The optimizer must NOT inject a barber-pole flicker, and re-running on converged output makes 0 moves.
        l1 = self._feat([[-105.0850, 39.95000], [-105.0810, 39.95000]], cat="lanes", sub="", tier=2, name="Main St", base_z=12)
        soft_mid = self._feat([[-105.0810, 39.95000], [-105.0803, 39.95000]], cat="paths", sub="soft", tier=3, name="Dirt Cut", base_z=15)
        l2 = self._feat([[-105.0803, 39.95000], [-105.0760, 39.95000]], cat="lanes", sub="", tier=2, name="Main St", base_z=12)
        emitted = [(i, 0, feat) for i, feat in enumerate([l1, soft_mid, l2])]
        orig_base = [12, 12, 12]

        optimize_minzoom_assignments(emitted, orig_base, floor_z=8, ceil_z=15)
        self.assertEqual(soft_mid["tippecanoe"]["minzoom"], 15)

        # Second invocation on already-converged state must stop in 1 round with 0 moves
        stats2 = optimize_minzoom_assignments(emitted, orig_base, floor_z=8, ceil_z=15)
        self.assertEqual(stats2.get("opt_rounds"), 1)
        move_keys = [k for k in stats2 if k.startswith("opt_") and k != "opt_rounds"]
        self.assertEqual(move_keys, [])

    def test_optimizer_respects_orig_base_z_floor_and_preserves_short_route_touching_z15_only(self):
        from minzoom_optimizer import optimize_minzoom_assignments

        # 1. Featured route separated by an orig_z=15 segment must NOT pull the z15-only segment down to z12.
        f_a = self._feat([[-105.0850, 39.95000], [-105.0810, 39.95000]], cat="paths", sub="paved", tier=1, name="Trail A", featured="boulder_creek", base_z=8)
        z15_link = self._feat([[-105.0810, 39.95000], [-105.0806, 39.95000]], cat="paths", sub="paved", tier=5, name="Local z15 Link", featured="boulder_creek", base_z=15)
        f_b = self._feat([[-105.0806, 39.95000], [-105.0760, 39.95000]], cat="paths", sub="paved", tier=1, name="Trail B", featured="boulder_creek", base_z=8)

        # 2. Naturally short 150 m overview route (orig_z=12) attached ONLY to a long 500 m z15-only street
        # must NOT be mistaken for a generalization-stranded island and must remain visible at z12.
        short_ov = self._feat([[-105.0950, 39.96000], [-105.0933, 39.96000]], cat="paths", sub="paved", tier=3, name="Short Overview", base_z=12)
        long_z15 = self._feat([[-105.0933, 39.96000], [-105.0875, 39.96000]], cat="designated", sub="", tier=5, name="Long Local Street", base_z=15)

        emitted = [(i, 0, feat) for i, feat in enumerate([f_a, z15_link, f_b, short_ov, long_z15])]
        orig_base = [8, 15, 8, 12, 15]
        optimize_minzoom_assignments(emitted, orig_base, floor_z=8, ceil_z=15)

        self.assertEqual(z15_link["tippecanoe"]["minzoom"], 15)
        self.assertEqual(short_ov["tippecanoe"]["minzoom"], 12)

    def test_optimizer_refreshes_components_between_two_candidate_bridges(self):
        from minzoom_optimizer import optimize_minzoom_assignments

        # Two visible components (west & east) with TWO distinct deferred bridges between them
        # (a shorter 30 m north bridge and a longer 55 m south detour bridge separated by 60 m).
        # Once the shorter bridge connects west & east, component maps must refresh immediately
        # so the second redundant bridge is NOT promoted as a duplicate component bridge.
        west = self._feat([[-105.0850, 39.95000], [-105.0810, 39.95000], [-105.0810, 39.95060]], cat="paths", sub="paved", tier=2, name="West Spine", base_z=12)
        east = self._feat([[-105.0806, 39.95000], [-105.0806, 39.95060], [-105.0760, 39.95060]], cat="paths", sub="paved", tier=2, name="East Spine", base_z=12)
        bridge_short = self._feat([[-105.0810, 39.95060], [-105.0806, 39.95060]], cat="paths", sub="paved", tier=2, name="Short Bridge", base_z=15)
        bridge_long = self._feat([[-105.0810, 39.95000], [-105.0808, 39.94985], [-105.0806, 39.95000]], cat="paths", sub="paved", tier=2, name="Long Detour Bridge", base_z=15)

        emitted = [(i, 0, feat) for i, feat in enumerate([west, east, bridge_short, bridge_long])]
        orig_base = [12, 12, 12, 12]
        optimize_minzoom_assignments(emitted, orig_base, floor_z=8, ceil_z=15)

        self.assertEqual(bridge_short["tippecanoe"]["minzoom"], 12)
        self.assertEqual(bridge_long["tippecanoe"]["minzoom"], 15)


class ForbiddenHighwayFilterTests(unittest.TestCase):
    def _write_json(self, directory, filename, payload):
        path = os.path.join(directory, filename)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return path

    def _make_osm_payload(self):
        return {
            "elements": [
                # Northwest Parkway toll motorway (lat 39.9580, lon -105.106 .. -105.100)
                {"type": "node", "id": 1, "lat": 39.95780, "lon": -105.1060},
                {"type": "node", "id": 2, "lat": 39.95810, "lon": -105.1030},
                {"type": "node", "id": 3, "lat": 39.95822, "lon": -105.1000},
                {
                    "type": "way",
                    "id": 100,
                    "nodes": [1, 2, 3],
                    "tags": {"highway": "motorway", "toll": "yes", "bicycle": "no", "name": "Northwest Parkway"},
                },
                # Parallel bikeable frontage/arterial road ~15m north (lat 39.95824 .. 39.95836)
                {"type": "node", "id": 4, "lat": 39.95825, "lon": -105.1060},
                {"type": "node", "id": 5, "lat": 39.95825, "lon": -105.1030},
                {
                    "type": "way",
                    "id": 101,
                    "nodes": [4, 5],
                    "tags": {"highway": "secondary", "name": "West Dillon Frontage"},
                },
                # Trunk expressway with explicit bicycle=no
                {"type": "node", "id": 6, "lat": 39.9400, "lon": -105.1277},
                {"type": "node", "id": 7, "lat": 39.9440, "lon": -105.1277},
                {
                    "type": "way",
                    "id": 102,
                    "nodes": [6, 7],
                    "tags": {"highway": "trunk", "bicycle": "no", "toll": "no", "name": "Northwest Parkway"},
                },
                # Trunk road that allows bikes (e.g. painted bike lane, no bicycle=no)
                {"type": "node", "id": 8, "lat": 39.9340, "lon": -105.1275},
                {"type": "node", "id": 9, "lat": 39.9360, "lon": -105.1275},
                {
                    "type": "way",
                    "id": 103,
                    "nodes": [8, 9],
                    "tags": {"highway": "trunk", "cycleway:right": "lane", "name": "StorageTek Bridge"},
                },
            ]
        }

    def test_index_flags_toll_motorway_and_nobike_trunk_but_preserves_frontage_and_bikeable_trunk(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            osm_path = self._write_json(tmpdir, "osm.json", self._make_osm_payload())
            idx = router._OsmForbiddenHighwaySpatialIndex([osm_path])

            # Stale pre-realignment shoulder starting off-road and running onto NW Pkwy toll road
            self.assertTrue(
                idx.is_line_on_forbidden_highway(
                    [[-105.1093, 39.95773], [-105.1050, 39.95782], [-105.1030, 39.95808], [-105.1004, 39.95821]]
                )
            )
            # On-street bike lane on bicycle=no trunk expressway
            self.assertTrue(
                idx.is_line_on_forbidden_highway([[-105.1277, 39.9402], [-105.1277, 39.9438]])
            )
            # Legitimate bike lane on a bikeable parallel road 15m from the motorway
            self.assertFalse(
                idx.is_line_on_forbidden_highway([[-105.1059, 39.95825], [-105.1031, 39.95825]])
            )
            # Legitimate bike lane on a bikeable trunk bridge (no bicycle=no)
            self.assertFalse(
                idx.is_line_on_forbidden_highway([[-105.1275, 39.9342], [-105.1275, 39.9358]])
            )

    def test_build_bike_routes_geojson_filters_toll_road_shoulder_and_keeps_parallel_path_and_frontage(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            osm_path = self._write_json(tmpdir, "osm.json", self._make_osm_payload())
            stress_path = self._write_json(
                tmpdir,
                "stress.json",
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "Bikeable Shoulder",
                                "STREETNAME": "Broomfield Bikeable Shoulder",
                                "SOURCE_REGION": "boulder_county",
                                "SOURCE_PRIORITY": 20,
                            },
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [
                                    [-105.1093, 39.95773],
                                    [-105.1050, 39.95782],
                                    [-105.1030, 39.95808],
                                    [-105.1004, 39.95821],
                                ],
                            },
                        },
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "On-Street Bike Lane",
                                "STREETNAME": "West Dillon Frontage",
                                "SOURCE_REGION": "drcog",
                                "SOURCE_PRIORITY": 30,
                            },
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [[-105.1059, 39.95825], [-105.1031, 39.95825]],
                            },
                        },
                    ],
                },
            )
            offstreet_path = self._write_json(
                tmpdir,
                "offstreet.json",
                {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {
                                "FACILITYTYPE": "Multi-Use Path",
                                "NAME": "Parallel Bikeway",
                                "SOURCE_REGION": "boulder_county",
                                "SOURCE_PRIORITY": 20,
                            },
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [[-105.1060, 39.95770], [-105.1000, 39.95812]],
                            },
                        }
                    ],
                },
            )
            fake_config = {
                "stress_cache_files": [stress_path],
                "offstreet_cache_files": [offstreet_path],
                "osm_cache_files": [osm_path],
            }
            with patch.object(router, "get_region_config", return_value=fake_config):
                gj = router.build_bike_routes_geojson(
                    "test_region",
                    simplify=False,
                    store=False,
                    include_official_loops=False,
                )
            names = sorted(feat["properties"]["name"] for feat in gj["features"])
            self.assertEqual(names, ["Parallel Bikeway", "West Dillon Frontage"])


class RawGisNormalizationTests(unittest.TestCase):
    def test_junk_labels_sanitized_from_name_and_label_name(self):
        for junk in (
            "<Null>",
            "NULL",
            "Not Applicable",
            "Unnamed Path",
            "   ",
            "N/A",
            "---",
            "???",
            "Do Not Add",
        ):
            self.assertEqual(
                router._clean_bike_route_name(junk, fallback="Unnamed Path"),
                "Unnamed Path",
                f"Expected fallback for {junk!r}",
            )
            self.assertEqual(
                router._format_bike_route_label(junk),
                "",
                f"Expected empty label for {junk!r}",
            )

        self.assertEqual(
            router._clean_bike_route_name("<Null>", "  Boulder   Creek  Path  "),
            "Boulder Creek Path",
        )
        self.assertEqual(
            router._format_bike_route_label("  COAL   CREEK  TRAIL "),
            "Coal Creek Trail",
        )

    def test_normalize_bike_route_line_drops_slivers_and_unwinds_hairpins(self):
        # < 2 m micro-sliver dropped
        sliver = [[-105.250000, 40.015000], [-105.250010, 40.015000]]  # ~0.85 m
        self.assertEqual(router._normalize_bike_route_line(sliver), [])

        # Zero-length duplicate point line dropped
        zero = [[-105.250000, 40.015000], [-105.250000, 40.015000]]
        self.assertEqual(router._normalize_bike_route_line(zero), [])

        # 180° folded-back hairpin spike unwound cleanly while keeping anchors
        hairpin = [
            [-105.250000, 40.015000],
            [-105.249600, 40.015000],  # +34 m east
            [-105.249800, 40.015000],  # -17 m west (180° spike!)
            [-105.249200, 40.015000],  # +51 m east
        ]
        cleaned = router._normalize_bike_route_line(hairpin)
        self.assertGreaterEqual(len(cleaned), 2)
        self.assertEqual(cleaned[0], hairpin[0])
        self.assertEqual(cleaned[-1], hairpin[-1])
        # Verify no 170°+ fold-back remains
        for i in range(1, len(cleaned) - 1):
            dx1 = cleaned[i][0] - cleaned[i - 1][0]
            dx2 = cleaned[i + 1][0] - cleaned[i][0]
            self.assertGreater(dx1 * dx2, 0.0)

        # Pure 3-point out-and-back retracement [A, B, A] collapses to [A, B]
        retrace = [
            [-105.250000, 40.015000],
            [-105.248000, 40.015000],  # ~170 m east
            [-105.250000, 40.015000],  # straight back to A
        ]
        cleaned_retrace = router._normalize_bike_route_line(retrace)
        self.assertEqual(len(cleaned_retrace), 2)
        self.assertEqual(cleaned_retrace[0], retrace[0])
        self.assertEqual(cleaned_retrace[1], retrace[1])

        # Genuine 50 m trail switchback (~172° turn, ~7 m lateral ramp separation) is preserved
        switchback = [
            [-105.250000, 40.015000],
            [-105.249400, 40.015000],  # ~51 m east
            [-105.250000, 40.015065],  # ~51 m west, ~7.2 m north (dot ≈ -0.990, lateral offset ≈ 7.2 m)
        ]
        cleaned_sb = router._normalize_bike_route_line(switchback)
        self.assertEqual(len(cleaned_sb), 3)
        self.assertEqual(cleaned_sb, switchback)

    def test_exact_duplicate_deduplication_keeps_best_authority_and_preserves_loops(self):
        line_fwd = [[-105.250000, 40.015000], [-105.248500, 40.015000]]
        line_rev = list(reversed(line_fwd))
        candidates = [
            {
                "eff_priority": 40,
                "category": "paths",
                "path_subtype": "paved",
                "featured_route": "",
                "label_name": "",
                "source_region": "cotrex",
                "line": line_rev,
            },
            {
                "eff_priority": 10,
                "category": "paths",
                "path_subtype": "paved",
                "featured_route": "boulder_creek",
                "label_name": "Boulder Creek Path",
                "source_region": "boulder",
                "line": line_fwd,
            },
            {
                "eff_priority": 5,
                "category": "featured",
                "path_subtype": "",
                "featured_route": "boulder_b180",
                "label_name": "Boulder B-180 Loop",
                "source_region": "official_loop",
                "line": line_fwd,
            },
        ]
        deduped = router._deduplicate_exact_bike_route_candidates(candidates)
        self.assertEqual(len(deduped), 2)
        sources = sorted(item["source_region"] for item in deduped)
        self.assertEqual(sources, ["boulder", "official_loop"])

    def test_drcog_beats_cotrex_across_seam_without_gap_and_harmonizes_bridge_subtype(self):
        # DRCOG covers x=0..100 m; COTREX overlaps x=0..100 m and continues to x=250 m.
        # Projection clipping must suppress the COTREX overlap while continuing smoothly at x=100 m.
        drcog_line = [[-105.100000, 39.960000], [-105.098830, 39.960000]]  # ~100 m
        cotrex_line = [[-105.100000, 39.960002], [-105.097075, 39.960002]]  # ~250 m (~0.2 m offset)
        candidates = [
            {
                "eff_priority": 30,
                "category": "paths",
                "facility_type": "Multi-Use Path",
                "path_subtype": "paved",
                "featured_route": "",
                "label_name": "Regional Trail",
                "source_region": "drcog",
                "line": drcog_line,
            },
            {
                "eff_priority": 40,
                "category": "paths",
                "facility_type": "Multi-Use Path",
                "path_subtype": "paved",
                "featured_route": "",
                "label_name": "Regional Trail",
                "source_region": "cotrex",
                "line": cotrex_line,
            },
        ]
        kept = router._deduplicate_bike_route_candidates(candidates, router._BikeRouteSpatialGrid())
        drcog_kept = [it for it in kept if it["source_region"] == "drcog"]
        cotrex_kept = [it for it in kept if it["source_region"] == "cotrex"]
        self.assertEqual(len(drcog_kept), 1)
        self.assertEqual(len(cotrex_kept), 1)
        # COTREX continuation starts right at the DRCOG boundary (<= 5 m seam tolerance, no gap!)
        seam_gap_m = router._bike_polyline_length_m([drcog_kept[0]["line"][-1], cotrex_kept[0]["line"][0]])
        self.assertLessEqual(seam_gap_m, 5.0)
        # COTREX total length should only be the ~150 m unique continuation (not 250 m overlap)
        cotrex_len_m = router._bike_polyline_length_m(cotrex_kept[0]["line"])
        self.assertGreater(cotrex_len_m, 135.0)
        self.assertLess(cotrex_len_m, 165.0)

        # Seam-bridge subtype harmonization: short DRCOG 'paved' bridging two city 'sidepath' runs
        bridge_items = [
            {
                "eff_priority": 10,
                "category": "paths",
                "facility_type": "Sidepath",
                "path_subtype": "sidepath",
                "source_region": "broomfield",
                "line": [[-105.080000, 39.950000], [-105.079000, 39.950000]],
            },
            {
                "eff_priority": 30,
                "category": "paths",
                "facility_type": "Multi-Use Path",
                "path_subtype": "paved",
                "source_region": "drcog",
                "line": [[-105.079000, 39.950000], [-105.078500, 39.950000]],
            },
            {
                "eff_priority": 10,
                "category": "paths",
                "facility_type": "Sidepath",
                "path_subtype": "sidepath",
                "source_region": "broomfield",
                "line": [[-105.078500, 39.950000], [-105.077500, 39.950000]],
            },
        ]
        router._harmonize_seam_bridge_subtypes(bridge_items)
        self.assertEqual(bridge_items[1]["path_subtype"], "sidepath")
        self.assertEqual(bridge_items[1]["facility_type"], "Sidepath")

    def test_onstreet_dedupe_respects_facility_hierarchy_and_city_sidepath_bridge_harmonizes(self):
        # City Low_Stress_Network 'designated' (eff_priority=10) must never erase DRCOG/city 'lanes' (12/20)
        # or 'protected' (30), even on exact-duplicate or parallel-offset polylines.
        road_center = [[-105.078000, 39.943000], [-105.074000, 39.943000]]
        road_curb = [[-105.078000, 39.943050], [-105.074000, 39.943050]]
        candidates = [
            {
                "eff_priority": 10,
                "category": "designated",
                "facility_type": "Designated Bike Route",
                "path_subtype": "",
                "featured_route": "",
                "label_name": "Broomfield Low-Stress Bikeway",
                "source_region": "broomfield",
                "line": road_center,
            },
            {
                "eff_priority": 12,
                "category": "lanes",
                "facility_type": "On-Street Bike Lane",
                "path_subtype": "",
                "featured_route": "",
                "label_name": "136th Ave",
                "source_region": "drcog",
                "line": road_center,
            },
            {
                "eff_priority": 20,
                "category": "lanes",
                "facility_type": "On-Street Bike Lane",
                "path_subtype": "",
                "featured_route": "",
                "label_name": "",
                "source_region": "broomfield",
                "line": road_curb,
            },
        ]
        kept = router._deduplicate_bike_route_candidates(candidates, router._BikeRouteSpatialGrid())
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["category"], "lanes")
        self.assertEqual(kept[0]["source_region"], "drcog")

        # Protected bike lane (eff_priority=30) beats both lanes (12) and designated (10)
        prot_candidates = [
            candidates[0],
            candidates[1],
            {
                "eff_priority": 30,
                "category": "protected",
                "facility_type": "Protected Bike Lane",
                "path_subtype": "",
                "featured_route": "",
                "label_name": "Protected Corridor",
                "source_region": "drcog",
                "line": road_center,
            },
        ]
        kept_prot = router._deduplicate_bike_route_candidates(prot_candidates, router._BikeRouteSpatialGrid())
        self.assertEqual(len(kept_prot), 1)
        self.assertEqual(kept_prot[0]["category"], "protected")

        # City-internal unlabeled width-0 'paved' segment sandwiched strictly between two city 'sidepath'
        # runs harmonizes to 'sidepath' (no z12 hole / z15 color switch), while a named or wide paved
        # Multi-Use Path stays 'paved'.
        city_sandwich = [
            {
                "eff_priority": 10,
                "category": "paths",
                "facility_type": "Sidepath",
                "path_subtype": "sidepath",
                "label_name": "",
                "featured_route": "",
                "width_ft": 0.0,
                "source_region": "broomfield",
                "line": [[-105.075000, 39.943380], [-105.073656, 39.943386]],
            },
            {
                "eff_priority": 10,
                "category": "paths",
                "facility_type": "Multi-Use Path",
                "path_subtype": "paved",
                "label_name": "",
                "featured_route": "",
                "width_ft": 0.0,
                "source_region": "broomfield",
                "line": [[-105.073656, 39.943386], [-105.072083, 39.943378]],
            },
            {
                "eff_priority": 10,
                "category": "paths",
                "facility_type": "Sidepath",
                "path_subtype": "sidepath",
                "label_name": "",
                "featured_route": "",
                "width_ft": 0.0,
                "source_region": "broomfield",
                "line": [[-105.072083, 39.943378], [-105.070000, 39.943380]],
            },
        ]
        router._harmonize_seam_bridge_subtypes(city_sandwich)
        self.assertEqual(city_sandwich[1]["path_subtype"], "sidepath")
        self.assertEqual(city_sandwich[1]["facility_type"], "Sidepath")

        named_middle = [
            dict(city_sandwich[0]),
            {
                **city_sandwich[1],
                "path_subtype": "paved",
                "facility_type": "Multi-Use Path",
                "label_name": "Broomfield Trail",
            },
            dict(city_sandwich[2]),
        ]
        router._harmonize_seam_bridge_subtypes(named_middle)
        self.assertEqual(named_middle[1]["path_subtype"], "paved")

    def test_legends_match_dark_and_daylight_style_palettes(self):
        """Ensure web CSS, HTML, golden_routes, and featured specs stay in sync with map styles."""
        from pathlib import Path
        from golden_routes import OFFICIAL_LAYER_COLORS, OFFICIAL_LAYER_COLORS_DAYLIGHT
        import app as router

        repo_root = Path(__file__).resolve().parent.parent
        style_css = (repo_root / "frontend" / "style.css").read_text(encoding="utf-8")
        index_html = (repo_root / "frontend" / "index.html").read_text(encoding="utf-8")
        golden_html = (repo_root / "frontend" / "golden-routes.html").read_text(encoding="utf-8")

        # Verify web Bike Designations legend exposes all 10 designation classes
        for cls in (
            "tier-spine",
            "tier-loop",
            "multiuse",
            "protected",
            "bike-lane",
            "sidepath",
            "tier-soft",
            "sharrow",
            "tier-local",
            "connector",
        ):
            self.assertIn(f'legend-line {cls}', index_html)

        # Extract exact hexes from dark.json and daylight.json and verify CSS + golden_routes parity
        dark_style = json.loads((repo_root / "backend" / "map_styles" / "dark.json").read_text(encoding="utf-8"))
        daylight_style = json.loads((repo_root / "backend" / "map_styles" / "daylight.json").read_text(encoding="utf-8"))

        def layer_by_id(style_doc, lid):
            return next(l for l in style_doc["layers"] if l["id"] == lid)

        for theme, style_doc, palette in (
            ("dark", dark_style, OFFICIAL_LAYER_COLORS),
            ("daylight", daylight_style, OFFICIAL_LAYER_COLORS_DAYLIGHT),
        ):
            featured_paint = layer_by_id(style_doc, "bike-routes-featured")["paint"]["line-color"]
            # ["match", ..., "loop", loop_hex, spine_hex]
            loop_hex = featured_paint[-2]
            spine_hex = featured_paint[-1]
            self.assertEqual(palette["featured"], spine_hex, f"{theme} spine")
            self.assertEqual(palette["loop"], loop_hex, f"{theme} loop")
            self.assertEqual(palette["protected"], layer_by_id(style_doc, "bike-routes-protected")["paint"]["line-color"], f"{theme} protected")
            self.assertEqual(palette["sharrow"], layer_by_id(style_doc, "bike-routes-sharrows-band")["paint"]["line-color"], f"{theme} sharrow")
            self.assertEqual(palette["sharrow"], layer_by_id(style_doc, "bike-routes-sharrows-fill")["paint"]["fill-color"], f"{theme} sharrow fill")
            connectors_paint = layer_by_id(style_doc, "bike-routes-connectors")["paint"]["line-color"]
            connectors_hex = connectors_paint[-1] if isinstance(connectors_paint, list) else connectors_paint
            self.assertEqual(palette["connectors"], connectors_hex, f"{theme} connectors")

            # Check CSS variables exist for both themes
            for var_name, expected_hex in (
                ("--color-route-spine", spine_hex),
                ("--color-route-loop", loop_hex),
                ("--color-route-multiuse", palette["paths"]),
                ("--color-route-protected", palette["protected"]),
                ("--color-route-lane", palette["lanes"]),
                ("--color-route-sidepath", palette["sidepath"]),
                ("--color-route-soft", palette["soft"]),
                ("--color-route-sharrow", palette["sharrow"]),
                ("--color-route-designated", palette["designated"]),
                ("--color-route-connector", palette["connectors"]),
            ):
                self.assertIn(f"{var_name}: {expected_hex};", style_css, f"{theme} {var_name}")

        # Verify BIKE_ROUTE_FEATURED_SPECS colors match dark/daylight vector tier colors
        for spec in router.BIKE_ROUTE_FEATURED_SPECS:
            if spec["tier"] == "loop":
                self.assertEqual(spec["color"], OFFICIAL_LAYER_COLORS["loop"])
                self.assertEqual(spec["daylight_color"], OFFICIAL_LAYER_COLORS_DAYLIGHT["loop"])
            else:
                self.assertEqual(spec["color"], OFFICIAL_LAYER_COLORS["featured"])
                self.assertEqual(spec["daylight_color"], OFFICIAL_LAYER_COLORS_DAYLIGHT["featured"])

        # Verify golden-routes.html includes sharrow + connectors + daylight legend support
        self.assertIn('["sharrow", "Sharrow (»)"]', golden_html)
        self.assertIn('["connectors", "Connector"]', golden_html)
        self.assertIn("official_layer_colors_daylight", golden_html)

    def test_onstreet_dedupe_preserves_perpendicular_crossing_approaches(self):
        # Reproduces Iris Ave & 15th St: an E-W arterial bike lane must NEVER clip 25 m off
        # a perpendicular N-S Designated Bike Route approaching or crossing the intersection.
        iris_ew = [[-105.280000, 40.036400], [-105.276000, 40.036400]]
        st15_ns = [[-105.278370, 40.035000], [-105.278370, 40.036480]]
        candidates = [
            {
                "eff_priority": 10,
                "category": "lanes",
                "facility_type": "On-Street Bike Lane",
                "path_subtype": "",
                "featured_route": "",
                "label_name": "Iris Ave",
                "source_region": "boulder",
                "line": iris_ew,
            },
            {
                "eff_priority": 10,
                "category": "designated",
                "facility_type": "Designated Bike Route",
                "path_subtype": "",
                "featured_route": "",
                "label_name": "15th St",
                "source_region": "boulder",
                "line": st15_ns,
            },
        ]
        kept = router._deduplicate_bike_route_candidates(candidates, router._BikeRouteSpatialGrid())
        st15_kept = [it for it in kept if it["label_name"] == "15th St"]
        self.assertEqual(len(st15_kept), 1)
        # Must still reach all the way north to 40.03648 (not chopped back to 40.03615!)
        max_lat = max(pt[1] for pt in st15_kept[0]["line"])
        self.assertAlmostEqual(max_lat, 40.036480, places=5)

    def test_ground_scale_width_m_expressions_aligned_in_dark_and_daylight_styles(self):
        expected_defaults = {
            "bike-routes-lanes": 1.55,
            "bike-routes-lanes-opposite": 1.55,
            "bike-routes-protected": 1.85,
            "bike-routes-protected-opposite": 1.85,
            "bike-routes-paths": 2.2,
            "bike-routes-sidepaths": 0.85,
            "bike-routes-soft-trails": 1.0,
            "bike-routes-featured": 2.4,
            "road-markings-crosswalk": 2.5,
            "road-markings-bike-crosswalk": 1.6,
        }
        expected_px_per_m = {17: 2.19, 18: 4.37, 19: 8.75, 20: 17.49}

        for theme in ("dark", "daylight"):
            style_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "map_styles", f"{theme}.json")
            with open(style_path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
            valid_sources = set((doc.get("sources") or {}).keys())
            for layer in doc["layers"]:
                if "source" in layer:
                    self.assertIn(
                        layer["source"],
                        valid_sources,
                        f"{theme} layer {layer['id']} references unknown source {layer['source']!r}",
                    )
            by_id = {l["id"]: l for l in doc["layers"]}
            for lid, def_m in expected_defaults.items():
                lw = by_id[lid]["paint"]["line-width"]
                self.assertEqual(lw[0], "interpolate", f"{theme} {lid}")
                self.assertEqual(lw[1], ["exponential", 2], f"{theme} {lid}")
                stops = {lw[i]: lw[i + 1] for i in range(3, len(lw), 2)}
                for z, mult in expected_px_per_m.items():
                    self.assertEqual(
                        stops[z],
                        ["*", ["coalesce", ["get", "width_m"], def_m], mult],
                        f"{theme} {lid} z{z} must use ground-scale width_m",
                    )

            for aerial_lid in (
                "road-markings-protected-corner",
                "road-markings-protected-island-curb",
                "road-markings-protected-island",
                "road-markings-bike-merge-zone",
                "road-markings-bike-merge-dash",
                "road-markings-bike-box",
                "road-markings-bike-box-border",
                "road-markings-stop-bar",
                "road-markings-bike-box-icon",
            ):
                self.assertIn(aerial_lid, by_id, f"{theme} missing aerial layer {aerial_lid}")
                self.assertEqual(by_id[aerial_lid].get("source"), "road-pavement")
                self.assertEqual(by_id[aerial_lid].get("source-layer"), "road_markings")


if __name__ == "__main__":
    unittest.main()
