#!/usr/bin/env python3
"""Pack, fetch, and SHA256-verify Front Range OSM/GIS data release bundles.

Standard-library only so `Dockerfile.production` and local setup can fetch and
verify pinned `.tar.zst` data bundles without extra Python dependencies.
"""

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_BACKEND_DIR = os.path.join(REPO_ROOT, "backend")
DEFAULT_MANIFEST_PATH = os.path.join(DEFAULT_BACKEND_DIR, "data_bundle.json")
DEFAULT_REPO = "MikeLockz/colorado-bike-map"
PMTILES_FILENAME = "bike-routes.pmtiles"
PAVEMENT_PMTILES_FILENAME = "road-pavement.pmtiles"
BASEMAP_PMTILES_FILENAME = "basemap.pmtiles"
PMTILES_FILENAMES = frozenset({PMTILES_FILENAME, PAVEMENT_PMTILES_FILENAME})

BUNDLE_FILENAMES = (
    "bike-routes.pmtiles",
    "boulder_bike_offstreet_data.json",
    "boulder_bike_stress_data.json",
    "boulder_county_bike_offstreet_data.json",
    "boulder_county_bike_stress_data.json",
    "boulder_place_osm_data.json",
    "boulder_playground_data.json",
    "broomfield_bike_offstreet_data.json",
    "broomfield_bike_stress_data.json",
    "broomfield_place_osm_data.json",
    "broomfield_playground_data.json",
    "corridor_place_osm_data.json",
    "drcog_bike_offstreet_data.json",
    "drcog_bike_stress_data.json",
    "front_range.osm.pbf",
)

# Supplemental data files packed automatically when present in backend/.
OPTIONAL_BUNDLE_FILENAMES = (
    "adams_county_bike_offstreet_data.json",
    "adams_county_bike_stress_data.json",
    "adams_county_playground_data.json",
    "arapahoe_county_bike_stress_data.json",
    "arvada_bike_offstreet_data.json",
    "arvada_bike_stress_data.json",
    "aurora_bike_offstreet_data.json",
    "aurora_bike_stress_data.json",
    "aurora_playground_data.json",
    "berthoud_bike_offstreet_data.json",
    "berthoud_bike_stress_data.json",
    "brighton_bike_offstreet_data.json",
    "brighton_bike_stress_data.json",
    "centennial_bike_offstreet_data.json",
    "centennial_bike_stress_data.json",
    "commerce_city_playground_data.json",
    "cotrex_bike_offstreet_data.json",
    "denver_bike_offstreet_data.json",
    "denver_bike_stress_data.json",
    "denver_playground_data.json",
    "douglas_county_bike_offstreet_data.json",
    "douglas_county_playground_data.json",
    "drcog_active_corridors.json",
    "drcog_bike_counts.json",
    "drcog_traffic_signals.json",
    "englewood_bike_offstreet_data.json",
    "englewood_bike_stress_data.json",
    "erie_bike_offstreet_data.json",
    "erie_bike_stress_data.json",
    "front_range_elevation_grid.bin",
    "greenwood_village_bike_offstreet_data.json",
    "greenwood_village_bike_stress_data.json",
    "greenwood_village_playground_data.json",
    "jeffco_bike_offstreet_data.json",
    "jeffco_bike_stress_data.json",
    "lakewood_bike_offstreet_data.json",
    "lakewood_bike_stress_data.json",
    "larimer_county_bike_stress_data.json",
    "littleton_bike_offstreet_data.json",
    "littleton_bike_stress_data.json",
    "longmont_bike_offstreet_data.json",
    "longmont_bike_stress_data.json",
    "loveland_bike_offstreet_data.json",
    "loveland_bike_stress_data.json",
    "lyons_bike_offstreet_data.json",
    "north_front_range_place_osm_data.json",
    "northglenn_playground_data.json",
    "road-pavement.pmtiles",
    "sheridan_bike_offstreet_data.json",
    "sheridan_bike_stress_data.json",
    "ssprd_bike_offstreet_data.json",
    "ssprd_playground_data.json",
    "thornton_bike_offstreet_data.json",
    "thornton_bike_stress_data.json",
    "weld_county_bike_stress_data.json",
    "westminster_bike_offstreet_data.json",
    "westminster_bike_stress_data.json",
    "westminster_playground_data.json",
)

