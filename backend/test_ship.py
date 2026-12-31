import json
import os
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools import ship


def _completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout=stdout, stderr=stderr)


class ShipRuntimeDiffTests(unittest.TestCase):
    def test_is_apps_runtime_path_classification(self):
        runtime_paths = [
            "backend/app.py",
            "backend/wsgi.py",
            "backend/graph_cache.py",
            "backend/route_preview.py",
            "backend/official_loops/boulder.json",
            "rust/bike_routing_core/src/lib.rs",
            "pb_migrations/1795370000_shared_routes.js",
            "pb_hooks/household.pb.js",
            "deployment/nginx.conf",
            "Dockerfile.production",
            "Dockerfile.frontend",
            "Dockerfile.pocketbase",
            "compose.production.yml",
            "requirements.production.txt",
            ".dockerignore",
            "tools/data_bundle.py",
        ]
        for path in runtime_paths:
            self.assertTrue(ship.is_apps_runtime_path(path), f"Expected runtime path: {path}")

        non_runtime_paths = [
            "backend/build_basemap.py",
            "backend/build_tiles.py",
            "backend/tile_generalization.py",
            "backend/minzoom_optimizer.py",
            "backend/tile_pipeline/osm_conflation.py",
            "backend/sync_gis_data.py",
            "backend/sync_osm_data.py",
            "backend/sync_elevation_data.py",
            "backend/map_styles/dark.json",
            "backend/map_styles/daylight.json",
            "backend/test_map_tiles.py",
            "backend/test_ship.py",
            "cloudflare/src/index.js",
            "cloudflare/src/styles.generated.js",
            "cloudflare/wrangler.toml",
            "frontend/app.js",
            "frontend/index.html",
            "ios/ColoradoBikeMap/ColoradoBikeMap/Views/MainMapView.swift",
            "docs/HOSTING.md",
            "AGENTS.md",
            ".github/workflows/checks.yml",
            "tools/ship.py",
        ]
        for path in non_runtime_paths:
            self.assertFalse(ship.is_apps_runtime_path(path), f"Expected non-runtime path: {path}")

    def test_apps_runtime_changed_since_tile_only_data_bundle_is_non_runtime(self):
        old_bundle = json.dumps({
            "files": {
                "bike-routes.pmtiles": "1" * 64,
                "boulder_osm_data.json": "a" * 64,
            }
        })
        new_bundle = json.dumps({
            "files": {
                "bike-routes.pmtiles": "2" * 64,
                "boulder_osm_data.json": "a" * 64,
            },
            "pmtiles": {"tag": "bike-tiles-v2"},
        })

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return _completed(
                    "backend/build_tiles.py\n"
                    "backend/map_styles/dark.json\n"
                    "backend/data_bundle.json\n"
                    "cloudflare/wrangler.toml\n"
                    "cloudflare/src/styles.generated.js\n"
                    "backend/test_map_tiles.py\n"
                )
            if cmd == ["git", "show", "aaa1111:backend/data_bundle.json"]:
                return _completed(old_bundle)
            if cmd == ["git", "show", "bbb2222:backend/data_bundle.json"]:
                return _completed(new_bundle)
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch.object(ship, "run_capture", side_effect=fake_run):
            changed, paths = ship.apps_runtime_changed_since("aaa1111", "bbb2222")
        self.assertFalse(changed)
        self.assertEqual(paths, [])

    def test_apps_runtime_changed_since_gis_data_bundle_change_is_runtime(self):
        old_bundle = json.dumps({
            "files": {
                "bike-routes.pmtiles": "1" * 64,
                "boulder_osm_data.json": "a" * 64,
            }
        })
        new_bundle = json.dumps({
            "files": {
                "bike-routes.pmtiles": "2" * 64,
                "boulder_osm_data.json": "b" * 64,
            }
        })

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return _completed("backend/data_bundle.json\ncloudflare/wrangler.toml\n")
            if cmd == ["git", "show", "aaa1111:backend/data_bundle.json"]:
                return _completed(old_bundle)
            if cmd == ["git", "show", "bbb2222:backend/data_bundle.json"]:
                return _completed(new_bundle)
            raise AssertionError(f"Unexpected command: {cmd}")

        with patch.object(ship, "run_capture", side_effect=fake_run):
            changed, paths = ship.apps_runtime_changed_since("aaa1111", "bbb2222")
        self.assertTrue(changed)
        self.assertEqual(paths, ["backend/data_bundle.json"])

    def test_apps_runtime_changed_since_detects_backend_and_fails_safe_on_unknown(self):
        with patch.object(ship, "run_capture", return_value=_completed("docs/HOSTING.md\nbackend/app.py\n")):
            changed, paths = ship.apps_runtime_changed_since("aaa1111", "bbb2222")
        self.assertTrue(changed)
        self.assertEqual(paths, ["backend/app.py"])

        # Same SHA -> unchanged without running git diff.
        with patch.object(ship, "run_capture", side_effect=AssertionError("should not run git")):
            changed, paths = ship.apps_runtime_changed_since("aaa1111", "aaa1111")
        self.assertFalse(changed)
        self.assertEqual(paths, [])

        # Missing deployed SHA -> fails safe to True.
        changed, paths = ship.apps_runtime_changed_since(None, "bbb2222")
        self.assertTrue(changed)
        self.assertTrue(paths)

        # git diff failure -> fails safe to True.
        with patch.object(ship, "run_capture", return_value=_completed("", returncode=128)):
            changed, paths = ship.apps_runtime_changed_since("aaa1111", "bbb2222")
        self.assertTrue(changed)
        self.assertTrue(paths)


