#!/usr/bin/env python3
"""Repeatable release, deployment, and verification CLI for Colorado Bike Map.

Usage:
  python3 tools/ship.py status               # Inspect sync status across git, data, edge, prod, local, and iOS
  python3 tools/ship.py deploy               # Ship pushed main -> apps host + Cloudflare Edge + verify live
  python3 tools/ship.py deploy --auto        # Ship Edge, and skip apps host if only tiles/styles/edge/docs/iOS changed
  python3 tools/ship.py deploy --edge-only   # Ship Cloudflare Edge only (alias for --skip-apps)
  python3 tools/ship.py deploy --local --sim # Also refresh local Docker and rebuild/launch iOS Simulator
  python3 tools/ship.py ios-sim              # Build, install, and launch the iOS app on iPhone 17 Pro Simulator

This replaces the manual multi-step checklist whenever map tiles, styles, web, backend, or iOS change.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_SLUG = "MikeLockz/colorado-bike-map"
DATA_BUNDLE_PATH = REPO_ROOT / "backend" / "data_bundle.json"
LOCAL_PMTILES_PATH = REPO_ROOT / "backend" / "bike-routes.pmtiles"
LOCAL_PAVEMENT_PMTILES_PATH = REPO_ROOT / "backend" / "road-pavement.pmtiles"
LOCAL_BASEMAP_PMTILES_PATH = REPO_ROOT / "backend" / "basemap.pmtiles"
PMTILES_BUNDLE_FILENAMES = frozenset({"bike-routes.pmtiles", "road-pavement.pmtiles"})
PROD_ORIGIN = "https://bike.lockdev.com"
LOCAL_ORIGIN = "http://localhost:8081"
IOS_PROJECT = REPO_ROOT / "ios" / "ColoradoBikeMap" / "ColoradoBikeMap.xcodeproj"
IOS_SCHEME = "ColoradoBikeMap"
DEFAULT_SIMULATOR = "iPhone 17 Pro"

# Offline data/tile-generation scripts under backend/ that do not affect the
# lockdev-apps Flask/Rust/PocketBase runtime containers in production.
NON_RUNTIME_BACKEND_FILES = frozenset({
    "backend/build_basemap.py",
    "backend/build_tiles.py",
    "backend/tile_generalization.py",
    "backend/minzoom_optimizer.py",
    "backend/sync_gis_data.py",
    "backend/sync_osm_data.py",
    "backend/sync_elevation_data.py",
})

APPS_RUNTIME_EXACT_PATHS = frozenset({
    "compose.production.yml",
    "requirements.production.txt",
    ".dockerignore",
    "tools/data_bundle.py",
})

APPS_RUNTIME_PREFIXES = (
    "rust/",
    "pb_migrations/",
    "pb_hooks/",
    "deployment/",
    "Dockerfile",
)


def run_capture(cmd: list[str], *, cwd: Path = REPO_ROOT, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=check)


def run_stream(cmd: list[str], *, cwd: Path = REPO_ROOT, dry_run: bool = False) -> None:
    printable = " ".join(cmd)
    print(f"$ {printable}", flush=True)
    if dry_run:
        return
    subprocess.run(cmd, cwd=cwd, check=True)


def http_get_json(url: str, timeout: float = 8.0) -> tuple[int | None, dict[str, str], dict | None]:
    req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMap-ShipCLI/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                parsed = None
            return resp.status, headers, parsed
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, headers, None
    except Exception:
        return None, {}, None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def expected_tile_info() -> tuple[str, str, str]:
    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    bundle_tag = bundle.get("tag", "")
    pmtiles_sha = (bundle.get("files") or {}).get("bike-routes.pmtiles", "")
    tile_version = f"br-{pmtiles_sha[:10]}" if pmtiles_sha else "unknown"
    return bundle_tag, pmtiles_sha, tile_version


def expected_pavement_tile_info() -> tuple[str | None, str | None]:
    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    pave_sha = (bundle.get("files") or {}).get("road-pavement.pmtiles")
    if not pave_sha:
        return None, None
    return str(pave_sha), f"rp-{str(pave_sha)[:10]}"


def expected_pmtiles_release_tag() -> str | None:
    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    pmtiles = bundle.get("pmtiles")
    if isinstance(pmtiles, dict) and pmtiles.get("tag"):
        return str(pmtiles["tag"])
    return None


def expected_pavement_release_tag() -> str | None:
    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    pmtiles = bundle.get("road_pavement_pmtiles")
    if isinstance(pmtiles, dict) and pmtiles.get("tag"):
        return str(pmtiles["tag"])
    return None


def expected_basemap_tile_info() -> tuple[str | None, str | None]:
    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    basemap = bundle.get("basemap_pmtiles")
    if not isinstance(basemap, dict):
        return None, None
    bm_sha = basemap.get("sha256")
    if not bm_sha:
        return None, None
    return str(bm_sha), f"bm-{str(bm_sha)[:10]}"


def expected_basemap_release_tag() -> str | None:
    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    basemap = bundle.get("basemap_pmtiles")
    if isinstance(basemap, dict) and basemap.get("tag"):
        return str(basemap["tag"])
    return None


def _data_bundle_non_pmtiles_changed(deployed_sha: str, head_sha: str) -> bool:
    """Return True if any non-PMTiles routing/GIS file changed in backend/data_bundle.json."""
    old_res = run_capture(["git", "show", f"{deployed_sha}:backend/data_bundle.json"])
    new_res = run_capture(["git", "show", f"{head_sha}:backend/data_bundle.json"])
    if old_res.returncode != 0 or new_res.returncode != 0:
        return True
    try:
        old_files = (json.loads(old_res.stdout).get("files") or {})
        new_files = (json.loads(new_res.stdout).get("files") or {})
    except (json.JSONDecodeError, AttributeError):
        return True
    old_non_pmtiles = {k: v for k, v in old_files.items() if k not in PMTILES_BUNDLE_FILENAMES}
    new_non_pmtiles = {k: v for k, v in new_files.items() if k not in PMTILES_BUNDLE_FILENAMES}
    return old_non_pmtiles != new_non_pmtiles


def is_apps_runtime_path(path: str, *, data_bundle_runtime_changed: bool | None = None) -> bool:
    """Return True if a repo-relative path impacts the lockdev-apps runtime containers."""
    normalized = path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized:
        return False
    if normalized in APPS_RUNTIME_EXACT_PATHS:
        return True
    if any(normalized.startswith(prefix) for prefix in APPS_RUNTIME_PREFIXES):
        return True
    if normalized == "backend/data_bundle.json":
        return True if data_bundle_runtime_changed is None else bool(data_bundle_runtime_changed)
    if normalized.startswith("backend/"):
        if normalized in NON_RUNTIME_BACKEND_FILES:
            return False
        if normalized.startswith("backend/map_styles/") or normalized.startswith("backend/tile_pipeline/"):
            return False
        base = os.path.basename(normalized)
        if base.startswith("test_") and base.endswith(".py"):
            return False
        return True
    return False


def apps_runtime_changed_since(deployed_sha: str | None, head_sha: str) -> tuple[bool, list[str]]:
    """Inspect git diff between deployed_sha and head_sha to detect lockdev-apps runtime changes.

    Returns ``(changed, matching_paths)``. Fails safe to ``(True, [...])`` when the
    deployed revision is unknown or unreachable in local git history.
    """
    if not deployed_sha:
        return True, ["<unknown deployed revision>"]
    if deployed_sha == head_sha:
        return False, []
    diff_res = run_capture(["git", "diff", "--name-only", f"{deployed_sha}..{head_sha}"])
    if diff_res.returncode != 0:
        return True, [f"<git diff unavailable for {deployed_sha[:7]}..{head_sha[:7]}>"]

    changed_files = [line.strip() for line in diff_res.stdout.splitlines() if line.strip()]
    data_bundle_changed: bool | None = None
    if "backend/data_bundle.json" in changed_files:
        data_bundle_changed = _data_bundle_non_pmtiles_changed(deployed_sha, head_sha)

    runtime_paths = [
        path for path in changed_files
        if is_apps_runtime_path(path, data_bundle_runtime_changed=data_bundle_changed)
    ]
    return bool(runtime_paths), runtime_paths


def git_info() -> dict[str, object]:
    branch = run_capture(["git", "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    head = run_capture(["git", "rev-parse", "HEAD"]).stdout.strip()
    origin_main = run_capture(["git", "rev-parse", "origin/main"]).stdout.strip()
    dirty_lines = [
        line for line in run_capture(["git", "status", "--porcelain"]).stdout.splitlines() if line.strip()
    ]
    ios_commit_ts_raw = run_capture(["git", "log", "-1", "--format=%ct", "--", "ios/"]).stdout.strip()
    ios_commit_sha = run_capture(["git", "log", "-1", "--format=%h", "--", "ios/"]).stdout.strip()
    return {
        "branch": branch,
        "head": head,
        "head_short": head[:7],
        "origin_main": origin_main,
        "pushed": bool(head and head == origin_main),
        "dirty_files": dirty_lines,
        "ios_commit_ts": int(ios_commit_ts_raw) if ios_commit_ts_raw.isdigit() else 0,
        "ios_commit_sha": ios_commit_sha,
    }


def latest_ios_build_mtime(sdk_dir: str) -> float | None:
    derived_root = Path.home() / "Library" / "Developer" / "Xcode" / "DerivedData"
    if not derived_root.exists():
        return None
    candidates = list(derived_root.glob(f"ColoradoBikeMap-*/Build/Products/Debug-{sdk_dir}/ColoradoBikeMap.app"))
    if not candidates:
        return None
    return max(c.stat().st_mtime for c in candidates)


def format_ts(ts: float | None) -> str:
    if not ts:
        return "never"
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def github_release_exists(tag: str) -> bool:
    res = run_capture(["gh", "release", "view", tag, "--repo", REPO_SLUG])
    return res.returncode == 0


def expected_style_document(
    theme: str,
    expected_ver: str,
    origin: str = PROD_ORIGIN,
    expected_pavement_ver: str | None = None,
    expected_basemap_ver: str | None = None,
) -> dict | None:
    """Build the expected rendered MapLibre style JSON for HEAD's template and tile versions."""
    template_path = REPO_ROOT / "backend" / "map_styles" / f"{theme}.json"
    if not template_path.exists():
        return None
    style = json.loads(template_path.read_text(encoding="utf-8"))
    sources = style.get("sources") or {}
    if "openmaptiles" in sources:
        sources["openmaptiles"]["url"] = (
            f"{origin}/tiles/{expected_basemap_ver}/basemap/tilejson.json?fmt=mvt"
            if expected_basemap_ver
            else "https://tiles.openfreemap.org/planet"
        )
    if "bike-routes" in sources:
        sources["bike-routes"]["url"] = f"{origin}/tiles/{expected_ver}/bike-routes/tilejson.json?fmt=mvt"
    if "road-pavement" in sources:
        pave_ver = expected_pavement_ver or "unavailable"
        sources["road-pavement"]["url"] = f"{origin}/tiles/{pave_ver}/road-pavement/tilejson.json?fmt=mvt"
    style["sources"] = sources
    if style.get("sprite") == "{{SPRITE_URL}}":
        style["sprite"] = f"{origin}/map-sprites/cbm"
    return style