ALL_BUNDLE_FILENAMES = tuple(sorted(set(BUNDLE_FILENAMES) | set(OPTIONAL_BUNDLE_FILENAMES)))

# Canonical GIS property keep-lists when slimming pre-existing snapshots during pack.
_SLIM_GIS_KEEP = {
    "boulder_bike_stress_data.json": (
        "BIKESTRESS",
        "FACILITYTYPE",
        "STREETNAME",
        "NAME",
        "SOURCE_PRIORITY",
        "SOURCE_REGION",
    ),
    "boulder_bike_offstreet_data.json": (
        "FACILITYTYPE",
        "NAME",
        "STREETNAME",
        "BICYCLES",
        "EBIKE",
        "COMFORT_CLASS",
        "SOURCE_PRIORITY",
        "SOURCE_REGION",
    ),
    "boulder_playground_data.json": (
        "OBJECTID",
        "GLOBALID",
        "PROPNAME",
        "NAME",
        "PLAYTYPE",
        "SOURCE_REGION",
    ),
    "broomfield_bike_offstreet_data.json": (
        "FACILITYTYPE",
        "BICYCLES",
        "EBIKE",
        "NAME",
        "SOURCE_REGION",
        "SOURCE_PRIORITY",
        "SOURCE_TRAIL_TYPE",
        "SOURCE_BAT_TRAILTYPE",
        "SOURCE_SURFACE_TYPE",
        "COMFORT_CLASS",
        "WIDTH_FT",
    ),
}


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest(manifest_path):
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    if not isinstance(manifest, dict):
        raise ValueError("Data bundle manifest must be a JSON object")
    for key in ("tag", "asset", "url", "sha256", "files"):
        if not manifest.get(key):
            raise ValueError(f"Data bundle manifest missing required field: {key}")
    if not isinstance(manifest["files"], dict) or not manifest["files"]:
        raise ValueError("Data bundle manifest 'files' must be a non-empty object")
    parsed = urllib.parse.urlparse(manifest["url"])
    if parsed.scheme != "https":
        raise ValueError(f"Data bundle URL must use https: {manifest['url']}")
    for block_key, expected_file in (
        ("pmtiles", PMTILES_FILENAME),
        ("road_pavement_pmtiles", PAVEMENT_PMTILES_FILENAME),
    ):
        pmtiles = manifest.get(block_key)
        if pmtiles is not None:
            if not isinstance(pmtiles, dict):
                raise ValueError(f"Data bundle manifest {block_key!r} must be a JSON object")
            for key in ("tag", "asset", "url", "sha256"):
                if not pmtiles.get(key) or not isinstance(pmtiles[key], str):
                    raise ValueError(f"Data bundle manifest {block_key!r} missing required field: {key}")
            pmtiles_url = urllib.parse.urlparse(pmtiles["url"])
            if pmtiles_url.scheme != "https":
                raise ValueError(f"Data bundle PMTiles URL must use https: {pmtiles['url']}")
            if len(pmtiles["sha256"]) != 64:
                raise ValueError(f"Data bundle manifest '{block_key}.sha256' must be a 64-character hex digest")
            if "bytes" in pmtiles and (not isinstance(pmtiles["bytes"], int) or pmtiles["bytes"] <= 0):
                raise ValueError(f"Data bundle manifest '{block_key}.bytes' must be a positive integer")
            files_pmtiles_sha = manifest["files"].get(expected_file)
            if files_pmtiles_sha != pmtiles["sha256"]:
                raise ValueError(
                    f"Data bundle manifest '{block_key}.sha256' ({pmtiles['sha256']}) does not match "
                    f"files[{expected_file!r}] ({files_pmtiles_sha})"
                )
    if BASEMAP_PMTILES_FILENAME in manifest["files"]:
        raise ValueError(
            f"Data bundle manifest 'files' must not include {BASEMAP_PMTILES_FILENAME!r}; "
            "track basemap.pmtiles in the standalone 'basemap_pmtiles' block instead"
        )
    basemap = manifest.get("basemap_pmtiles")
    if basemap is not None:
        if not isinstance(basemap, dict):
            raise ValueError("Data bundle manifest 'basemap_pmtiles' must be a JSON object")
        for key in ("tag", "asset", "url", "sha256"):
            if not basemap.get(key) or not isinstance(basemap[key], str):
                raise ValueError(f"Data bundle manifest 'basemap_pmtiles' missing required field: {key}")
        bm_url = urllib.parse.urlparse(basemap["url"])
        if bm_url.scheme != "https":
            raise ValueError(f"Data bundle basemap PMTiles URL must use https: {basemap['url']}")
        if len(basemap["sha256"]) != 64:
            raise ValueError("Data bundle manifest 'basemap_pmtiles.sha256' must be a 64-character hex digest")
        if "bytes" in basemap and (not isinstance(basemap["bytes"], int) or basemap["bytes"] <= 0):
            raise ValueError("Data bundle manifest 'basemap_pmtiles.bytes' must be a positive integer")
    return manifest


