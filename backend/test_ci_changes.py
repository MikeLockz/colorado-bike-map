import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools import ci_changes


def _completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=["git"], returncode=returncode, stdout=stdout, stderr=stderr)


class CiChangesClassificationTests(unittest.TestCase):
    def test_offline_tile_and_test_paths_skip_docker_and_routing(self):
        offline_only = [
            "backend/build_basemap.py",
            "backend/build_tiles.py",
            "backend/tile_generalization.py",
            "backend/minzoom_optimizer.py",
            "backend/tile_pipeline/osm_conflation.py",
            "backend/tile_pipeline/runner.py",
            "backend/sync_gis_data.py",
            "backend/sync_osm_data.py",
            "backend/sync_elevation_data.py",
            "backend/test_tile_pipeline.py",
            "backend/test_ship.py",
            "docs/HOSTING.md",
            "cloudflare/src/index.js",
            "cloudflare/wrangler.toml",
            "tools/fixtures/network_qc_baseline.json",
        ]
        result = ci_changes.classify_changed_files(offline_only)
        self.assertEqual(result, {"ios": False, "docker_images": False, "routing": False})

    def test_pmtiles_only_data_bundle_runs_docker_but_skips_routing(self):
        result = ci_changes.classify_changed_files(
            [
                "backend/data_bundle.json",
                "backend/map_styles/dark.json",
                "backend/tile_pipeline/compile_pmtiles.py",
                "cloudflare/wrangler.toml",
            ],
            data_bundle_non_pmtiles_changed=False,
        )
        self.assertEqual(result, {"ios": False, "docker_images": True, "routing": False})

    def test_gis_data_bundle_change_runs_docker_and_routing(self):
        result = ci_changes.classify_changed_files(
            ["backend/data_bundle.json"],
            data_bundle_non_pmtiles_changed=True,
        )
        self.assertEqual(result, {"ios": False, "docker_images": True, "routing": True})

    def test_frontend_and_pb_changes_run_docker_but_skip_routing(self):
        for path in ("frontend/app.js", "pb_migrations/123.js", "pb_hooks/auth.pb.js"):
            result = ci_changes.classify_changed_files([path])
            self.assertEqual(result, {"ios": False, "docker_images": True, "routing": False}, path)

    def test_backend_rust_and_nginx_changes_run_docker_and_routing(self):
        for path in (
            "backend/app.py",
            "backend/golden_routes.py",
            "rust/bike_routing_core/src/lib.rs",
            "deployment/nginx.conf",
            "Dockerfile.production",
            "tools/test_corridor_routes.py",
        ):
            result = ci_changes.classify_changed_files([path])
            self.assertEqual(result, {"ios": False, "docker_images": True, "routing": True}, path)

    def test_ios_and_checks_workflow_paths(self):
        self.assertEqual(
            ci_changes.classify_changed_files(["ios/ColoradoBikeMap/ColoradoBikeMap/Views/MainMapView.swift"]),
            {"ios": True, "docker_images": False, "routing": False},
        )
        self.assertEqual(
            ci_changes.classify_changed_files(["tools/test_household_oauth_core.py"]),
            {"ios": True, "docker_images": False, "routing": False},
        )
        for meta_path in (".github/workflows/checks.yml", "tools/ci_changes.py"):
            self.assertEqual(
                ci_changes.classify_changed_files([meta_path]),
                {"ios": True, "docker_images": True, "routing": True},
                meta_path,
            )