def latest_deployed_apps_sha() -> str | None:
    """Return the most recent SHA successfully deployed via deploy-apps.yml (best-effort)."""
    res = run_capture(
        [
            "gh",
            "run",
            "list",
            "--repo",
            REPO_SLUG,
            "--workflow",
            "deploy-apps.yml",
            "--status",
            "success",
            "--limit",
            "1",
            "--json",
            "databaseId,headSha,createdAt",
        ]
    )
    if res.returncode != 0:
        return None
    runs = json.loads(res.stdout or "[]")
    if not runs:
        return None
    return str(runs[0].get("headSha") or "") or None


def print_status(*, strict: bool = False) -> int:
    g = git_info()
    bundle_tag, expected_sha, expected_ver = expected_tile_info()
    expected_pave_sha, expected_pave_ver = expected_pavement_tile_info()
    expected_basemap_sha, expected_basemap_ver = expected_basemap_tile_info()

    local_pmtiles_ver = "missing"
    if LOCAL_PMTILES_PATH.exists():
        local_pmtiles_ver = f"br-{sha256_file(LOCAL_PMTILES_PATH)[:10]}"
    local_pave_ver = "missing"
    if LOCAL_PAVEMENT_PMTILES_PATH.exists():
        local_pave_ver = f"rp-{sha256_file(LOCAL_PAVEMENT_PMTILES_PATH)[:10]}"
    local_basemap_ver = "missing"
    if LOCAL_BASEMAP_PMTILES_PATH.exists():
        local_basemap_ver = f"bm-{sha256_file(LOCAL_BASEMAP_PMTILES_PATH)[:10]}"

    cf_check = run_capture([sys.executable, str(REPO_ROOT / "cloudflare" / "build_styles.py"), "--check"])
    styles_synced = cf_check.returncode == 0

    data_release_ok = github_release_exists(bundle_tag) if bundle_tag else False
    pmtiles_tag = expected_pmtiles_release_tag()
    pmtiles_release_ok = github_release_exists(pmtiles_tag) if pmtiles_tag else True
    pave_tag = expected_pavement_release_tag()
    pave_release_ok = github_release_exists(pave_tag) if pave_tag else True
    basemap_tag = expected_basemap_release_tag()
    basemap_release_ok = github_release_exists(basemap_tag) if basemap_tag else True
    apps_release_tag = f"apps-{g['head']}"
    apps_release_ok = github_release_exists(apps_release_tag)

    edge_status, _, edge_health = http_get_json(f"{PROD_ORIGIN}/edge-health")
    edge_ver = (edge_health or {}).get("active_version") if edge_status == 200 else None
    edge_pave_ver = (edge_health or {}).get("active_pavement_version") if edge_status == 200 else None
    edge_basemap_ver = (edge_health or {}).get("active_basemap_version") if edge_status == 200 else None
    edge_style_status, edge_style_headers, edge_dark_style = http_get_json(f"{PROD_ORIGIN}/map-styles/dark.json")
    edge_etag = edge_style_headers.get("etag") if edge_style_status == 200 else None
    expected_style_kwargs: dict[str, str] = {}
    if expected_pave_ver:
        expected_style_kwargs["expected_pavement_ver"] = expected_pave_ver
    if expected_basemap_ver:
        expected_style_kwargs["expected_basemap_ver"] = expected_basemap_ver
    expected_dark_style = expected_style_document("dark", expected_ver, **expected_style_kwargs)
    edge_style_matches = (
        edge_style_status == 200
        and isinstance(edge_dark_style, dict)
        and expected_dark_style is not None
        and edge_dark_style == expected_dark_style
    )

    prod_cfg_status, _, prod_cfg = http_get_json(f"{PROD_ORIGIN}/api/config")
    prod_apps_ver = ((prod_cfg or {}).get("tile_versions") or {}).get("bike_routes") if prod_cfg_status == 200 else None
    deployed_apps_sha = latest_deployed_apps_sha()
    deployed_apps_matches_head = bool(deployed_apps_sha and deployed_apps_sha == g["head"])
    apps_runtime_changed, apps_runtime_paths = apps_runtime_changed_since(deployed_apps_sha, str(g["head"]))
    edge_pave_ok = (not expected_pave_ver) or (edge_pave_ver == expected_pave_ver)
    edge_basemap_ok = (not expected_basemap_ver) or (edge_basemap_ver == expected_basemap_ver)
    edge_live_on_head = edge_ver == expected_ver and edge_pave_ok and edge_basemap_ok and edge_style_matches
    apps_lag_non_runtime_only = (
        prod_cfg_status == 200
        and bool(deployed_apps_sha)
        and not apps_runtime_changed
        and edge_live_on_head
    )

    local_style_status, local_style_headers, local_style = http_get_json(f"{LOCAL_ORIGIN}/map-styles/dark.json")
    local_ver = None
    if local_style_status == 200:
        local_ver = local_style_headers.get("x-bike-tile-version")
        if not local_ver and isinstance(local_style, dict):
            url = ((local_style.get("sources") or {}).get("bike-routes") or {}).get("url", "")
            parts = url.split("/tiles/")
            if len(parts) == 2:
                local_ver = parts[1].split("/")[0]

    sim_mtime = latest_ios_build_mtime("iphonesimulator")
    dev_mtime = latest_ios_build_mtime("iphoneos")
    ios_commit_ts = int(g["ios_commit_ts"])

    problems: list[str] = []

    def row(name: str, ok: bool | None, detail: str) -> None:
        icon = "OK  " if ok is True else ("WARN" if ok is None else "DIFF")
        print(f"[{icon}] {name:<22} {detail}")
        if ok is False:
            problems.append(f"{name}: {detail}")

    print(f"Colorado Bike Map Ship Status (target tile version: {expected_ver}, bundle: {bundle_tag})\n")
    row(
        "git main",
        bool(g["branch"] == "main" and g["pushed"]),
        f"branch={g['branch']} HEAD={g['head_short']} pushed={g['pushed']} dirty={len(g['dirty_files'])}",
    )
    local_pave_ok = (not expected_pave_ver) or (local_pave_ver == expected_pave_ver)
    local_basemap_ok = (not expected_basemap_ver) or (local_basemap_ver == expected_basemap_ver)
    pave_disk_detail = f" pave_disk={local_pave_ver} pave_expected={expected_pave_ver}" if expected_pave_ver else ""
    basemap_disk_detail = (
        f" basemap_disk={local_basemap_ver} basemap_expected={expected_basemap_ver}"
        if expected_basemap_ver
        else ""
    )
    row(
        "local pmtiles/styles",
        local_pmtiles_ver == expected_ver and local_pave_ok and local_basemap_ok and styles_synced,
        f"disk={local_pmtiles_ver} expected={expected_ver}{pave_disk_detail}{basemap_disk_detail} cf_styles_sync={styles_synced}",
    )
    data_release_detail = f"{bundle_tag} ({'published' if data_release_ok else 'MISSING'})"
    if pmtiles_tag:
        data_release_detail += f" + pmtiles {pmtiles_tag} ({'published' if pmtiles_release_ok else 'MISSING'})"
    if pave_tag:
        data_release_detail += f" + pavement {pave_tag} ({'published' if pave_release_ok else 'MISSING'})"
    if basemap_tag:
        data_release_detail += f" + basemap {basemap_tag} ({'published' if basemap_release_ok else 'MISSING'})"
    row(
        "github data release",
        data_release_ok and pmtiles_release_ok and pave_release_ok and basemap_release_ok,
        data_release_detail,
    )
    apps_release_status: bool | None = True if apps_release_ok else (None if apps_lag_non_runtime_only else False)
    apps_release_note = "published" if apps_release_ok else (
        "not required (non-runtime/tile-only commits ahead)" if apps_lag_non_runtime_only else "NOT PUBLISHED"
    )
    row(
        "github app release",
        apps_release_status,
        f"{apps_release_tag[:17]}... ({apps_release_note})",
    )
    basemap_edge_detail = (
        f" basemap={edge_basemap_ver or 'none'} expected_basemap={expected_basemap_ver}"
        if expected_basemap_ver
        else ""
    )
    row(
        "cloudflare edge",
        edge_live_on_head,
        f"tiles={edge_ver or 'unreachable'} expected={expected_ver}{basemap_edge_detail} style_match={edge_style_matches} dark_etag={edge_etag or 'n/a'}",
    )
    apps_fully_synced = prod_apps_ver == expected_ver and deployed_apps_matches_head
    apps_status: bool | None = True if apps_fully_synced else (None if apps_lag_non_runtime_only else False)
    apps_detail = (
        f"tiles={prod_apps_ver or 'unreachable'} expected={expected_ver} "
        f"deployed_sha={(deployed_apps_sha or 'unknown')[:7]} head={g['head_short']}"
    )
    if not apps_fully_synced and apps_lag_non_runtime_only:
        apps_detail += " (non-runtime/tile-only commits ahead; Cloudflare Edge live on HEAD)"
    elif not apps_fully_synced and apps_runtime_changed and apps_runtime_paths:
        preview = ", ".join(apps_runtime_paths[:3])
        if len(apps_runtime_paths) > 3:
            preview += ", ..."
        apps_detail += f" (runtime changes: {preview})"
    row(
        "prod apps host",
        apps_status,
        apps_detail,
    )
    row(
        "local docker (:8081)",
        True if local_ver == expected_ver else None,
        f"live={local_ver or 'stopped'} expected={expected_ver}",
    )
    sim_fresh = bool(sim_mtime and sim_mtime >= ios_commit_ts)
    dev_fresh = bool(dev_mtime and dev_mtime >= ios_commit_ts)
    row(
        "ios simulator build",
        True if sim_fresh else None,
        f"built={format_ts(sim_mtime)} latest_ios_commit={g['ios_commit_sha']} ({format_ts(ios_commit_ts)})",
    )
    row(
        "ios device build",
        True if dev_fresh else None,
        f"built={format_ts(dev_mtime)} latest_ios_commit={g['ios_commit_sha']} ({format_ts(ios_commit_ts)})",
    )

    if strict and problems:
        print("\nOut-of-sync production items:")
        for p in problems:
            print(f"  - {p}")
        return 1
    return 0