def _round_coords_recursive(coords, precision=6):
    if isinstance(coords, list):
        if len(coords) >= 2 and isinstance(coords[0], (int, float)) and isinstance(coords[1], (int, float)):
            return [round(float(coords[0]), precision), round(float(coords[1]), precision)]
        return [_round_coords_recursive(item, precision) for item in coords]
    return coords


def slim_data_file(filename, source_path, dest_path, precision=6):
    """Write a compact, rounded copy of a routing/place/GIS JSON file, or copy binary files as-is."""
    if not filename.endswith(".json"):
        shutil.copy2(source_path, dest_path)
        os.chmod(dest_path, 0o644)
        return
    with open(source_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    if isinstance(data, dict) and "features" in data:
        keep_keys = _SLIM_GIS_KEEP.get(filename)
        slim_features = []
        for feature in data.get("features", []):
            props = feature.get("properties") or {}
            if keep_keys is not None:
                slim_props = {key: props[key] for key in keep_keys if key in props and props[key] is not None}
                if filename.startswith("boulder_"):
                    slim_props.setdefault("SOURCE_REGION", "boulder")
                    if "SOURCE_PRIORITY" in keep_keys:
                        slim_props.setdefault("SOURCE_PRIORITY", 10)
            else:
                slim_props = props
            geom = feature.get("geometry")
            if isinstance(geom, dict) and "coordinates" in geom:
                geom = {
                    "type": geom.get("type"),
                    "coordinates": _round_coords_recursive(geom.get("coordinates"), precision),
                }
            slim_features.append({
                "type": "Feature",
                "geometry": geom,
                "properties": slim_props,
            })
        out = {"type": "FeatureCollection", "features": slim_features}
        if isinstance(data.get("metadata"), dict):
            out["metadata"] = data["metadata"]
    elif isinstance(data, dict) and "elements" in data:
        slim_elements = []
        for element in data.get("elements", []):
            el = dict(element)
            if "lat" in el and "lon" in el and el["lat"] is not None and el["lon"] is not None:
                el["lat"] = round(float(el["lat"]), precision)
                el["lon"] = round(float(el["lon"]), precision)
            center = el.get("center")
            if isinstance(center, dict) and center.get("lat") is not None and center.get("lon") is not None:
                el["center"] = {
                    "lat": round(float(center["lat"]), precision),
                    "lon": round(float(center["lon"]), precision),
                }
            slim_elements.append(el)
        out = {"elements": slim_elements}
    else:
        out = data

    with open(dest_path, "w", encoding="utf-8") as handle:
        json.dump(out, handle, separators=(",", ":"))
    os.chmod(dest_path, 0o644)


def _decompress_zst_to_tar(zst_path, tar_path):
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        subprocess.run([zstd_bin, "-d", "-f", "-q", zst_path, "-o", tar_path], check=True)
        return
    try:
        import zstandard  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Unable to decompress .tar.zst: install `zstd` CLI (e.g. `brew install zstd` or `apt-get install zstd`)."
        ) from exc
    dctx = zstandard.ZstdDecompressor()
    with open(zst_path, "rb") as src, open(tar_path, "wb") as dst:
        dctx.copy_stream(src, dst)


