#!/usr/bin/env python3
"""Compute GitHub Actions path-filter outputs and routing graph cache key.

Outputs written to $GITHUB_OUTPUT (when set) and echoed to stdout:
  - ios: "true" | "false"
  - docker_images: "true" | "false"
  - routing: "true" | "false"
  - graph_key: SHA-256 hex digest of routing graph inputs (excluding bike-routes.pmtiles)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

OFFLINE_BACKEND_EXACT_PATHS = frozenset({
    "backend/build_basemap.py",
    "backend/build_tiles.py",
    "backend/tile_generalization.py",
    "backend/minzoom_optimizer.py",
    "backend/sync_gis_data.py",
    "backend/sync_osm_data.py",
    "backend/sync_elevation_data.py",
})

IOS_EXACT_PATHS = frozenset({
    "tools/test_household_oauth_core.py",
    ".github/workflows/checks.yml",
    "tools/ci_changes.py",
})

DOCKER_EXACT_PATHS = frozenset({
    ".dockerignore",
    ".github/workflows/checks.yml",
    ".github/workflows/release.yml",
    "tools/ci_changes.py",
    "tools/data_bundle.py",
    "tools/test_production_compose.py",
    "tools/test_household_oidc_runtime.py",
    "tools/test_corridor_routes.py",
})

DOCKER_PREFIXES = (
    "frontend/",
    "rust/",
    "pb_migrations/",
    "pb_hooks/",
    "deployment/",
    "Dockerfile",
    "tools/fixtures/",
)

ROUTING_EXACT_PATHS = frozenset({
    "Dockerfile.production",
    "Dockerfile.frontend",
    ".github/workflows/checks.yml",
    ".github/workflows/release.yml",
    "tools/ci_changes.py",
    "tools/data_bundle.py",
    "tools/test_production_compose.py",
    "tools/test_corridor_routes.py",
})

ROUTING_PREFIXES = (
    "rust/",
    "deployment/",
)

_COMPOSE_RE = re.compile(r"compose.*\.yml$")
_REQUIREMENTS_RE = re.compile(r"^requirements.*\.txt$")
_ZERO_SHA = "0" * 40
PMTILES_BUNDLE_FILENAMES = frozenset({"bike-routes.pmtiles", "road-pavement.pmtiles"})


def normalize_repo_path(path: str) -> str:
    normalized = path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def is_offline_backend_path(path: str) -> bool:
    normalized = normalize_repo_path(path)
    if normalized in OFFLINE_BACKEND_EXACT_PATHS:
        return True
    if normalized.startswith("backend/tile_pipeline/"):
        return True
    if normalized.startswith("backend/"):
        base = os.path.basename(normalized)
        if base.startswith("test_") and base.endswith(".py"):
            return True
    return False


def is_ios_path(path: str) -> bool:
    normalized = normalize_repo_path(path)
    if not normalized:
        return False
    return normalized.startswith("ios/") or normalized in IOS_EXACT_PATHS


def is_docker_images_path(path: str) -> bool:
    normalized = normalize_repo_path(path)
    if not normalized:
        return False
    if normalized in DOCKER_EXACT_PATHS:
        return True
    if normalized == "tools/fixtures/network_qc_baseline.json":
        return False
    if normalized.startswith(DOCKER_PREFIXES):
        return True
    if _COMPOSE_RE.search(normalized) or _REQUIREMENTS_RE.match(normalized):
        return True
    if normalized == "backend/data_bundle.json" or normalized.startswith("backend/map_styles/"):
        return True
    if normalized.startswith("backend/"):
        return not is_offline_backend_path(normalized)
    return False


def is_routing_path(path: str, *, data_bundle_non_pmtiles_changed: bool | None = None) -> bool:
    normalized = normalize_repo_path(path)
    if not normalized:
        return False
    if normalized in ROUTING_EXACT_PATHS:
        return True
    if normalized.startswith(ROUTING_PREFIXES):
        return True
    if _REQUIREMENTS_RE.match(normalized):
        return True
    if normalized == "backend/data_bundle.json":
        return True if data_bundle_non_pmtiles_changed is None else bool(data_bundle_non_pmtiles_changed)
    if normalized.startswith("backend/map_styles/"):
        return False
    if normalized.startswith("backend/"):
        return not is_offline_backend_path(normalized)
    return False


def compute_graph_key(repo_root: Path = REPO_ROOT) -> str:
    """Hash all routing graph inputs while ignoring bike-routes.pmtiles changes."""
    digest = hashlib.sha256()

    bundle_path = repo_root / "backend" / "data_bundle.json"
    digest.update(b"data_bundle_non_pmtiles\0")
    if bundle_path.is_file():
        raw = bundle_path.read_bytes()
        try:
            parsed = json.loads(raw.decode("utf-8"))
            files = parsed.get("files") if isinstance(parsed, dict) else None
            if isinstance(files, dict):
                non_pmtiles = {k: v for k, v in files.items() if k not in PMTILES_BUNDLE_FILENAMES}
                canonical = json.dumps(non_pmtiles, sort_keys=True, separators=(",", ":")).encode("utf-8")
                digest.update(canonical)
            else:
                digest.update(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            digest.update(raw)
    digest.update(b"\0")

    graph_cache_path = repo_root / "backend" / "graph_cache.py"
    digest.update(b"backend/graph_cache.py\0")
    if graph_cache_path.is_file():
        digest.update(graph_cache_path.read_bytes())
    digest.update(b"\0")

    rust_root = repo_root / "rust" / "bike_routing_core"
    if rust_root.is_dir():
        rust_files: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(rust_root):
            dirnames[:] = sorted(d for d in dirnames if d != "target")
            for filename in sorted(filenames):
                rust_files.append(Path(dirpath) / filename)
        rust_files.sort(key=lambda p: p.relative_to(repo_root).as_posix())
        for file_path in rust_files:
            rel = file_path.relative_to(repo_root).as_posix().encode("utf-8")
            digest.update(rel)
            digest.update(b"\0")
            digest.update(file_path.read_bytes())
            digest.update(b"\0")

    return digest.hexdigest()


def run_git(args: list[str], *, repo_root: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )


def data_bundle_non_pmtiles_changed(base_sha: str, head_ref: str = "HEAD", *, repo_root: Path = REPO_ROOT) -> bool:
    """Return True if any non-PMTiles entry in backend/data_bundle.json['files'] changed."""
    old_res = run_git(["show", f"{base_sha}:backend/data_bundle.json"], repo_root=repo_root)
    new_res = run_git(["show", f"{head_ref}:backend/data_bundle.json"], repo_root=repo_root)
    if old_res.returncode != 0 or new_res.returncode != 0:
        return True
    try:
        old_files = json.loads(old_res.stdout).get("files")
        new_files = json.loads(new_res.stdout).get("files")
    except (json.JSONDecodeError, AttributeError):
        return True
    if not isinstance(old_files, dict) or not isinstance(new_files, dict):
        return True
    old_non_pmtiles = {k: v for k, v in old_files.items() if k not in PMTILES_BUNDLE_FILENAMES}
    new_non_pmtiles = {k: v for k, v in new_files.items() if k not in PMTILES_BUNDLE_FILENAMES}
    return old_non_pmtiles != new_non_pmtiles


def classify_changed_files(
    changed_files: list[str],
    *,
    data_bundle_non_pmtiles_changed: bool | None = None,
) -> dict[str, bool]:
    normalized = [normalize_repo_path(p) for p in changed_files if normalize_repo_path(p)]
    ios = any(is_ios_path(p) for p in normalized)
    docker_images = any(is_docker_images_path(p) for p in normalized)
    routing = any(
        is_routing_path(p, data_bundle_non_pmtiles_changed=data_bundle_non_pmtiles_changed)
        for p in normalized
    )
    return {
        "ios": ios,
        "docker_images": docker_images,
        "routing": routing,
    }


def detect_ci_changes(
    *,
    event_name: str,
    pr_base_sha: str = "",
    push_before_sha: str = "",
    repo_root: Path = REPO_ROOT,
) -> dict[str, object]:
    graph_key = compute_graph_key(repo_root)

    if event_name == "workflow_dispatch":
        return {
            "ios": True,
            "docker_images": True,
            "routing": True,
            "graph_key": graph_key,
            "reason": "workflow_dispatch: running all jobs",
            "changed_files": [],
        }

    base_sha = ""
    if event_name == "pull_request":
        base_sha = pr_base_sha.strip()
    elif event_name == "push":
        base_sha = push_before_sha.strip()

    if not base_sha or base_sha == _ZERO_SHA:
        return {
            "ios": True,
            "docker_images": True,
            "routing": True,
            "graph_key": graph_key,
            "reason": f"Missing or zero base SHA ({base_sha}); running all jobs",
            "changed_files": [],
        }

    if run_git(["cat-file", "-e", f"{base_sha}^{{commit}}"], repo_root=repo_root).returncode != 0:
        return {
            "ios": True,
            "docker_images": True,
            "routing": True,
            "graph_key": graph_key,
            "reason": f"Base commit {base_sha} not in history; running all jobs",
            "changed_files": [],
        }

    diff_res = run_git(["diff", "--name-only", base_sha, "HEAD"], repo_root=repo_root)
    if diff_res.returncode != 0:
        return {
            "ios": True,
            "docker_images": True,
            "routing": True,
            "graph_key": graph_key,
            "reason": f"git diff failed for {base_sha[:7]}..HEAD; running all jobs",
            "changed_files": [],
        }

    changed_files = [line.strip() for line in diff_res.stdout.splitlines() if line.strip()]
    bundle_non_pmtiles_changed: bool | None = None
    if "backend/data_bundle.json" in [normalize_repo_path(p) for p in changed_files]:
        bundle_non_pmtiles_changed = data_bundle_non_pmtiles_changed(base_sha, "HEAD", repo_root=repo_root)

    flags = classify_changed_files(
        changed_files,
        data_bundle_non_pmtiles_changed=bundle_non_pmtiles_changed,
    )
    return {
        **flags,
        "graph_key": graph_key,
        "reason": f"Changed files since {base_sha[:7]}",
        "changed_files": changed_files,
    }


def _bool_str(val: object) -> str:
    return "true" if bool(val) else "false"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Detect changed CI scopes and routing graph cache key")
    parser.add_argument("--event-name", default=os.environ.get("EVENT_NAME", ""))
    parser.add_argument("--pr-base-sha", default=os.environ.get("PR_BASE_SHA", ""))
    parser.add_argument("--push-before-sha", default=os.environ.get("PUSH_BEFORE_SHA", ""))
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    args = parser.parse_args(argv)

    result = detect_ci_changes(
        event_name=args.event_name,
        pr_base_sha=args.pr_base_sha,
        push_before_sha=args.push_before_sha,
    )

    print(result["reason"])
    for path in result["changed_files"]:
        print(f"  {path}")

    outputs = {
        "ios": _bool_str(result["ios"]),
        "docker_images": _bool_str(result["docker_images"]),
        "routing": _bool_str(result["routing"]),
        "graph_key": str(result["graph_key"]),
    }
    print(
        "Path filter result: "
        f"ios={outputs['ios']} docker_images={outputs['docker_images']} "
        f"routing={outputs['routing']} graph_key={outputs['graph_key'][:12]}"
    )

    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            for key, value in outputs.items():
                handle.write(f"{key}={value}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