def wait_for_workflow_run(
    workflow_file: str,
    *,
    match_head_sha: str | None = None,
    dispatched_after: float,
    timeout_s: int = 1800,
) -> int:
    """Locate the newly dispatched workflow run and watch it to completion."""
    deadline = time.time() + 120
    run_id: int | None = None
    while time.time() < deadline:
        res = run_capture(
            [
                "gh",
                "run",
                "list",
                "--repo",
                REPO_SLUG,
                "--workflow",
                workflow_file,
                "--limit",
                "10",
                "--json",
                "databaseId,headSha,createdAt,status,conclusion,event",
            ],
            check=True,
        )
        runs = json.loads(res.stdout or "[]")
        for r in runs:
            created = datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")).timestamp()
            if r.get("event") != "workflow_dispatch" or created < dispatched_after - 15:
                continue
            if match_head_sha and r.get("headSha") != match_head_sha:
                continue
            run_id = int(r["databaseId"])
            break
        if run_id is not None:
            break
        time.sleep(2)

    if run_id is None:
        sys.exit(f"Error: could not find newly dispatched {workflow_file} run (match_head_sha={match_head_sha})")

    print(f"Watching {workflow_file} run {run_id}...", flush=True)
    subprocess.run(
        ["gh", "run", "watch", str(run_id), "--repo", REPO_SLUG, "--exit-status"],
        cwd=REPO_ROOT,
        check=True,
        timeout=timeout_s,
    )
    return run_id