def _compress_tar_to_zst(tar_path, zst_path, level=19):
    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        raise RuntimeError("`zstd` CLI is required to pack .tar.zst bundles.")
    subprocess.run([zstd_bin, f"-{level}", "-f", "-q", tar_path, "-o", zst_path], check=True)


def _validate_member_name(name, expected_files):
    if not name or name.startswith("/") or name.startswith("\\"):
        raise ValueError(f"Unsafe archive member path: {name!r}")
    normalized = name[2:] if name.startswith("./") else name
    if "/" in normalized or "\\" in normalized or normalized in {".", ".."}:
        raise ValueError(f"Unexpected nested or traversal archive member: {name!r}")
    if normalized not in expected_files:
        raise ValueError(f"Unexpected file in data bundle archive: {normalized!r}")
    return normalized


def extract_and_verify_tar(tar_path, dest_dir, expected_files, skip_files=None):
    """Safely extract tar members into dest_dir and verify exact per-file SHA256.

    Any filename in ``skip_files`` is validated as a safe archive member if present
    in the tar, then skipped without writing or hash-checking (used when a standalone
    PMTiles override supersedes the base archive's older ``bike-routes.pmtiles``).
    """
    os.makedirs(dest_dir, exist_ok=True)
    skip_set = frozenset(skip_files or ())
    allowed_files = set(expected_files.keys()) | skip_set
    seen = set()
    extracted = set()
    with tarfile.open(tar_path, "r:") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                raise ValueError(f"Refusing non-regular archive member: {member.name!r}")
            filename = _validate_member_name(member.name, allowed_files)
            if filename in seen:
                raise ValueError(f"Duplicate file in data bundle archive: {filename!r}")
            seen.add(filename)
            if filename in skip_set:
                continue
            reader = archive.extractfile(member)
            if reader is None:
                raise ValueError(f"Could not read archive member: {filename!r}")
            dest_path = os.path.join(dest_dir, filename)
            digest = hashlib.sha256()
            with tempfile.NamedTemporaryFile("wb", dir=dest_dir, delete=False, suffix=".tmp") as tmp:
                tmp_path = tmp.name
                try:
                    while True:
                        chunk = reader.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        tmp.write(chunk)
                except Exception:
                    os.unlink(tmp_path)
                    raise
            actual_sha = digest.hexdigest()
            expected_sha = expected_files[filename]
            if actual_sha != expected_sha:
                os.unlink(tmp_path)
                raise ValueError(
                    f"SHA256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}"
                )
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, dest_path)
            extracted.add(filename)

    missing = sorted(set(expected_files.keys()) - extracted)
    if missing:
        raise ValueError(f"Data bundle archive missing expected files: {', '.join(missing)}")


def verify_directory(dest_dir, manifest):
    """Return (ok, mismatches) comparing files in dest_dir against manifest."""
    mismatches = []
    for filename, expected_sha in sorted(manifest["files"].items()):
        path = os.path.join(dest_dir, filename)
        if not os.path.isfile(path):
            mismatches.append((filename, "missing"))
            continue
        actual_sha = sha256_file(path)
        if actual_sha != expected_sha:
            mismatches.append((filename, f"sha256 mismatch (got {actual_sha[:12]}, expected {expected_sha[:12]})"))
    return len(mismatches) == 0, mismatches


