#!/usr/bin/env python3
"""Idempotent Cloudflare Free-Tier Edge deployer for Colorado Bike Map.

Actions when run with --apply:
  1. Verifies cloudflare/src/styles.generated.js and wrangler.toml match backend/data_bundle.json.
  2. Ensures R2 bucket `colorado-bike-map-tiles` exists (location WNAM).
  3. Uploads verified `bike-routes.pmtiles` to R2 as `bike-routes/br-<sha10>.pmtiles`
     and publishes `bike-routes/active.json`.
  4. Deploys Worker + Workers Static Assets (`frontend/`) via Wrangler.

Auth env vars:
  CLOUDFLARE_API_TOKEN (recommended for CI) or CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY
  CLOUDFLARE_ACCOUNT_ID (defaults to LockDev Cloudflare account)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent
ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "65695f521b4eff32309d55e628261e2b")
BUCKET_NAME = os.environ.get("BIKE_TILES_BUCKET", "colorado-bike-map-tiles")
BUCKET_LOCATION = os.environ.get("BIKE_TILES_LOCATION", "wnam")
DEFAULT_PMTILES = REPO_ROOT / "backend" / "bike-routes.pmtiles"
DEFAULT_PAVEMENT_PMTILES = REPO_ROOT / "backend" / "road-pavement.pmtiles"
DATA_BUNDLE_PATH = REPO_ROOT / "backend" / "data_bundle.json"


def has_api_auth() -> bool:
    if (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip():
        return True
    email = (os.environ.get("CLOUDFLARE_EMAIL") or "").strip()
    key = (os.environ.get("CLOUDFLARE_API_KEY") or "").strip()
    return bool(email and key)


def auth_headers() -> dict[str, str]:
    token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}
    email = (os.environ.get("CLOUDFLARE_EMAIL") or "").strip()
    key = (os.environ.get("CLOUDFLARE_API_KEY") or "").strip()
    if email and key:
        return {"X-Auth-Email": email, "X-Auth-Key": key}
    sys.exit("Error: set CLOUDFLARE_API_TOKEN or CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY (or log in with `npx wrangler@4 login`)")


def wrangler_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("CLOUDFLARE_ACCOUNT_ID", ACCOUNT_ID)
    return env


def cf_request(
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    content_type: str | None = "application/json",
    allow_statuses: tuple[int, ...] = (),
) -> tuple[int, bytes]:
    url = f"https://api.cloudflare.com/client/v4{path}"
    headers = auth_headers()
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        err_body = exc.read()
        if exc.code in allow_statuses:
            return exc.code, err_body
        sys.exit(f"Cloudflare API {method} {path} failed HTTP {exc.code}: {err_body.decode('utf-8', errors='replace')}")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_r2_bucket() -> None:
    if has_api_auth():
        status, _ = cf_request(
            "GET",
            f"/accounts/{ACCOUNT_ID}/r2/buckets/{BUCKET_NAME}",
            allow_statuses=(404,),
        )
        if status == 200:
            print(f"[r2] bucket exists: {BUCKET_NAME}")
            return
        payload = json.dumps({"name": BUCKET_NAME, "locationHint": BUCKET_LOCATION}).encode("utf-8")
        cf_request("POST", f"/accounts/{ACCOUNT_ID}/r2/buckets", body=payload)
        print(f"[r2] created bucket: {BUCKET_NAME} ({BUCKET_LOCATION})")
        return

    res = subprocess.run(
        ["npx", "--yes", "wrangler@4", "r2", "bucket", "list"],
        cwd=BASE_DIR,
        env=wrangler_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    if BUCKET_NAME in res.stdout:
        print(f"[r2] bucket exists (wrangler oauth): {BUCKET_NAME}")
        return
    subprocess.run(
        ["npx", "--yes", "wrangler@4", "r2", "bucket", "create", BUCKET_NAME, "--location", BUCKET_LOCATION],
        cwd=BASE_DIR,
        env=wrangler_env(),
        check=True,
    )
    print(f"[r2] created bucket (wrangler oauth): {BUCKET_NAME} ({BUCKET_LOCATION})")


def upload_r2_object(key: str, data: bytes, content_type: str, *, source_path: Path | None = None) -> None:
    if has_api_auth():
        cf_request(
            "PUT",
            f"/accounts/{ACCOUNT_ID}/r2/buckets/{BUCKET_NAME}/objects/{key}",
            body=data,
            content_type=content_type,
        )
        print(f"[r2] uploaded {key} ({len(data)} bytes)")
        return

    tmp_path: Path | None = None
    try:
        upload_file = source_path
        if upload_file is None:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(data)
                tmp_path = Path(tf.name)
            upload_file = tmp_path
        subprocess.run(
            [
                "npx",
                "--yes",
                "wrangler@4",
                "r2",
                "object",
                "put",
                f"{BUCKET_NAME}/{key}",
                "--remote",
                "--file",
                str(upload_file),
                "--content-type",
                content_type,
            ],
            cwd=BASE_DIR,
            env=wrangler_env(),
            check=True,
        )
        print(f"[r2] uploaded {key} ({len(data)} bytes) via wrangler oauth")
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


def run_wrangler_deploy() -> None:
    cmd = ["npx", "--yes", "wrangler@4", "deploy"]
    subprocess.run(cmd, cwd=BASE_DIR, env=wrangler_env(), check=True)
    print("[worker] deployed colorado-bike-map-edge + static assets")


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy Colorado Bike Map Cloudflare Edge Worker & R2 tiles.")
    parser.add_argument("--apply", action="store_true", help="Apply live R2 uploads and Worker deployment.")
    parser.add_argument("--pmtiles", type=Path, default=DEFAULT_PMTILES, help="Path to bike-routes.pmtiles.")
    parser.add_argument(
        "--pavement-pmtiles",
        type=Path,
        default=DEFAULT_PAVEMENT_PMTILES,
        help="Path to road-pavement.pmtiles (uploaded when listed in backend/data_bundle.json).",
    )
    parser.add_argument("--skip-pavement", action="store_true", help="Skip uploading road-pavement.pmtiles to R2.")
    parser.add_argument("--skip-worker", action="store_true", help="Only upload R2 PMTiles + active pointers.")
    args = parser.parse_args()

    subprocess.run([sys.executable, str(BASE_DIR / "build_styles.py"), "--check"], check=True)

    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    files = bundle.get("files") or {}
    expected_sha = files.get("bike-routes.pmtiles")
    expected_version = f"br-{expected_sha[:10]}"
    expected_pave_sha = files.get("road-pavement.pmtiles")
    expected_pave_version = f"rp-{expected_pave_sha[:10]}" if expected_pave_sha else None

    if not args.apply:
        print(
            f"Dry-run OK: account={ACCOUNT_ID} bucket={BUCKET_NAME} "
            f"expected_version={expected_version} expected_pavement_version={expected_pave_version or 'none'} "
            f"pmtiles={args.pmtiles} pavement_pmtiles={args.pavement_pmtiles}"
        )
        print("Pass --apply with CLOUDFLARE_API_TOKEN (or CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY) to deploy.")
        return 0

    # Validate BOTH local archives before uploading or mutating any active pointer.
    if not args.pmtiles.exists():
        sys.exit(f"Error: PMTiles file not found at {args.pmtiles}")
    actual_sha = sha256_file(args.pmtiles)
    if expected_sha and actual_sha != expected_sha:
        sys.exit(
            f"Error: {args.pmtiles} SHA-256 ({actual_sha}) does not match backend/data_bundle.json ({expected_sha})"
        )

    upload_pavement = bool(expected_pave_sha and not args.skip_pavement)
    actual_pave_sha = None
    if upload_pavement:
        if not args.pavement_pmtiles.exists():
            sys.exit(f"Error: Road pavement PMTiles file not found at {args.pavement_pmtiles}")
        actual_pave_sha = sha256_file(args.pavement_pmtiles)
        if actual_pave_sha != expected_pave_sha:
            sys.exit(
                f"Error: {args.pavement_pmtiles} SHA-256 ({actual_pave_sha}) does not match "
                f"backend/data_bundle.json ({expected_pave_sha})"
            )

    ensure_r2_bucket()

    # Upload immutable archives first so active pointers never reference a missing archive.
    pmtiles_bytes = args.pmtiles.read_bytes()
    object_key = f"bike-routes/{expected_version}.pmtiles"
    upload_r2_object(object_key, pmtiles_bytes, "application/vnd.pmtiles", source_path=args.pmtiles)

    pave_bytes = None
    pave_key = None
    if upload_pavement:
        pave_bytes = args.pavement_pmtiles.read_bytes()
        pave_key = f"road-pavement/{expected_pave_version}.pmtiles"
        upload_r2_object(pave_key, pave_bytes, "application/vnd.pmtiles", source_path=args.pavement_pmtiles)

    # Now publish active pointers once all immutable archives are safely in R2.
    if upload_pavement and pave_bytes is not None and pave_key is not None:
        pave_pointer = {
            "version": expected_pave_version,
            "sha256": actual_pave_sha,
            "object_key": pave_key,
            "size_bytes": len(pave_bytes),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        upload_r2_object(
            "road-pavement/active.json",
            json.dumps(pave_pointer, indent=2).encode("utf-8"),
            "application/json",
        )
    elif expected_pave_sha and args.skip_pavement:
        print(
            f"[warn] --skip-pavement set; ensure road-pavement/{expected_pave_version}.pmtiles "
            f"and road-pavement/active.json are already present in R2 bucket {BUCKET_NAME}."
        )

    active_pointer = {
        "version": expected_version,
        "sha256": actual_sha,
        "object_key": object_key,
        "size_bytes": len(pmtiles_bytes),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    upload_r2_object(
        "bike-routes/active.json",
        json.dumps(active_pointer, indent=2).encode("utf-8"),
        "application/json",
    )

    if not args.skip_worker:
        run_wrangler_deploy()

    pave_summary = (
        f"skipped (expected={expected_pave_version})"
        if (expected_pave_sha and args.skip_pavement)
        else (expected_pave_version or "none")
    )
    print(
        f"[done] active_version={expected_version} "
        f"active_pavement_version={pave_summary} bucket={BUCKET_NAME}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