def wait_for_ci_checks(head_sha: str) -> None:
    """Wait until required checks on HEAD succeed (so release.yml passes exact-source checks)."""
    print(f"Checking CI status on {head_sha[:7]}...", flush=True)
    deadline = time.time() + 1200
    while time.time() < deadline:
        res = run_capture(
            [
                "gh",
                "run",
                "list",
                "--repo",
                REPO_SLUG,
                "--commit",
                head_sha,
                "--json",
                "databaseId,workflowName,status,conclusion",
            ],
            check=True,
        )
        runs = json.loads(res.stdout or "[]")
        required = {
            "Application checks": None,
            "Service access policy": None,
        }
        for r in runs:
            wf = r.get("workflowName")
            if wf in required and required[wf] is None:
                required[wf] = r

        missing = [k for k, v in required.items() if v is None]
        if missing:
            print(f"Waiting for CI workflows to register: {', '.join(missing)}...", flush=True)
            time.sleep(5)
            continue

        failed = [
            f"{k} ({v.get('conclusion')})"
            for k, v in required.items()
            if v.get("status") == "completed" and v.get("conclusion") != "success"
        ]
        if failed:
            sys.exit(f"Error: required CI checks failed on {head_sha[:7]}: {', '.join(failed)}")

        pending = [k for k, v in required.items() if v.get("status") != "completed"]
        if not pending:
            print(f"CI checks green on {head_sha[:7]}.", flush=True)
            return

        print(f"Waiting for CI checks to finish: {', '.join(pending)}...", flush=True)
        time.sleep(5)

    sys.exit(f"Error: timed out waiting for CI checks on {head_sha[:7]}")