def download_file(url, dest_path, timeout=180):
    req = urllib.request.Request(url, headers={"User-Agent": "ColoradoBikeMapDataBundle/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as response, open(dest_path, "wb") as out:
        shutil.copyfileobj(response, out, length=1024 * 1024)


def fetch_pmtiles_override(pmtiles_spec, dest_dir, local_pmtiles=None, filename=PMTILES_FILENAME):
    """Download (or copy) and SHA256-verify a standalone PMTiles override."""
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, filename)
    expected_sha = pmtiles_spec["sha256"]
    with tempfile.NamedTemporaryFile("wb", dir=dest_dir, delete=False, suffix=".pmtiles.tmp") as tmp:
        tmp_path = tmp.name
    try:
        if local_pmtiles:
            print(f"Using local PMTiles {local_pmtiles}...")
            shutil.copy2(local_pmtiles, tmp_path)
        else:
            print(f"Downloading standalone PMTiles {pmtiles_spec['url']}...")
            download_file(pmtiles_spec["url"], tmp_path)
        actual_sha = sha256_file(tmp_path)
        if actual_sha != expected_sha:
            raise ValueError(
                f"PMTiles SHA256 mismatch for {pmtiles_spec['asset']}: expected {expected_sha}, got {actual_sha}"
            )
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest_path)
        print(f"Verified standalone PMTiles SHA256: {actual_sha}")
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def cmd_pack(args):
    source_dir = os.path.abspath(args.source_dir)
    tag = args.tag or f"front-range-data-{datetime.date.today().isoformat()}"
    asset = f"{tag}.tar.zst"
    output_path = os.path.abspath(args.output or os.path.join(REPO_ROOT, asset))
    manifest_path = os.path.abspath(args.manifest)
    url = f"https://github.com/{args.repo}/releases/download/{tag}/{asset}"

    file_hashes = {}
    uncompressed_bytes = 0
    packed_filenames = list(BUNDLE_FILENAMES)
    for opt_name in OPTIONAL_BUNDLE_FILENAMES:
        if os.path.isfile(os.path.join(source_dir, opt_name)):
            packed_filenames.append(opt_name)
    packed_filenames = sorted(set(packed_filenames))

    with tempfile.TemporaryDirectory(prefix="front-range-bundle-pack-") as tmpdir:
        stage_dir = os.path.join(tmpdir, "stage")
        os.makedirs(stage_dir)
        for filename in packed_filenames:
            src = os.path.join(source_dir, filename)
            if not os.path.isfile(src):
                raise FileNotFoundError(f"Required bundle source file missing: {src}")
            dst = os.path.join(stage_dir, filename)
            if args.no_slim:
                shutil.copy2(src, dst)
                os.chmod(dst, 0o644)
            else:
                slim_data_file(filename, src, dst, precision=args.precision)
            file_hashes[filename] = sha256_file(dst)
            uncompressed_bytes += os.path.getsize(dst)

        tar_path = os.path.join(tmpdir, f"{tag}.tar")
        with tarfile.open(tar_path, "w:", format=tarfile.PAX_FORMAT) as archive:
            for filename in packed_filenames:
                full_path = os.path.join(stage_dir, filename)
                info = archive.gettarinfo(full_path, arcname=filename)
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.mtime = 0
                info.mode = 0o644
                with open(full_path, "rb") as handle:
                    archive.addfile(info, handle)

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        _compress_tar_to_zst(tar_path, output_path, level=args.level)

    bundle_sha256 = sha256_file(output_path)
    compressed_bytes = os.path.getsize(output_path)

    existing_basemap = None
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, "r", encoding="utf-8") as handle:
                prev_manifest = json.load(handle)
            if isinstance(prev_manifest, dict) and isinstance(prev_manifest.get("basemap_pmtiles"), dict):
                existing_basemap = prev_manifest["basemap_pmtiles"]
        except (OSError, json.JSONDecodeError):
            existing_basemap = None

    manifest = {
        "version": tag.removeprefix("front-range-data-"),
        "tag": tag,
        "asset": asset,
        "url": url,
        "sha256": bundle_sha256,
        "compressed_bytes": compressed_bytes,
        "uncompressed_bytes": uncompressed_bytes,
        "files": file_hashes,
    }
    if existing_basemap is not None:
        manifest["basemap_pmtiles"] = existing_basemap
    os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=False)
        handle.write("\n")

    sha_file_path = f"{output_path}.sha256"
    with open(sha_file_path, "w", encoding="utf-8") as handle:
        handle.write(f"{bundle_sha256}  {asset}\n")

    print(
        f"Packed {len(file_hashes)} files -> {output_path} "
        f"({uncompressed_bytes / 1048576:.2f} MiB raw -> {compressed_bytes / 1048576:.2f} MiB zst)"
    )
    print(f"SHA256: {bundle_sha256}")
    print(f"Manifest written: {manifest_path}")
    return 0


