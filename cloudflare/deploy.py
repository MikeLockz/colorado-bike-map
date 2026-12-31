#!/usr/bin/env python3
"""Idempotent Cloudflare Free-Tier Edge deployer for Colorado Bike Map.

Actions when run with --apply:
  1. Verifies cloudflare/src/styles.generated.js and wrangler.toml match backend/data_bundle.json.
  2. Ensures R2 bucket `colorado-bike-map-tiles` exists (location WNAM).
  3. Streams verified PMTiles archives (`bike-routes`, `road-pavement`, and `basemap`)
     to R2 — skipping immutable archives that are already present in R2 — and publishes
     each tileset's `active.json` pointer.
  4. Deploys Worker + Workers Static Assets (`frontend/`) via Wrangler.

Auth env vars:
  CLOUDFLARE_API_TOKEN (recommended for CI) or CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY
  CLOUDFLARE_ACCOUNT_ID (defaults to LockDev Cloudflare account)
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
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
DEFAULT_BASEMAP_PMTILES = REPO_ROOT / "backend" / "basemap.pmtiles"
DATA_BUNDLE_PATH = REPO_ROOT / "backend" / "data_bundle.json"

# Cloudflare REST API / Wrangler single-PUT limit is 300 MiB.
R2_SINGLE_PUT_LIMIT_BYTES = 300 * 1024 * 1024
STREAM_CHUNK_BYTES = 1024 * 1024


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


def cf_head_r2_object(key: str) -> tuple[int, int | None]:
    """Send an authenticated HEAD request for an R2 object; returns (status, content_length)."""
    path = f"/client/v4/accounts/{ACCOUNT_ID}/r2/buckets/{BUCKET_NAME}/objects/{key}"
    conn = http.client.HTTPSConnection("api.cloudflare.com", timeout=30)
    try:
        conn.request("HEAD", path, headers=auth_headers())
        resp = conn.getresponse()
        resp.read()
        cl_raw = resp.getheader("Content-Length")
        cl = int(cl_raw) if cl_raw and cl_raw.isdigit() else None
        return resp.status, cl
    finally:
        conn.close()


def cf_stream_put_file(key: str, source_path: Path, content_type: str) -> None:
    """Stream a file directly to Cloudflare R2 REST API without loading it into memory."""
    size_bytes = source_path.stat().st_size
    if size_bytes > R2_SINGLE_PUT_LIMIT_BYTES:
        sys.exit(
            f"Error: {source_path} is {size_bytes / 1048576:.1f} MiB, exceeding Cloudflare R2 REST API "
            f"single-PUT limit ({R2_SINGLE_PUT_LIMIT_BYTES / 1048576:.0f} MiB). "
            "Reduce archive size (e.g. --exclude-layers=housenumber,poi --exclude-ids) or use S3 multipart upload."
        )
    path = f"/client/v4/accounts/{ACCOUNT_ID}/r2/buckets/{BUCKET_NAME}/objects/{key}"
    headers = {
        **auth_headers(),
        "Content-Type": content_type,
        "Content-Length": str(size_bytes),
    }
    conn = http.client.HTTPSConnection("api.cloudflare.com", timeout=600)
    try:
        conn.putrequest("PUT", path)
        for hk, hv in headers.items():
            conn.putheader(hk, hv)
        conn.endheaders()
        with source_path.open("rb") as fh:
            while True:
                chunk = fh.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                conn.send(chunk)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status < 200 or resp.status >= 300:
            sys.exit(
                f"Cloudflare API PUT {path} failed HTTP {resp.status}: "
                f"{body.decode('utf-8', errors='replace')}"
            )
    finally:
        conn.close()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(STREAM_CHUNK_BYTES), b""):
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


def read_r2_active_pointer(r2_dir: str) -> dict | None:
    """Best-effort read of `<r2_dir>/active.json` from R2 to detect already-uploaded versions."""
    key = f"{r2_dir}/active.json"
    if has_api_auth():
        status, body = cf_request(
            "GET",
            f"/accounts/{ACCOUNT_ID}/r2/buckets/{BUCKET_NAME}/objects/{key}",
            content_type=None,
            allow_statuses=(404,),
        )
        if status != 200:
            return None
        try:
            parsed = json.loads(body.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    res = subprocess.run(
        [
            "npx",
            "--yes",
            "wrangler@4",
            "r2",
            "object",
            "get",
            f"{BUCKET_NAME}/{key}",
            "--remote",
            "--pipe",
        ],
        cwd=BASE_DIR,
        env=wrangler_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        parsed = json.loads(res.stdout)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def r2_immutable_archive_matches(
    r2_dir: str,
    object_key: str,
    *,
    expected_sha: str,
    expected_size: int | None = None,
) -> bool:
    """Return True if the immutable PMTiles archive is already uploaded in R2."""
    if has_api_auth():
        status, content_length = cf_head_r2_object(object_key)
        if status == 200 and (expected_size is None or content_length is None or content_length == expected_size):
            return True
    pointer = read_r2_active_pointer(r2_dir)
    if not pointer:
        return False
    if pointer.get("object_key") != object_key or pointer.get("sha256") != expected_sha:
        return False
    if expected_size is not None and pointer.get("size_bytes") not in (None, expected_size):
        return False
    return True


def upload_r2_object(
    key: str,
    data: bytes | None = None,
    content_type: str = "application/octet-stream",
    *,
    source_path: Path | None = None,
) -> None:
    """Upload bytes or stream a file directly from disk to R2 without loading large files into RAM."""
    if source_path is None and data is None:
        raise ValueError("Either data or source_path must be provided to upload_r2_object")

    size_bytes = source_path.stat().st_size if source_path is not None else len(data or b"")

    if has_api_auth():
        if source_path is not None:
            cf_stream_put_file(key, source_path, content_type)
        else:
            cf_request(
                "PUT",
                f"/accounts/{ACCOUNT_ID}/r2/buckets/{BUCKET_NAME}/objects/{key}",
                body=data,
                content_type=content_type,
            )
        print(f"[r2] uploaded {key} ({size_bytes} bytes)")
        return

    if size_bytes > R2_SINGLE_PUT_LIMIT_BYTES:
        sys.exit(
            f"Error: {source_path or key} is {size_bytes / 1048576:.1f} MiB, exceeding Wrangler R2 "
            f"single-PUT limit ({R2_SINGLE_PUT_LIMIT_BYTES / 1048576:.0f} MiB)."
        )

    tmp_path: Path | None = None
    try:
        upload_file = source_path
        if upload_file is None:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(data or b"")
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
        print(f"[r2] uploaded {key} ({size_bytes} bytes) via wrangler oauth")
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


def run_wrangler_deploy() -> None:
    cmd = ["npx", "--yes", "wrangler@4", "deploy"]
    subprocess.run(cmd, cwd=BASE_DIR, env=wrangler_env(), check=True)
    print("[worker] deployed colorado-bike-map-edge + static assets")


def _publish_tileset_archive(
    *,
    r2_dir: str,
    version: str,
    expected_sha: str,
    source_path: Path | None,
    force_upload: bool = False,
) -> tuple[bool, int | None]:
    """Ensure `<r2_dir>/<version>.pmtiles` is in R2 (skipping if unchanged) and return (uploaded, size_bytes)."""
    object_key = f"{r2_dir}/{version}.pmtiles"
    local_size = source_path.stat().st_size if (source_path is not None and source_path.exists()) else None

    if not force_upload and r2_immutable_archive_matches(
        r2_dir,
        object_key,
        expected_sha=expected_sha,
        expected_size=local_size,
    ):
        print(f"[r2] unchanged {object_key} already present in R2; skipping upload")
        return False, local_size

    if source_path is None or not source_path.exists():
        sys.exit(f"Error: PMTiles file not found at {source_path} (and {object_key} is not already in R2)")

    upload_r2_object(object_key, content_type="application/vnd.pmtiles", source_path=source_path)
    return True, local_size


def _publish_active_pointer(
    *,
    r2_dir: str,
    version: str,
    sha256: str,
    size_bytes: int | None,
    force_upload: bool = False,
) -> None:
    object_key = f"{r2_dir}/{version}.pmtiles"
    if not force_upload:
        existing = read_r2_active_pointer(r2_dir)
        if existing and existing.get("version") == version and existing.get("sha256") == sha256:
            print(f"[r2] {r2_dir}/active.json already points to {version}; skipping update")
            return
    pointer: dict[str, object] = {
        "version": version,
        "sha256": sha256,
        "object_key": object_key,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if size_bytes is not None:
        pointer["size_bytes"] = size_bytes
    upload_r2_object(
        f"{r2_dir}/active.json",
        json.dumps(pointer, indent=2).encode("utf-8"),
        "application/json",
    )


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
    parser.add_argument(
        "--basemap-pmtiles",
        type=Path,
        default=DEFAULT_BASEMAP_PMTILES,
        help="Path to basemap.pmtiles (uploaded when basemap_pmtiles is listed in backend/data_bundle.json).",
    )
    parser.add_argument("--skip-pavement", action="store_true", help="Skip uploading road-pavement.pmtiles to R2.")
    parser.add_argument("--skip-basemap", action="store_true", help="Skip uploading basemap.pmtiles to R2.")
    parser.add_argument("--force-upload", action="store_true", help="Re-upload immutable PMTiles even if already present in R2.")
    parser.add_argument("--skip-worker", action="store_true", help="Only upload R2 PMTiles + active pointers.")
    args = parser.parse_args()

    subprocess.run([sys.executable, str(BASE_DIR / "build_styles.py"), "--check"], check=True)

    bundle = json.loads(DATA_BUNDLE_PATH.read_text(encoding="utf-8"))
    files = bundle.get("files") or {}
    expected_sha = files.get("bike-routes.pmtiles")
    expected_version = f"br-{expected_sha[:10]}"
    expected_pave_sha = files.get("road-pavement.pmtiles")
    expected_pave_version = f"rp-{expected_pave_sha[:10]}" if expected_pave_sha else None
    basemap_spec = bundle.get("basemap_pmtiles") if isinstance(bundle.get("basemap_pmtiles"), dict) else None
    expected_basemap_sha = basemap_spec.get("sha256") if basemap_spec else None
    expected_basemap_version = f"bm-{expected_basemap_sha[:10]}" if expected_basemap_sha else None

    if not args.apply:
        print(
            f"Dry-run OK: account={ACCOUNT_ID} bucket={BUCKET_NAME} "
            f"expected_version={expected_version} "
            f"expected_pavement_version={expected_pave_version or 'none'} "
            f"expected_basemap_version={expected_basemap_version or 'none'} "
            f"pmtiles={args.pmtiles} pavement_pmtiles={args.pavement_pmtiles} "
            f"basemap_pmtiles={args.basemap_pmtiles}"
        )
        print("Pass --apply with CLOUDFLARE_API_TOKEN (or CLOUDFLARE_EMAIL + CLOUDFLARE_API_KEY) to deploy.")
        return 0

    # Validate local archives that exist before uploading or mutating any active pointer.
    if not args.pmtiles.exists():
        sys.exit(f"Error: PMTiles file not found at {args.pmtiles}")
    actual_sha = sha256_file(args.pmtiles)
    if expected_sha and actual_sha != expected_sha:
        sys.exit(
            f"Error: {args.pmtiles} SHA-256 ({actual_sha}) does not match backend/data_bundle.json ({expected_sha})"
        )

    upload_pavement = bool(expected_pave_sha and not args.skip_pavement)
    if upload_pavement:
        if not args.pavement_pmtiles.exists():
            sys.exit(f"Error: Road pavement PMTiles file not found at {args.pavement_pmtiles}")
        actual_pave_sha = sha256_file(args.pavement_pmtiles)
        if actual_pave_sha != expected_pave_sha:
            sys.exit(
                f"Error: {args.pavement_pmtiles} SHA-256 ({actual_pave_sha}) does not match "
                f"backend/data_bundle.json ({expected_pave_sha})"
            )

    upload_basemap = bool(expected_basemap_sha and not args.skip_basemap)
    basemap_local_path: Path | None = None
    if upload_basemap and args.basemap_pmtiles.exists():
        actual_basemap_sha = sha256_file(args.basemap_pmtiles)
        if actual_basemap_sha != expected_basemap_sha:
            sys.exit(
                f"Error: {args.basemap_pmtiles} SHA-256 ({actual_basemap_sha}) does not match "
                f"backend/data_bundle.json ({expected_basemap_sha})"
            )
        basemap_local_path = args.basemap_pmtiles

    ensure_r2_bucket()

    # Upload immutable archives first (skipping unchanged objects) so active pointers never dangle.
    _, bike_size = _publish_tileset_archive(
        r2_dir="bike-routes",
        version=expected_version,
        expected_sha=actual_sha,
        source_path=args.pmtiles,
        force_upload=args.force_upload,
    )

    pave_size = None
    if upload_pavement and expected_pave_version and expected_pave_sha:
        _, pave_size = _publish_tileset_archive(
            r2_dir="road-pavement",
            version=expected_pave_version,
            expected_sha=expected_pave_sha,
            source_path=args.pavement_pmtiles,
            force_upload=args.force_upload,
        )

    basemap_size = basemap_spec.get("bytes") if basemap_spec else None
    if upload_basemap and expected_basemap_version and expected_basemap_sha:
        _, bm_disk_size = _publish_tileset_archive(
            r2_dir="basemap",
            version=expected_basemap_version,
            expected_sha=expected_basemap_sha,
            source_path=basemap_local_path,
            force_upload=args.force_upload,
        )
        if bm_disk_size is not None:
            basemap_size = bm_disk_size

    # Now publish active pointers once all immutable archives are safely in R2.
    if upload_pavement and expected_pave_version and expected_pave_sha:
        _publish_active_pointer(
            r2_dir="road-pavement",
            version=expected_pave_version,
            sha256=expected_pave_sha,
            size_bytes=pave_size,
            force_upload=args.force_upload,
        )
    elif expected_pave_sha and args.skip_pavement:
        print(
            f"[warn] --skip-pavement set; ensure road-pavement/{expected_pave_version}.pmtiles "
            f"and road-pavement/active.json are already present in R2 bucket {BUCKET_NAME}."
        )

    if upload_basemap and expected_basemap_version and expected_basemap_sha:
        _publish_active_pointer(
            r2_dir="basemap",
            version=expected_basemap_version,
            sha256=expected_basemap_sha,
            size_bytes=basemap_size,
            force_upload=args.force_upload,
        )
    elif expected_basemap_sha and args.skip_basemap:
        print(
            f"[warn] --skip-basemap set; ensure basemap/{expected_basemap_version}.pmtiles "
            f"and basemap/active.json are already present in R2 bucket {BUCKET_NAME}."
        )

    _publish_active_pointer(
        r2_dir="bike-routes",
        version=expected_version,
        sha256=actual_sha,
        size_bytes=bike_size,
        force_upload=args.force_upload,
    )

    if not args.skip_worker:
        run_wrangler_deploy()

    pave_summary = (
        f"skipped (expected={expected_pave_version})"
        if (expected_pave_sha and args.skip_pavement)
        else (expected_pave_version or "none")
    )
    basemap_summary = (
        f"skipped (expected={expected_basemap_version})"
        if (expected_basemap_sha and args.skip_basemap)
        else (expected_basemap_version or "none")
    )
    print(
        f"[done] active_version={expected_version} "
        f"active_pavement_version={pave_summary} "
        f"active_basemap_version={basemap_summary} bucket={BUCKET_NAME}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