def deploy_local_docker(*, dry_run: bool = False) -> None:
    run_stream(
        [
            "docker",
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.dev.yml",
            "up",
            "-d",
            "--build",
            "--force-recreate",
            "colorado-bike-map-backend",
            "colorado-bike-map-frontend",
        ],
        dry_run=dry_run,
    )
    if dry_run:
        return
    print("Waiting for local backend health (http://localhost:8081/api/health)...", flush=True)
    deadline = time.time() + 180
    while time.time() < deadline:
        status, _, _ = http_get_json(f"{LOCAL_ORIGIN}/api/health", timeout=4.0)
        if status == 200:
            print("Local Docker stack healthy.", flush=True)
            return
        time.sleep(2)
    sys.exit("Error: local Docker backend did not become healthy within 180s.")


def build_and_launch_ios_simulator(simulator: str = DEFAULT_SIMULATOR, *, dry_run: bool = False) -> None:
    run_stream(
        [
            "xcodebuild",
            "-project",
            str(IOS_PROJECT),
            "-scheme",
            IOS_SCHEME,
            "-configuration",
            "Debug",
            "-destination",
            f"platform=iOS Simulator,name={simulator}",
            "SDK_STAT_CACHE_ENABLE=NO",
            "build",
        ],
        dry_run=dry_run,
    )
    if dry_run:
        return

    # Locate built .app bundle from build settings
    settings = run_capture(
        [
            "xcodebuild",
            "-project",
            str(IOS_PROJECT),
            "-scheme",
            IOS_SCHEME,
            "-configuration",
            "Debug",
            "-destination",
            f"platform=iOS Simulator,name={simulator}",
            "-showBuildSettings",
        ],
        check=True,
    ).stdout
    target_dir = ""
    wrapper_name = "ColoradoBikeMap.app"
    bundle_id = ""
    for line in settings.splitlines():
        s = line.strip()
        if s.startswith("TARGET_BUILD_DIR = "):
            target_dir = s.split(" = ", 1)[1].strip()
        elif s.startswith("WRAPPER_NAME = "):
            wrapper_name = s.split(" = ", 1)[1].strip()
        elif s.startswith("PRODUCT_BUNDLE_IDENTIFIER = "):
            bundle_id = s.split(" = ", 1)[1].strip()

    app_path = Path(target_dir) / wrapper_name
    if not app_path.exists():
        sys.exit(f"Error: built iOS app not found at {app_path}")

    # Boot simulator if not already booted, install, and relaunch
    run_capture(["xcrun", "simctl", "boot", simulator])
    run_stream(["xcrun", "simctl", "install", simulator, str(app_path)])
    if bundle_id:
        run_capture(["xcrun", "simctl", "terminate", simulator, bundle_id])
        run_stream(["xcrun", "simctl", "launch", simulator, bundle_id])
    print(f"Installed & launched {wrapper_name} on {simulator} Simulator.", flush=True)