def cmd_pack_tiles(args):
    """Pack a standalone PMTiles override (bike-routes or road-pavement) while keeping the base .tar.zst intact."""
    source_dir = os.path.abspath(args.source_dir)
    manifest_path = os.path.abspath(args.manifest)
    manifest = load_manifest(manifest_path)

    target = getattr(args, "target", "bike-routes") or "bike-routes"
    include_in_files = True
    if target == "road-pavement":
        target_filename = PAVEMENT_PMTILES_FILENAME
        manifest_block = "road_pavement_pmtiles"
        ver_prefix = "rp"
        tag_prefix = "pavement-tiles"
        title_label = "Road Pavement Tiles"
    elif target == "basemap":
        target_filename = BASEMAP_PMTILES_FILENAME
        manifest_block = "basemap_pmtiles"
        ver_prefix = "bm"
        tag_prefix = "basemap-tiles"
        title_label = "Colorado Basemap Tiles"
        include_in_files = False
    else:
        target_filename = PMTILES_FILENAME
        manifest_block = "pmtiles"
        ver_prefix = "br"
        tag_prefix = "bike-tiles"
        title_label = "Bike Routes Tiles"

    pmtiles_src = os.path.abspath(args.pmtiles or os.path.join(source_dir, target_filename))
    if not os.path.isfile(pmtiles_src):
        raise FileNotFoundError(f"PMTiles source file missing: {pmtiles_src}")

    pmtiles_sha256 = sha256_file(pmtiles_src)
    pmtiles_bytes = os.path.getsize(pmtiles_src)
    tile_version = f"{ver_prefix}-{pmtiles_sha256[:10]}"

    if args.tag:
        tag = args.tag
    elif args.version:
        tag = f"{tag_prefix}-{args.version}"
    else:
        tag = f"{tag_prefix}-{datetime.date.today().isoformat()}-{tile_version}"

    output_path = os.path.abspath(args.output or os.path.join(REPO_ROOT, f"{tag}.pmtiles"))
    asset = os.path.basename(output_path)
    url = f"https://github.com/{args.repo}/releases/download/{tag}/{asset}"

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    if os.path.abspath(pmtiles_src) != output_path:
        shutil.copy2(pmtiles_src, output_path)
    os.chmod(output_path, 0o644)

    sha_file_path = f"{output_path}.sha256"
    with open(sha_file_path, "w", encoding="utf-8") as handle:
        handle.write(f"{pmtiles_sha256}  {asset}\n")

    if include_in_files:
        manifest["files"][target_filename] = pmtiles_sha256
    block_data = {
        "tag": tag,
        "asset": asset,
        "url": url,
        "sha256": pmtiles_sha256,
        "bytes": pmtiles_bytes,
    }
    if target == "basemap":
        block_data["version"] = tile_version
    manifest[manifest_block] = block_data
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=False)
        handle.write("\n")

    print(
        f"Packed standalone PMTiles ({target_filename}) -> {output_path} "
        f"({pmtiles_bytes / 1048576:.2f} MiB, version={tile_version}, base={manifest['tag']})"
    )
    print(f"SHA256: {pmtiles_sha256}")
    print(f"Manifest updated: {manifest_path}")
    print(
        f"Publish release: gh release create {tag} {output_path} {sha_file_path} "
        f"--repo {args.repo} --title '{title_label} {tile_version}'"
    )
    return 0