class ShipVerifyPropagationRetryTests(unittest.TestCase):
    def _mock_tile_response(self):
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = b"\x1a\x10bike_routes_mvt"
        resp.headers = {"Content-Encoding": ""}
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_verify_live_production_retries_edge_health_and_styles_until_propagated(self):
        expected_ver = "br-1234567890"
        dark_expected = {
            "version": 8,
            "sources": {"bike-routes": {"url": f"https://bike.lockdev.com/tiles/{expected_ver}/bike-routes/tilejson.json?fmt=mvt"}},
        }
        daylight_expected = {
            "version": 8,
            "sources": {"bike-routes": {"url": f"https://bike.lockdev.com/tiles/{expected_ver}/bike-routes/tilejson.json?fmt=mvt"}},
        }
        stale_style = {
            "version": 8,
            "sources": {"bike-routes": {"url": "https://bike.lockdev.com/tiles/br-oldversion/bike-routes/tilejson.json?fmt=mvt"}},
        }

        calls = {"edge-health": 0, "dark": 0, "daylight": 0, "tilejson": 0}

        def fake_http_get_json(url, timeout=8.0):
            if url.endswith("/edge-health"):
                calls["edge-health"] += 1
                if calls["edge-health"] < 3:
                    return 200, {}, {"active_version": "br-oldversion"}
                return 200, {}, {"active_version": expected_ver}
            if url.endswith("/map-styles/dark.json"):
                calls["dark"] += 1
                if calls["dark"] < 2:
                    return 200, {"etag": '"stale"'}, stale_style
                return 200, {"etag": '"fresh-dark"'}, dark_expected
            if url.endswith("/map-styles/daylight.json"):
                calls["daylight"] += 1
                return 200, {"etag": '"fresh-day"'}, daylight_expected
            if "/tilejson.json" in url:
                calls["tilejson"] += 1
                return 200, {"x-bike-edge": "cloudflare-r2"}, {
                    "tiles": [f"https://bike.lockdev.com/tiles/{expected_ver}/bike-routes/{{z}}/{{x}}/{{y}}.pbf"]
                }
            raise AssertionError(f"Unexpected URL: {url}")

        def fake_expected_style(theme, ver, origin=ship.PROD_ORIGIN):
            return dark_expected if theme == "dark" else daylight_expected

        sleeps = []
        with patch.object(ship, "http_get_json", side_effect=fake_http_get_json), \
             patch.object(ship, "expected_style_document", side_effect=fake_expected_style), \
             patch.object(ship.urllib.request, "urlopen", return_value=self._mock_tile_response()), \
             patch.object(ship.time, "sleep", side_effect=lambda s: sleeps.append(s)):
            ship.verify_live_production(
                expected_ver,
                check_apps=False,
                check_edge=True,
                edge_retry_timeout_s=20.0,
                edge_retry_interval_s=2.0,
            )

        self.assertEqual(calls["edge-health"], 3)
        self.assertEqual(calls["dark"], 2)
        self.assertEqual(calls["daylight"], 1)
        self.assertEqual(calls["tilejson"], 1)
        self.assertEqual(sleeps, [2.0, 2.0, 2.0])

    def test_verify_live_production_fails_after_edge_health_retry_timeout(self):
        expected_ver = "br-1234567890"
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with patch.object(ship, "http_get_json", return_value=(200, {}, {"active_version": "br-stale00000"})), \
             patch.object(ship.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(ship.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(SystemExit) as ctx:
                ship.verify_live_production(
                    expected_ver,
                    check_apps=False,
                    check_edge=True,
                    edge_retry_timeout_s=6.0,
                    edge_retry_interval_s=2.0,
                )
        self.assertIn("Edge verification failed", str(ctx.exception))
        self.assertEqual(clock[0], 6.0)

    def test_verify_live_production_fails_after_style_mismatch_retry_timeout(self):
        expected_ver = "br-1234567890"
        expected_doc = {
            "version": 8,
            "sources": {"bike-routes": {"url": f"https://bike.lockdev.com/tiles/{expected_ver}/bike-routes/tilejson.json?fmt=mvt"}},
            "layers": [{"id": "new-layer"}],
        }
        live_wrong_doc = {
            "version": 8,
            "sources": {"bike-routes": {"url": f"https://bike.lockdev.com/tiles/{expected_ver}/bike-routes/tilejson.json?fmt=mvt"}},
            "layers": [{"id": "old-layer"}],
        }
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        def fake_http_get_json(url, timeout=8.0):
            if url.endswith("/edge-health"):
                return 200, {}, {"active_version": expected_ver}
            if url.endswith("/map-styles/dark.json"):
                return 200, {"etag": '"mismatch"'}, live_wrong_doc
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(ship, "http_get_json", side_effect=fake_http_get_json), \
             patch.object(ship, "expected_style_document", return_value=expected_doc), \
             patch.object(ship.time, "monotonic", side_effect=fake_monotonic), \
             patch.object(ship.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(SystemExit) as ctx:
                ship.verify_live_production(
                    expected_ver,
                    check_apps=False,
                    check_edge=True,
                    edge_retry_timeout_s=4.0,
                    edge_retry_interval_s=2.0,
                )
        self.assertIn("Edge style content mismatch for dark", str(ctx.exception))
        self.assertEqual(clock[0], 4.0)


class ShipDeployFlagTests(unittest.TestCase):
    def _fake_git(self):
        return {
            "branch": "main",
            "head": "b" * 40,
            "head_short": "bbbbbbb",
            "origin_main": "b" * 40,
            "pushed": True,
            "dirty_files": [],
            "ios_commit_ts": 0,
            "ios_commit_sha": "aaaaaaa",
        }

    def test_deploy_auto_skips_apps_when_only_edge_changed(self):
        args = ship.argparse.Namespace(
            skip_apps=False,
            edge_only=False,
            auto=True,
            skip_edge=False,
            local=False,
            sim=False,
            simulator=ship.DEFAULT_SIMULATOR,
            allow_dirty=False,
            dry_run=True,
        )
        streamed = []
        with patch.object(ship, "git_info", return_value=self._fake_git()), \
             patch.object(ship, "expected_tile_info", return_value=("front-range-data-v3", "a" * 64, "br-aaaaaaaaaa")), \
             patch.object(ship, "latest_deployed_apps_sha", return_value="a" * 40), \
             patch.object(ship, "apps_runtime_changed_since", return_value=(False, [])), \
             patch.object(ship, "deploy_cloudflare_edge_from_head") as mock_edge, \
             patch.object(ship, "run_stream", side_effect=lambda cmd, **kw: streamed.append(cmd)):
            rc = ship.cmd_deploy(args)
        self.assertEqual(rc, 0)
        mock_edge.assert_called_once()
        self.assertEqual(streamed, [])

    def test_expected_style_document_uses_self_hosted_basemap_when_configured(self):
        doc = ship.expected_style_document(
            "dark",
            "br-1234567890",
            expected_pavement_ver="rp-abcdef1234",
            expected_basemap_ver="bm-0123456789",
        )
        self.assertIsNotNone(doc)
        self.assertEqual(
            doc["sources"]["openmaptiles"]["url"],
            "https://bike.lockdev.com/tiles/bm-0123456789/basemap/tilejson.json?fmt=mvt",
        )
        fallback_doc = ship.expected_style_document("dark", "br-1234567890")
        self.assertEqual(
            fallback_doc["sources"]["openmaptiles"]["url"],
            "https://tiles.openfreemap.org/planet",
        )

    def test_deploy_edge_only_skips_apps_without_diff(self):
        args = ship.argparse.Namespace(
            skip_apps=False,
            edge_only=True,
            auto=False,
            skip_edge=False,
            local=False,
            sim=False,
            simulator=ship.DEFAULT_SIMULATOR,
            allow_dirty=False,
            dry_run=True,
        )
        streamed = []
        with patch.object(ship, "git_info", return_value=self._fake_git()), \
             patch.object(ship, "expected_tile_info", return_value=("front-range-data-v3", "a" * 64, "br-aaaaaaaaaa")), \
             patch.object(ship, "deploy_cloudflare_edge_from_head") as mock_edge, \
             patch.object(ship, "run_stream", side_effect=lambda cmd, **kw: streamed.append(cmd)):
            rc = ship.cmd_deploy(args)
        self.assertEqual(rc, 0)
        mock_edge.assert_called_once()
        self.assertEqual(streamed, [])

    def test_expected_style_document_uses_self_hosted_basemap_when_configured(self):
        doc = ship.expected_style_document(
            "dark",
            "br-1234567890",
            expected_pavement_ver="rp-abcdef1234",
            expected_basemap_ver="bm-0123456789",
        )
        self.assertIsNotNone(doc)
        self.assertEqual(
            doc["sources"]["openmaptiles"]["url"],
            "https://bike.lockdev.com/tiles/bm-0123456789/basemap/tilejson.json?fmt=mvt",
        )
        fallback_doc = ship.expected_style_document("dark", "br-1234567890")
        self.assertEqual(
            fallback_doc["sources"]["openmaptiles"]["url"],
            "https://tiles.openfreemap.org/planet",
        )


if __name__ == "__main__":
    unittest.main()