def verify_live_production(
    expected_ver: str,
    *,
    expected_pavement_ver: str | None = None,
    expected_basemap_ver: str | None = None,
    expected_head_sha: str | None = None,
    check_apps: bool = True,
    check_edge: bool = True,
    edge_retry_timeout_s: float = 20.0,
    edge_retry_interval_s: float = 2.0,
) -> None:
    print(f"\nVerifying live production endpoints for {expected_ver}...", flush=True)
    if check_edge:
        deadline = time.monotonic() + max(0.0, edge_retry_timeout_s)
        attempt = 0
        while True:
            attempt += 1
            status, _, health = http_get_json(f"{PROD_ORIGIN}/edge-health")
            pave_ok = (not expected_pavement_ver) or ((health or {}).get("active_pavement_version") == expected_pavement_ver)
            basemap_ok = (not expected_basemap_ver) or ((health or {}).get("active_basemap_version") == expected_basemap_ver)
            if status == 200 and (health or {}).get("active_version") == expected_ver and pave_ok and basemap_ok:
                break
            if time.monotonic() >= deadline:
                sys.exit(f"Edge verification failed: /edge-health returned status={status} body={health}")
            print(
                f"  Waiting for Cloudflare Edge /edge-health propagation "
                f"(attempt {attempt}: status={status} active={(health or {}).get('active_version')} "
                f"pavement={(health or {}).get('active_pavement_version')} "
                f"basemap={(health or {}).get('active_basemap_version')})...",
                flush=True,
            )
            time.sleep(edge_retry_interval_s)

        for theme in ("dark", "daylight"):
            style_kwargs: dict[str, str] = {}
            if expected_pavement_ver:
                style_kwargs["expected_pavement_ver"] = expected_pavement_ver
            if expected_basemap_ver:
                style_kwargs["expected_basemap_ver"] = expected_basemap_ver
            expected_doc = expected_style_document(theme, expected_ver, **style_kwargs)
            style_deadline = time.monotonic() + max(0.0, edge_retry_timeout_s)
            style_attempt = 0
            while True:
                style_attempt += 1
                st, hdrs, style = http_get_json(f"{PROD_ORIGIN}/map-styles/{theme}.json")
                src_url = ((style or {}).get("sources") or {}).get("bike-routes", {}).get("url", "")
                version_ok = st == 200 and expected_ver in src_url
                content_ok = expected_doc is None or style == expected_doc
                if version_ok and content_ok:
                    print(f"  [OK] /map-styles/{theme}.json -> {expected_ver} style=exact (etag={hdrs.get('etag')})")
                    break
                if time.monotonic() >= style_deadline:
                    if not version_ok:
                        sys.exit(f"Edge style verification failed for {theme}: status={st} source={src_url}")
                    sys.exit(f"Edge style content mismatch for {theme}: live style JSON differs from HEAD template")
                print(
                    f"  Waiting for Cloudflare Edge /map-styles/{theme}.json propagation "
                    f"(attempt {style_attempt}: status={st} version_ok={version_ok} content_ok={content_ok})...",
                    flush=True,
                )
                time.sleep(edge_retry_interval_s)

        tj_status, tj_hdrs, tj_data = http_get_json(f"{PROD_ORIGIN}/tiles/{expected_ver}/bike-routes/tilejson.json?fmt=mvt")
        if tj_status != 200 or not isinstance(tj_data, dict):
            sys.exit(f"Edge TileJSON verification failed: HTTP {tj_status}")
        print(f"  [OK] /tiles/{expected_ver}/bike-routes/tilejson.json (edge={tj_hdrs.get('x-bike-edge')})")

        if expected_pavement_ver:
            ptj_status, ptj_hdrs, ptj_data = http_get_json(
                f"{PROD_ORIGIN}/tiles/{expected_pavement_ver}/road-pavement/tilejson.json?fmt=mvt"
            )
            if ptj_status != 200 or not isinstance(ptj_data, dict):
                sys.exit(f"Edge road-pavement TileJSON verification failed: HTTP {ptj_status}")
            print(f"  [OK] /tiles/{expected_pavement_ver}/road-pavement/tilejson.json (edge={ptj_hdrs.get('x-bike-edge')})")

        if expected_basemap_ver:
            btj_status, btj_hdrs, btj_data = http_get_json(
                f"{PROD_ORIGIN}/tiles/{expected_basemap_ver}/basemap/tilejson.json?fmt=mvt"
            )
            if btj_status != 200 or not isinstance(btj_data, dict):
                sys.exit(f"Edge basemap TileJSON verification failed: HTTP {btj_status}")
            print(f"  [OK] /tiles/{expected_basemap_ver}/basemap/tilejson.json (edge={btj_hdrs.get('x-bike-edge')})")
            bm_tile_tpl = (btj_data.get("tiles") or [f"{PROD_ORIGIN}/tiles/{expected_basemap_ver}/basemap/{{z}}/{{x}}/{{y}}.pbf"])[0]
            bm_sample_url = bm_tile_tpl.replace("{z}", "12").replace("{x}", "850").replace("{y}", "1551")
            bm_req = urllib.request.Request(bm_sample_url, headers={"User-Agent": "ColoradoBikeMap-ShipCLI/1.0"})
            with urllib.request.urlopen(bm_req, timeout=10.0) as br:
                bm_bytes = br.read()
                bce = (br.headers.get("Content-Encoding") or "").lower()
                if br.status != 200 or len(bm_bytes) == 0:
                    sys.exit(f"Edge basemap sample tile failed: HTTP {br.status} len={len(bm_bytes)}")
                if not bce and bm_bytes[:2] == b"\x1f\x8b":
                    sys.exit(
                        f"Edge basemap sample tile {bm_sample_url} returned raw gzip bytes without Content-Encoding header!"
                    )
                print(f"  [OK] sample basemap MVT tile {bm_sample_url} ({len(bm_bytes)} bytes, encoding={bce or 'raw-mvt'})")

        # Verify a real Boulder PBF tile is valid MVT (never raw gzip without Content-Encoding)
        tile_tpl = (tj_data.get("tiles") or [f"{PROD_ORIGIN}/tiles/{expected_ver}/bike-routes/{{z}}/{{x}}/{{y}}.pbf"])[0]
        sample_tile_url = tile_tpl.replace("{z}", "12").replace("{x}", "850").replace("{y}", "1551")
        req = urllib.request.Request(sample_tile_url, headers={"User-Agent": "ColoradoBikeMap-ShipCLI/1.0"})
        with urllib.request.urlopen(req, timeout=10.0) as r:
            tile_bytes = r.read()
            ce = (r.headers.get("Content-Encoding") or "").lower()
            if r.status != 200 or len(tile_bytes) == 0:
                sys.exit(f"Edge sample tile failed: HTTP {r.status} len={len(tile_bytes)}")
            if not ce and tile_bytes[:2] == b"\x1f\x8b":
                sys.exit(
                    f"Edge sample tile {sample_tile_url} returned raw gzip bytes without Content-Encoding header!"
                )
            print(f"  [OK] sample MVT tile {sample_tile_url} ({len(tile_bytes)} bytes, encoding={ce or 'raw-mvt'})")

    if check_apps:
        cfg_status, _, cfg = http_get_json(f"{PROD_ORIGIN}/api/config")
        live_apps_ver = ((cfg or {}).get("tile_versions") or {}).get("bike_routes")
        if cfg_status != 200 or live_apps_ver != expected_ver:
            sys.exit(f"Apps host verification failed: /api/config status={cfg_status} tile_version={live_apps_ver}")
        if expected_head_sha and not github_release_exists(f"apps-{expected_head_sha}"):
            sys.exit(f"Apps host verification failed: release apps-{expected_head_sha} not found")
        print(f"  [OK] /api/config -> tile_versions.bike_routes={live_apps_ver}")