def cmd_verify(args):
    manifest = load_manifest(args.manifest)
    ok, mismatches = verify_directory(os.path.abspath(args.dest), manifest)
    if ok:
        print(f"Verified all {len(manifest['files'])} files for {manifest['tag']} in {args.dest}.")
        return 0
    for filename, reason in mismatches:
        print(f"FAIL {filename}: {reason}", file=sys.stderr)
    return 1


def cmd_fetch(args):
    manifest = load_manifest(args.manifest)
    dest_dir = os.path.abspath(args.dest)
    overrides = []
    if manifest.get("pmtiles"):
        overrides.append((PMTILES_FILENAME, manifest["pmtiles"], getattr(args, "local_pmtiles", None)))
    if manifest.get("road_pavement_pmtiles"):
        overrides.append(
            (
                PAVEMENT_PMTILES_FILENAME,
                manifest["road_pavement_pmtiles"],
                getattr(args, "local_pavement_pmtiles", None),
            )
        )

    if not args.force:
        ok, _ = verify_directory(dest_dir, manifest)
        if ok:
            print(f"All {len(manifest['files'])} files for {manifest['tag']} already verified in {dest_dir}.")
            _maybe_fetch_basemap(manifest, dest_dir, args)
            return 0

    override_names = {fname for fname, _, _ in overrides}
    base_expected_files = {k: v for k, v in manifest["files"].items() if k not in override_names}
    base_ok = False
    if override_names and not args.force:
        base_ok, _ = verify_directory(dest_dir, {"files": base_expected_files})

    if not base_ok:
        with tempfile.TemporaryDirectory(prefix="front-range-bundle-fetch-") as tmpdir:
            zst_path = os.path.join(tmpdir, manifest["asset"])
            if args.local_archive:
                shutil.copy2(args.local_archive, zst_path)
                print(f"Using local archive {args.local_archive}...")
            else:
                print(f"Downloading {manifest['url']}...")
                download_file(manifest["url"], zst_path)

            actual_sha = sha256_file(zst_path)
            expected_sha = manifest["sha256"]
            if actual_sha != expected_sha:
                raise ValueError(
                    f"Bundle SHA256 mismatch for {manifest['asset']}: expected {expected_sha}, got {actual_sha}"
                )
            print(f"Verified bundle SHA256: {actual_sha}")

            tar_path = os.path.join(tmpdir, "bundle.tar")
            _decompress_zst_to_tar(zst_path, tar_path)
            skip_files = override_names if override_names else None
            extract_and_verify_tar(tar_path, dest_dir, base_expected_files, skip_files=skip_files)
    else:
        print(
            f"Base bundle files ({len(base_expected_files)}) for {manifest['tag']} already verified in {dest_dir}; "
            "skipping base archive download."
        )

    for fname, spec, local_override in overrides:
        pmtiles_dest = os.path.join(dest_dir, fname)
        pmtiles_ok = (
            not args.force
            and os.path.isfile(pmtiles_dest)
            and sha256_file(pmtiles_dest) == spec["sha256"]
        )
        if not pmtiles_ok:
            fetch_pmtiles_override(spec, dest_dir, local_pmtiles=local_override, filename=fname)

    _maybe_fetch_basemap(manifest, dest_dir, args)
    print(f"Fetched and verified {len(manifest['files'])} files into {dest_dir}.")
    return 0


