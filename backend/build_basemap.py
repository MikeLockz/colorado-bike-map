#!/usr/bin/env python3
"""Build all-of-Colorado OpenMapTiles-compatible basemap.pmtiles using Planetiler.

Compiles Geofabrik `colorado-latest.osm.pbf` into `backend/basemap.pmtiles` (z0-z14)
using `ghcr.io/onthegomap/planetiler` with the standard OpenMapTiles schema so every
layer in `backend/map_styles/{dark,daylight}.json` works unchanged.

The generated archive stays out of Git, Docker images, and the main routing `.tar.zst`
bundle; it is uploaded directly to Cloudflare R2 (`basemap/bm-<sha10>.pmtiles`) and
tracked via the standalone `basemap_pmtiles` section in `backend/data_bundle.json`.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from pmtiles_reader import PMTILES_SPEC_VERSION, TILE_TYPE_MVT, PMTilesReader

DEFAULT_OUTPUT_PATH = BACKEND_DIR / "basemap.pmtiles"
DEFAULT_PBF_DIR = REPO_ROOT / ".docker-data" / "osm-pbf"
DEFAULT_PBF_PATH = DEFAULT_PBF_DIR / "colorado-latest.osm.pbf"
DEFAULT_PBF_CANDIDATES = (
    DEFAULT_PBF_PATH,
    Path("/tmp/colorado-latest.osm.pbf"),
)
DEFAULT_SOURCES_DIR = REPO_ROOT / ".docker-data" / "planetiler-sources"
DEFAULT_TMP_DIR = REPO_ROOT / ".docker-data" / "planetiler-tmp"
DEFAULT_PLANETILER_IMAGE = "ghcr.io/onthegomap/planetiler:latest"
GEOFABRIK_COLORADO_PBF_URL = "https://download.geofabrik.de/north-america/us/colorado/colorado-latest.osm.pbf"

REQUIRED_OPENMAPTILES_LAYERS = frozenset({
    "aeroway",
    "boundary",
    "building",
    "landcover",
    "landuse",
    "park",
    "place",
    "transportation",
    "transportation_name",
    "water",
    "waterway",
})

COLORADO_VERIFICATION_POINTS = (
    ("Boulder", 40.0150, -105.2705),
    ("Denver", 39.7392, -104.9903),
    ("Loveland", 40.3978, -105.0750),
    ("Colorado Mountains (Vail/Summit)", 39.6403, -106.3742),
)


def latlon_to_tile(lat: float, lon: float, z: int) -> tuple[int, int]:
    """Convert WGS84 (lat, lon) to Web Mercator slippy-map tile (x, y) at zoom z."""
    n = 1 << z
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_colorado_pbf(dest_path: Path, url: str = GEOFABRIK_COLORADO_PBF_URL) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {url} -> {dest_path}...", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMap-BasemapBuilder/1.0"})
    with tempfile.NamedTemporaryFile("wb", dir=dest_path.parent, delete=False, suffix=".pbf.tmp") as tmp:
        tmp_path = Path(tmp.name)
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                shutil.copyfileobj(resp, tmp, length=1024 * 1024)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, dest_path)
    print(f"Downloaded {dest_path} ({dest_path.stat().st_size / 1048576:.1f} MiB)", flush=True)
    return dest_path


def resolve_pbf_path(pbf_arg: Path | None, *, download_pbf: bool = False) -> Path:
    if pbf_arg is not None:
        resolved = pbf_arg.expanduser().resolve()
        if resolved.is_file() and not download_pbf:
            return resolved
        if download_pbf:
            return download_colorado_pbf(resolved)
        raise FileNotFoundError(f"OSM PBF file not found: {resolved}")

    if download_pbf:
        return download_colorado_pbf(DEFAULT_PBF_PATH)

    existing = [p.resolve() for p in DEFAULT_PBF_CANDIDATES if p.is_file() and p.stat().st_size > 0]
    if existing:
        # Prefer the most recently updated local Colorado PBF extract.
        existing.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return existing[0]

    return download_colorado_pbf(DEFAULT_PBF_PATH)


def build_planetiler_command(
    *,
    pbf_path: Path,
    output_path: Path,
    sources_dir: Path,
    tmp_dir: Path,
    image: str = DEFAULT_PLANETILER_IMAGE,
    minzoom: int = 0,
    maxzoom: int = 14,
    languages: str = "en",
    exclude_layers: str = "housenumber,poi",
    exclude_ids: bool = True,
    xmx: str = "6g",
    offline: bool = False,
) -> list[str]:
    """Build the Docker command to run Planetiler OpenMapTiles -> PMTiles."""
    pbf_path = pbf_path.resolve()
    output_path = output_path.resolve()
    sources_dir = sources_dir.resolve()
    tmp_dir = tmp_dir.resolve()

    cmd = [
        "docker",
        "run",
        "--rm",
        "-e",
        f"JAVA_TOOL_OPTIONS=-Xmx{xmx}",
        "-v",
        f"{sources_dir}:/data/sources",
        "-v",
        f"{tmp_dir}:/data/work",
        "-v",
        f"{pbf_path.parent}:/input:ro",
        "-v",
        f"{output_path.parent}:/output",
        image,
        "openmaptiles",
        f"--osm-path=/input/{pbf_path.name}",
        f"--output=/output/{output_path.name}",
        "--download-dir=/data/sources",
        "--tmpdir=/data/work/tmp",
        f"--download={'false' if offline else 'cached'}",
        f"--minzoom={minzoom}",
        f"--maxzoom={maxzoom}",
        f"--languages={languages}",
        "--tile-compression=gzip",
        "--tile-format=mvt",
        "--force",
    ]
    if exclude_layers:
        cmd.append(f"--exclude-layers={exclude_layers}")
    if exclude_ids:
        cmd.append("--exclude-ids")
    return cmd


def verify_basemap_pmtiles(
    path: Path,
    *,
    expected_min_zoom: int = 0,
    expected_max_zoom: int = 14,
) -> dict[str, object]:
    """Validate PMTiles v3 header, OpenMapTiles vector layers, and Colorado sample tiles."""
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Basemap PMTiles file not found: {path}")

    with PMTilesReader(str(path)) as reader:
        h = reader.header
        if h.spec_version != PMTILES_SPEC_VERSION:
            raise ValueError(f"Expected PMTiles v3, got v{h.spec_version}")
        if h.tile_type != TILE_TYPE_MVT:
            raise ValueError(f"Expected MVT tile type ({TILE_TYPE_MVT}), got {h.tile_type}")
        if h.min_zoom != expected_min_zoom or h.max_zoom != expected_max_zoom:
            raise ValueError(
                f"Expected zoom range z{expected_min_zoom}-z{expected_max_zoom}, "
                f"got z{h.min_zoom}-z{h.max_zoom}"
            )
        if not (h.min_lon <= -108.5 and h.max_lon >= -102.5 and h.min_lat <= 37.2 and h.max_lat >= 40.9):
            raise ValueError(
                f"Archive bounds {[h.min_lon, h.min_lat, h.max_lon, h.max_lat]} do not cover all of Colorado"
            )

        vector_layers = reader.metadata.get("vector_layers") or []
        layer_ids = {str(layer.get("id")) for layer in vector_layers if isinstance(layer, dict)}
        missing_layers = sorted(REQUIRED_OPENMAPTILES_LAYERS - layer_ids)
        if missing_layers:
            raise ValueError(f"Basemap missing required OpenMapTiles vector layers: {', '.join(missing_layers)}")

        verified_samples: list[dict[str, object]] = []
        # Verify z0 overview tile.
        z0_tile = reader.get_tile_gzipped(0, 0, 0)
        if not z0_tile:
            raise ValueError("Missing overview tile at z0/0/0")
        verified_samples.append({"place": "Overview", "z": 0, "x": 0, "y": 0, "gzip_bytes": len(z0_tile)})

        for label, lat, lon in COLORADO_VERIFICATION_POINTS:
            for z in (6, 10, 12, 14):
                if z < expected_min_zoom or z > expected_max_zoom:
                    continue
                x, y = latlon_to_tile(lat, lon, z)
                tile = reader.get_tile_gzipped(z, x, y)
                if not tile:
                    raise ValueError(f"Missing basemap tile for {label} at z{z}/{x}/{y}")
                verified_samples.append({"place": label, "z": z, "x": x, "y": y, "gzip_bytes": len(tile)})

        sha = reader.sha256
        size_bytes = path.stat().st_size
        return {
            "path": str(path),
            "version": f"bm-{sha[:10]}",
            "sha256": sha,
            "size_bytes": size_bytes,
            "min_zoom": h.min_zoom,
            "max_zoom": h.max_zoom,
            "bounds": [h.min_lon, h.min_lat, h.max_lon, h.max_lat],
            "addressed_tiles": h.addressed_tiles_count,
            "tile_contents": h.tile_contents_count,
            "vector_layers": sorted(layer_ids),
            "verified_samples": verified_samples,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build and verify all-of-Colorado OpenMapTiles basemap.pmtiles via Planetiler."
    )
    parser.add_argument("--pbf", type=Path, help="Input Colorado .osm.pbf (auto-detects local cache or downloads).")
    parser.add_argument("--download-pbf", action="store_true", help="Force-download fresh colorado-latest.osm.pbf.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH, help="Output basemap.pmtiles path.")
    parser.add_argument(
        "--sources-dir",
        type=Path,
        default=DEFAULT_SOURCES_DIR,
        help="Persistent cache directory for Planetiler auxiliary sources (Natural Earth, water polygons).",
    )
    parser.add_argument("--tmp-dir", type=Path, default=DEFAULT_TMP_DIR, help="Temporary working directory.")
    parser.add_argument("--image", default=DEFAULT_PLANETILER_IMAGE, help="Planetiler Docker image.")
    parser.add_argument("--minzoom", type=int, default=0, help="Minimum zoom level (default: 0).")
    parser.add_argument("--maxzoom", type=int, default=14, help="Maximum zoom level (default: 14).")
    parser.add_argument("--languages", default="en", help="Planetiler --languages filter (default: en).")
    parser.add_argument(
        "--exclude-layers",
        default="housenumber,poi",
        help="Comma-separated unused OpenMapTiles layers to omit (default: housenumber,poi).",
    )
    parser.add_argument(
        "--keep-ids",
        action="store_true",
        help="Include OSM feature IDs in basemap vector tiles (omitted by default to reduce archive size).",
    )
    parser.add_argument("--xmx", default="6g", help="JVM max heap size passed to Planetiler (default: 6g).")
    parser.add_argument("--offline", action="store_true", help="Do not download missing Planetiler auxiliary sources.")
    parser.add_argument("--verify-only", action="store_true", help="Skip building and only verify existing --output.")
    parser.add_argument("--dry-run", action="store_true", help="Print the Planetiler Docker command and exit.")
    args = parser.parse_args(argv)

    output_path = args.output.expanduser().resolve()

    if not args.verify_only:
        pbf_path = resolve_pbf_path(args.pbf, download_pbf=args.download_pbf)
        sources_dir = args.sources_dir.expanduser().resolve()
        tmp_dir = args.tmp_dir.expanduser().resolve()
        tmp_output = output_path.with_name(f".{output_path.stem}.tmp.pmtiles")

        cmd = build_planetiler_command(
            pbf_path=pbf_path,
            output_path=tmp_output,
            sources_dir=sources_dir,
            tmp_dir=tmp_dir,
            image=args.image,
            minzoom=args.minzoom,
            maxzoom=args.maxzoom,
            languages=args.languages,
            exclude_layers=args.exclude_layers,
            exclude_ids=not args.keep_ids,
            xmx=args.xmx,
            offline=args.offline,
        )

        if args.dry_run:
            print(" ".join(cmd))
            return 0

        if not shutil.which("docker"):
            raise RuntimeError("Docker CLI is required to run Planetiler.")

        sources_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if tmp_output.exists():
            tmp_output.unlink()

        print(
            f"Building all-of-Colorado basemap PMTiles from {pbf_path} "
            f"(z{args.minzoom}-z{args.maxzoom}, languages={args.languages})...",
            flush=True,
        )
        t0 = time.monotonic()
        try:
            subprocess.run(cmd, check=True)
            if not tmp_output.is_file() or tmp_output.stat().st_size == 0:
                raise RuntimeError(f"Planetiler did not produce output archive at {tmp_output}")
            os.chmod(tmp_output, 0o644)
            os.replace(tmp_output, output_path)
        finally:
            if tmp_output.exists():
                tmp_output.unlink()
            shutil.rmtree(tmp_dir, ignore_errors=True)
        elapsed = time.monotonic() - t0
        print(f"Planetiler finished in {elapsed:.1f}s -> {output_path}", flush=True)

    summary = verify_basemap_pmtiles(
        output_path,
        expected_min_zoom=args.minzoom,
        expected_max_zoom=args.maxzoom,
    )
    print(
        f"Verified {summary['path']}: version={summary['version']} "
        f"size={summary['size_bytes'] / 1048576:.2f} MiB "
        f"zoom=z{summary['min_zoom']}-z{summary['max_zoom']} "
        f"tiles={summary['addressed_tiles']} (unique={summary['tile_contents']}) "
        f"layers={len(summary['vector_layers'])}"
    )
    print(f"SHA256: {summary['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