def deploy_cloudflare_edge_from_head(
    head_sha: str,
    expected_sha: str,
    *,
    expected_pave_sha: str | None = None,
    expected_basemap_sha: str | None = None,
    dry_run: bool = False,
) -> None:
    """Deploy Cloudflare R2 + Worker from a clean temporary worktree of head_sha.

    Guarantees production Edge matches the exact committed & pushed origin/main SHA
    even if other local files (or local PMTiles) have in-progress edits.
    """
    if dry_run:
        print(f"$ [clean worktree @ {head_sha[:7]}] python3 cloudflare/deploy.py --apply", flush=True)
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="cbm-ship-edge-"))
    worktree_dir = tmp_dir / "repo"
    try:
        run_stream(["git", "worktree", "add", "--detach", str(worktree_dir), head_sha])
        run_stream([sys.executable, str(worktree_dir / "cloudflare" / "build_styles.py"), "--check"], cwd=worktree_dir)
        run_stream(["node", "--test", str(worktree_dir / "cloudflare" / "test_worker.mjs")], cwd=worktree_dir)

        local_bike_ok = LOCAL_PMTILES_PATH.exists() and sha256_file(LOCAL_PMTILES_PATH) == expected_sha
        local_pave_ok = (not expected_pave_sha) or (
            LOCAL_PAVEMENT_PMTILES_PATH.exists() and sha256_file(LOCAL_PAVEMENT_PMTILES_PATH) == expected_pave_sha
        )
        local_basemap_ok = (not expected_basemap_sha) or (
            LOCAL_BASEMAP_PMTILES_PATH.exists() and sha256_file(LOCAL_BASEMAP_PMTILES_PATH) == expected_basemap_sha
        )
        pmtiles_arg: Path
        pave_pmtiles_arg: Path | None = None
        basemap_pmtiles_arg: Path | None = None
        if local_bike_ok and local_pave_ok:
            pmtiles_arg = LOCAL_PMTILES_PATH
            if expected_pave_sha:
                pave_pmtiles_arg = LOCAL_PAVEMENT_PMTILES_PATH
        else:
            print(
                f"Local PMTiles differ from {head_sha[:7]} manifest; "
                "fetching SHA-256 verified data bundle into clean worktree...",
                flush=True,
            )
            fetch_cmd = [
                sys.executable,
                str(worktree_dir / "tools" / "data_bundle.py"),
                "fetch",
                "--manifest",
                str(worktree_dir / "backend" / "data_bundle.json"),
                "--dest",
                str(worktree_dir / "backend"),
            ]
            if expected_basemap_sha and not local_basemap_ok:
                fetch_cmd.append("--include-basemap")
            run_stream(fetch_cmd, cwd=worktree_dir)
            pmtiles_arg = worktree_dir / "backend" / "bike-routes.pmtiles"
            if expected_pave_sha:
                pave_pmtiles_arg = worktree_dir / "backend" / "road-pavement.pmtiles"
            if expected_basemap_sha and not local_basemap_ok:
                basemap_pmtiles_arg = worktree_dir / "backend" / "basemap.pmtiles"

        if expected_basemap_sha:
            if local_basemap_ok:
                basemap_pmtiles_arg = LOCAL_BASEMAP_PMTILES_PATH
            elif basemap_pmtiles_arg is None:
                # Check if already live on R2 before downloading ~250 MiB basemap archive.
                edge_st, _, edge_h = http_get_json(f"{PROD_ORIGIN}/edge-health")
                expected_bm_ver = f"bm-{expected_basemap_sha[:10]}"
                already_live = (
                    edge_st == 200
                    and (edge_h or {}).get("active_basemap_version") == expected_bm_ver
                    and bool((edge_h or {}).get("basemap_r2_available"))
                )
                if not already_live:
                    run_stream(
                        [
                            sys.executable,
                            str(worktree_dir / "tools" / "data_bundle.py"),
                            "fetch",
                            "--manifest",
                            str(worktree_dir / "backend" / "data_bundle.json"),
                            "--dest",
                            str(worktree_dir / "backend"),
                            "--include-basemap",
                        ],
                        cwd=worktree_dir,
                    )
                    basemap_pmtiles_arg = worktree_dir / "backend" / "basemap.pmtiles"

        deploy_cmd = [
            sys.executable,
            str(worktree_dir / "cloudflare" / "deploy.py"),
            "--apply",
            "--pmtiles",
            str(pmtiles_arg),
        ]
        if pave_pmtiles_arg is not None:
            deploy_cmd.extend(["--pavement-pmtiles", str(pave_pmtiles_arg)])
        if basemap_pmtiles_arg is not None:
            deploy_cmd.extend(["--basemap-pmtiles", str(basemap_pmtiles_arg)])
        run_stream(deploy_cmd, cwd=worktree_dir)
    finally:
        run_capture(["git", "worktree", "remove", "--force", str(worktree_dir)])
        shutil.rmtree(tmp_dir, ignore_errors=True)