def _maybe_fetch_basemap(manifest, dest_dir, args):
    include_basemap = bool(getattr(args, "include_basemap", False) or getattr(args, "local_basemap_pmtiles", None))
    if not include_basemap:
        return
    basemap_spec = manifest.get("basemap_pmtiles")
    if not basemap_spec:
        return
    basemap_dest = os.path.join(dest_dir, BASEMAP_PMTILES_FILENAME)
    basemap_ok = (
        not getattr(args, "force", False)
        and os.path.isfile(basemap_dest)
        and sha256_file(basemap_dest) == basemap_spec["sha256"]
    )
    if not basemap_ok:
        fetch_pmtiles_override(
            basemap_spec,
            dest_dir,
            local_pmtiles=getattr(args, "local_basemap_pmtiles", None),
            filename=BASEMAP_PMTILES_FILENAME,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage Front Range OSM/GIS data release bundles.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    pack_p = subparsers.add_parser("pack", help="Pack backend/*.json into a slimmed .tar.zst bundle and manifest.")
    pack_p.add_argument("--source-dir", default=DEFAULT_BACKEND_DIR)
    pack_p.add_argument("--output", help="Output .tar.zst path (default: <repo>/<tag>.tar.zst)")
    pack_p.add_argument("--manifest", default=DEFAULT_MANIFEST_PATH)
    pack_p.add_argument("--tag", help="Release tag (default: front-range-data-YYYY-MM-DD)")
    pack_p.add_argument("--repo", default=DEFAULT_REPO)
    pack_p.add_argument("--precision", type=int, default=6)
    pack_p.add_argument("--level", type=int, default=19, help="zstd compression level (1-19)")
    pack_p.add_argument("--no-slim", action="store_true", help="Copy files as-is without stripping/rounding.")
    pack_p.set_defaults(func=cmd_pack)

    pack_tiles_p = subparsers.add_parser(
        "pack-tiles",
        help="Pack a standalone PMTiles archive (bike-routes, road-pavement, or basemap) without repacking the base .tar.zst bundle.",
    )
    pack_tiles_p.add_argument(
        "--target",
        choices=("bike-routes", "road-pavement", "basemap"),
        default="bike-routes",
        help="Which PMTiles archive to pack (default: bike-routes)",
    )
    pack_tiles_p.add_argument("--source-dir", default=DEFAULT_BACKEND_DIR)
    pack_tiles_p.add_argument("--pmtiles", help="Path to source .pmtiles file (default: <source-dir>/<target>.pmtiles)")
    pack_tiles_p.add_argument("--output", help="Output standalone .pmtiles path (default: <repo>/<tag>.pmtiles)")
    pack_tiles_p.add_argument("--manifest", default=DEFAULT_MANIFEST_PATH)
    pack_tiles_p.add_argument("--tag", help="Release tag (default: <prefix>-<version> or <prefix>-YYYY-MM-DD-<ver>)")
    pack_tiles_p.add_argument("--version", help="Optional version suffix (e.g. 2026-12-28-v4)")
    pack_tiles_p.add_argument("--repo", default=DEFAULT_REPO)
    pack_tiles_p.set_defaults(func=cmd_pack_tiles)

    verify_p = subparsers.add_parser("verify", help="Verify backend/*.json files against manifest SHA256s.")
    verify_p.add_argument("--manifest", default=DEFAULT_MANIFEST_PATH)
    verify_p.add_argument("--dest", default=DEFAULT_BACKEND_DIR)
    verify_p.set_defaults(func=cmd_verify)

    fetch_p = subparsers.add_parser("fetch", help="Download, verify, and extract the pinned data bundle.")
    fetch_p.add_argument("--manifest", default=DEFAULT_MANIFEST_PATH)
    fetch_p.add_argument("--dest", default=DEFAULT_BACKEND_DIR)
    fetch_p.add_argument("--local-archive", help="Optional local .tar.zst archive path (still SHA256-verified).")
    fetch_p.add_argument("--local-pmtiles", help="Optional local standalone bike-routes.pmtiles override path (still SHA256-verified).")
    fetch_p.add_argument("--local-pavement-pmtiles", help="Optional local standalone road-pavement.pmtiles override path (still SHA256-verified).")
    fetch_p.add_argument("--include-basemap", action="store_true", help="Also fetch standalone basemap.pmtiles (excluded by default to keep Docker images lean).")
    fetch_p.add_argument("--local-basemap-pmtiles", help="Optional local standalone basemap.pmtiles path (implies --include-basemap, still SHA256-verified).")
    fetch_p.add_argument("--force", action="store_true", help="Re-extract even if local files already match.")
    fetch_p.set_defaults(func=cmd_fetch)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