class CiChangesGraphKeyTests(unittest.TestCase):
    def _make_fake_repo(self, root: Path, pmtiles_sha: str, osm_sha: str, graph_cache_text: str = "v3"):
        (root / "backend").mkdir(parents=True, exist_ok=True)
        (root / "rust" / "bike_routing_core" / "src").mkdir(parents=True, exist_ok=True)
        (root / "rust" / "bike_routing_core" / "target" / "release").mkdir(parents=True, exist_ok=True)
        (root / "backend" / "data_bundle.json").write_text(
            json.dumps({
                "files": {
                    "bike-routes.pmtiles": pmtiles_sha,
                    "boulder_osm_data.json": osm_sha,
                },
                "pmtiles": {"sha256": pmtiles_sha, "tag": f"bike-tiles-{pmtiles_sha[:4]}"},
            }),
            encoding="utf-8",
        )
        (root / "backend" / "graph_cache.py").write_text(graph_cache_text, encoding="utf-8")
        (root / "rust" / "bike_routing_core" / "Cargo.toml").write_text('[package]\nname="core"\n', encoding="utf-8")
        (root / "rust" / "bike_routing_core" / "src" / "lib.rs").write_text("pub fn route() {}\n", encoding="utf-8")
        (root / "rust" / "bike_routing_core" / "target" / "release" / "artifact.so").write_bytes(b"ignored")

    def test_graph_key_ignores_pmtiles_and_rust_target_but_tracks_routing_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._make_fake_repo(repo, pmtiles_sha="1" * 64, osm_sha="a" * 64)
            key_initial = ci_changes.compute_graph_key(repo)

            # Updating only bike-routes.pmtiles and rust/target must keep identical graph_key.
            self._make_fake_repo(repo, pmtiles_sha="2" * 64, osm_sha="a" * 64)
            (repo / "rust" / "bike_routing_core" / "target" / "release" / "artifact.so").write_bytes(b"changed")
            self.assertEqual(ci_changes.compute_graph_key(repo), key_initial)

            # Updating OSM data hash must rotate graph_key.
            self._make_fake_repo(repo, pmtiles_sha="2" * 64, osm_sha="b" * 64)
            key_new_osm = ci_changes.compute_graph_key(repo)
            self.assertNotEqual(key_new_osm, key_initial)

            # Updating graph_cache.py must rotate graph_key.
            self._make_fake_repo(repo, pmtiles_sha="2" * 64, osm_sha="b" * 64, graph_cache_text="v4")
            key_new_cache = ci_changes.compute_graph_key(repo)
            self.assertNotEqual(key_new_cache, key_new_osm)

            # Updating Rust source must rotate graph_key.
            (repo / "rust" / "bike_routing_core" / "src" / "lib.rs").write_text("pub fn route() { 1 }\n", encoding="utf-8")
            self.assertNotEqual(ci_changes.compute_graph_key(repo), key_new_cache)

    def test_detect_ci_changes_workflow_dispatch_still_emits_graph_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._make_fake_repo(repo, pmtiles_sha="1" * 64, osm_sha="a" * 64)
            result = ci_changes.detect_ci_changes(event_name="workflow_dispatch", repo_root=repo)
            self.assertTrue(result["ios"])
            self.assertTrue(result["docker_images"])
            self.assertTrue(result["routing"])
            self.assertEqual(len(result["graph_key"]), 64)

    def test_detect_ci_changes_pmtiles_only_pr(self):
        old_bundle = json.dumps({"files": {"bike-routes.pmtiles": "1" * 64, "boulder_osm_data.json": "a" * 64}})
        new_bundle = json.dumps({"files": {"bike-routes.pmtiles": "2" * 64, "boulder_osm_data.json": "a" * 64}})

        def fake_git(args, *, repo_root=ci_changes.REPO_ROOT):
            if args[:2] == ["cat-file", "-e"]:
                return _completed()
            if args[:2] == ["diff", "--name-only"]:
                return _completed("backend/data_bundle.json\ncloudflare/wrangler.toml\n")
            if args == ["show", "aaa1111:backend/data_bundle.json"]:
                return _completed(old_bundle)
            if args == ["show", "HEAD:backend/data_bundle.json"]:
                return _completed(new_bundle)
            raise AssertionError(f"Unexpected git args: {args}")

        with patch.object(ci_changes, "run_git", side_effect=fake_git):
            result = ci_changes.detect_ci_changes(event_name="pull_request", pr_base_sha="aaa1111")
        self.assertFalse(result["ios"])
        self.assertTrue(result["docker_images"])
        self.assertFalse(result["routing"])
        self.assertEqual(len(result["graph_key"]), 64)


class CorridorRoutesParallelFetchTests(unittest.TestCase):
    def test_fetch_all_checks_preserves_order_and_isolates_errors(self):
        import time
        from tools import test_corridor_routes as tcr

        scenarios = [
            {"name": "slow-first", "start": (40.0, -105.2), "end": (40.1, -105.1)},
            {"name": "failing-second", "start": (40.0, -105.3), "end": (40.1, -105.0)},
            {"name": "fast-third", "start": (39.9, -105.1), "end": (39.95, -105.05)},
        ]

        def fake_post_route(api_base, start, end, waypoints=None, region="front_range", weights=None):
            if start == (40.0, -105.2):
                time.sleep(0.05)
                return {"id": "first"}
            if start == (40.0, -105.3):
                raise RuntimeError("boom")
            return {"id": "third"}

        with patch.object(tcr, "post_route", side_effect=fake_post_route), \
             patch.object(tcr, "fetch_bike_routes", return_value={"type": "FeatureCollection", "features": []}):
            outcomes, layer_outcome = tcr.fetch_all_checks(
                "http://example.invalid/api",
                scenarios,
                include_layers=True,
                workers=4,
            )

        self.assertEqual(len(outcomes), 3)
        self.assertEqual(outcomes[0], ({"id": "first"}, None))
        self.assertIsNone(outcomes[1][0])
        self.assertIsInstance(outcomes[1][1], RuntimeError)
        self.assertEqual(outcomes[2], ({"id": "third"}, None))
        self.assertEqual(layer_outcome, ({"type": "FeatureCollection", "features": []}, None))


if __name__ == "__main__":
    unittest.main()