def cmd_deploy(args: argparse.Namespace) -> int:
    # Refresh origin/main before checking HEAD so remote main cannot silently diverge
    # between Edge worktree deploy and GitHub Actions release.yml dispatch.
    if not args.dry_run:
        fetch_res = run_capture(["git", "fetch", "origin", "main"])
        if fetch_res.returncode != 0:
            sys.exit(f"Error: failed to fetch origin/main: {fetch_res.stderr.strip()}")

    g = git_info()
    if g["branch"] != "main":
        sys.exit(f"Error: switch to branch 'main' before shipping (currently on '{g['branch']}').")
    if not g["pushed"]:
        sys.exit(
            f"Error: local HEAD ({g['head_short']}) does not match remote origin/main ({str(g['origin_main'])[:7]}). "
            "Pull/rebase or push to origin/main first so Edge and apps-host deploy the exact same commit."
        )
    if g["dirty_files"] and not args.allow_dirty:
        print("Warning: working tree has uncommitted changes (use --allow-dirty to proceed anyway):")
        for line in g["dirty_files"]:
            print(f"  {line}")
        return 1

    bundle_tag, expected_sha, expected_ver = expected_tile_info()
    expected_pave_sha, expected_pave_ver = expected_pavement_tile_info()
    expected_basemap_sha, expected_basemap_ver = expected_basemap_tile_info()
    print(
        f"Shipping commit {g['head_short']} (bundle={bundle_tag}, tiles={expected_ver}"
        f"{f', pavement={expected_pave_ver}' if expected_pave_ver else ''}"
        f"{f', basemap={expected_basemap_ver}' if expected_basemap_ver else ''})",
        flush=True,
    )

    skip_apps = bool(args.skip_apps or getattr(args, "edge_only", False))
    if not skip_apps and getattr(args, "auto", False):
        deployed_sha = latest_deployed_apps_sha()
        runtime_changed, runtime_paths = apps_runtime_changed_since(deployed_sha, str(g["head"]))
        if not runtime_changed:
            skip_apps = True
            print(
                f"Auto mode: no lockdev-apps runtime changes between {(deployed_sha or 'unknown')[:7]} and {g['head_short']} "
                "(Edge/tiles/styles/non-runtime only); skipping release.yml and deploy-apps.yml.",
                flush=True,
            )
        else:
            preview = ", ".join(runtime_paths[:5])
            if len(runtime_paths) > 5:
                preview += ", ..."
            print(
                f"Auto mode: lockdev-apps runtime changed since {(deployed_sha or 'unknown')[:7]} ({preview}); "
                "deploying both Cloudflare Edge and lockdev-apps.",
                flush=True,
            )

    if not args.skip_edge:
        deploy_cloudflare_edge_from_head(
            str(g["head"]),
            expected_sha,
            expected_pave_sha=expected_pave_sha,
            expected_basemap_sha=expected_basemap_sha,
            dry_run=args.dry_run,
        )
    else:
        run_stream([sys.executable, str(REPO_ROOT / "cloudflare" / "build_styles.py"), "--check"], dry_run=args.dry_run)
        run_stream(["node", "--test", str(REPO_ROOT / "cloudflare" / "test_worker.mjs")], dry_run=args.dry_run)

    if not skip_apps:
        if not args.dry_run:
            wait_for_ci_checks(str(g["head"]))
        apps_tag = f"apps-{g['head']}"
        if github_release_exists(apps_tag):
            print(f"Release {apps_tag} already exists; skipping release.yml.", flush=True)
        else:
            t0 = time.time()
            run_stream(
                ["gh", "workflow", "run", "release.yml", "--repo", REPO_SLUG, "--ref", "main"],
                dry_run=args.dry_run,
            )
            if not args.dry_run:
                wait_for_workflow_run("release.yml", match_head_sha=str(g["head"]), dispatched_after=t0)

        t1 = time.time()
        run_stream(
            [
                "gh",
                "workflow",
                "run",
                "deploy-apps.yml",
                "--repo",
                REPO_SLUG,
                "--ref",
                "main",
                "-f",
                f"release={g['head']}",
                "-f",
                "action=deploy",
            ],
            dry_run=args.dry_run,
        )
        if not args.dry_run:
            # deploy-apps.yml deploys the explicit -f release=<HEAD> input regardless of workflow ref tip.
            wait_for_workflow_run("deploy-apps.yml", match_head_sha=None, dispatched_after=t1)

    if args.local:
        deploy_local_docker(dry_run=args.dry_run)

    if args.sim:
        build_and_launch_ios_simulator(args.simulator, dry_run=args.dry_run)

    if not args.dry_run:
        verify_live_production(
            expected_ver,
            expected_pavement_ver=expected_pave_ver,
            expected_basemap_ver=expected_basemap_ver,
            expected_head_sha=str(g["head"]),
            check_apps=not skip_apps,
            check_edge=not args.skip_edge,
        )
        print()
        print_status(strict=False)
        dev_mtime = latest_ios_build_mtime("iphoneos")
        if not dev_mtime or dev_mtime < int(g["ios_commit_ts"]):
            print(
                "\nNext step for physical iPhone: open Xcode and Run (⌘R) once to install the latest iOS build "
                "(future tile/style deploys will refresh automatically on app launch)."
            )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Repeatable Colorado Bike Map release & verification CLI.")
    sub = parser.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="Show drift across git, tiles, Cloudflare Edge, prod host, local, and iOS.")
    p_status.add_argument("--strict", action="store_true", help="Exit non-zero if any production target is out of sync.")

    p_deploy = sub.add_parser("deploy", help="Ship pushed main to Cloudflare Edge + lockdev-apps and verify live.")
    p_deploy.add_argument("--skip-apps", action="store_true", help="Skip release.yml and deploy-apps.yml.")
    p_deploy.add_argument(
        "--edge-only",
        action="store_true",
        help="Alias for --skip-apps: deploy Cloudflare Edge only (skip release.yml and deploy-apps.yml).",
    )
    p_deploy.add_argument(
        "--auto",
        action="store_true",
        help="Automatically skip lockdev-apps deploy when only Edge/tiles/styles/docs/iOS changed since the last deployed SHA.",
    )
    p_deploy.add_argument("--skip-edge", action="store_true", help="Skip Cloudflare R2 + Worker deployment.")
    p_deploy.add_argument("--local", action="store_true", help="Also rebuild local Docker backend & frontend.")
    p_deploy.add_argument("--sim", action="store_true", help="Also build, install, and launch on iOS Simulator.")
    p_deploy.add_argument("--simulator", default=DEFAULT_SIMULATOR, help=f"Simulator name (default: {DEFAULT_SIMULATOR}).")
    p_deploy.add_argument("--allow-dirty", action="store_true", help="Allow unrelated uncommitted local files.")
    p_deploy.add_argument("--dry-run", action="store_true", help="Print commands without executing them.")

    p_sim = sub.add_parser("ios-sim", help="Build, install, and launch ColoradoBikeMap on iOS Simulator.")
    p_sim.add_argument("--simulator", default=DEFAULT_SIMULATOR, help=f"Simulator name (default: {DEFAULT_SIMULATOR}).")
    p_sim.add_argument("--dry-run", action="store_true", help="Print commands without executing them.")

    args = parser.parse_args()
    cmd = args.command or "status"
    if cmd == "status":
        return print_status(strict=getattr(args, "strict", False))
    if cmd == "deploy":
        return cmd_deploy(args)
    if cmd == "ios-sim":
        build_and_launch_ios_simulator(args.simulator, dry_run=args.dry_run)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
