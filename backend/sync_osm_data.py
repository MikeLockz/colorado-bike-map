#!/usr/bin/env python3
"""Reproducible OSM tile sync & Geofabrik .osm.pbf clip utility for Front Range routing.

Supports two data acquisition paths:
1. Overpass API (default): Fetches compact highway JSON tiles for configured regions/corridors,
   deduplicates elements across sub-bboxes, and invalidates the unified graph cache.
2. Local Colorado .osm.pbf (--pbf): Clips a Geofabrik colorado-latest.osm.pbf using `osmium`
   into the same Overpass-compatible JSON tile schema so Git can avoid storing giant Overpass
   snapshots when building images or refreshing data.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

UNIFIED_GRAPH_ID = "front_range"


def invalidate_unified_cache():
    try:
        from graph_cache import invalidate_graph_cache
        return invalidate_graph_cache(UNIFIED_GRAPH_ID)
    except Exception:
        cache_dir = os.environ.get("GRAPH_CACHE_DIR", os.path.join(BACKEND_DIR, ".graph_cache"))
        cache_path = os.path.join(cache_dir, f"{UNIFIED_GRAPH_ID}.graph-cache.pkl")
        if os.path.exists(cache_path):
            os.remove(cache_path)
            return True, "invalidated"
        return False, "no_cache_to_invalidate"

OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)

GEOFABRIK_COLORADO_PBF_URL = "https://download.geofabrik.de/north-america/us/colorado/colorado-latest.osm.pbf"
UNIFIED_PBF_FILENAME = "front_range.osm.pbf"

# Each tile maps to an output JSON file in backend/ and one or more (south, west, north, east) bboxes.
OSM_TILES = {
    "boulder": {
        "filename": "boulder_osm_data.json",
        "bboxes": [(39.96, -105.30, 40.09, -105.18)],
        "description": "City of Boulder & western foothills",
    },
    "broomfield": {
        "filename": "broomfield_osm_data.json",
        "bboxes": [(39.88, -105.17, 40.03, -104.98)],
        "description": "Broomfield, Louisville, Lafayette, Superior core",
    },
    "corridor": {
        "filename": "front_range_corridor_osm_data.json",
        "bboxes": [
            # Boulder-Broomfield seam: Marshall, Davidson Mesa, US-36 corridor, Gunbarrel east
            (39.935, -105.190, 40.095, -105.155),
            # North expansion: Erie, northern Lafayette, southern Niwot
            (40.025, -105.185, 40.105, -104.980),
            # South expansion: Westminster, Standley Lake, Big Dry Creek
            (39.850, -105.175, 39.885, -104.980),
        ],
        "description": "Boulder-Broomfield seam + Erie, Gunbarrel, and Westminster corridors",
    },
    "denver_corridor": {
        "filename": "denver_corridor_osm_data.json",
        "bboxes": [
            # North-east I-25 corridor: Thornton, Northglenn, Federal Heights, east Westminster
            (39.850, -104.985, 40.030, -104.880),
            # Mid-west corridor: Arvada, Golden, Standley Lake south, Wheat Ridge north
            (39.750, -105.260, 39.855, -105.050),
            # Mid-east corridor: Clear Creek, Adams County, North Denver, Commerce City west
            (39.750, -105.055, 39.855, -104.880),
        ],
        "description": "Westminster/Thornton/Northglenn, Arvada, Golden, Wheat Ridge, and North Denver corridor",
    },
    "denver_metro": {
        "filename": "denver_metro_osm_data.json",
        "bboxes": [
            # West Denver & Lakewood: Lakewood, Wheat Ridge south, Golden south, Bear Creek
            (39.650, -105.220, 39.755, -105.040),
            # Central & South Denver: Downtown, LoHi, RiNo, Cap Hill, City Park, Wash Park, Cherry Creek, Central Park
            (39.650, -105.045, 39.755, -104.880),
        ],
        "description": "Central/South Denver, Lakewood, and Bear Creek / Cherry Creek corridors",
    },
    "longmont": {
        "filename": "longmont_osm_data.json",
        "bboxes": [(40.100, -105.200, 40.200, -105.030)],
        "description": "Optional Niwot & Longmont northern extension",
    },
    "north_front_range": {
        "filename": "north_front_range_osm_data.json",
        "bboxes": [(40.100, -105.300, 40.420, -104.700)],
        "description": "North Front Range places & playgrounds (Longmont, Lyons, Berthoud, Loveland)",
    },
}


def atomic_json_write(path, data):
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, suffix=".tmp") as handle:
        json.dump(data, handle, separators=(",", ":"))
        temp_path = handle.name
    os.replace(temp_path, path)
    os.chmod(path, 0o644)


def compact_osm_element(element, precision=6):
    """Strip non-routing fields and round coordinates to ~0.1m while keeping topology and tags intact."""
    el_type = element.get("type")
    if el_type == "node":
        compact = {
            "type": "node",
            "id": element["id"],
            "lat": round(float(element["lat"]), precision),
            "lon": round(float(element["lon"]), precision),
        }
        tags = element.get("tags")
        if tags:
            compact["tags"] = tags
        return compact
    if el_type == "way":
        compact = {
            "type": "way",
            "id": element["id"],
            "nodes": element.get("nodes", []),
        }
        tags = element.get("tags")
        if tags:
            compact["tags"] = tags
        return compact
    return None


# Hierarchy priority for OSM route=bicycle networks (higher rank wins when a way belongs to multiple)
_BIKE_ROUTE_NETWORK_RANK = {
    "lcn": 1,
    "rcn": 2,
    "ncn": 3,
}


def normalize_bike_route_network(raw_network):
    val = str(raw_network or "").strip().lower()
    if val in _BIKE_ROUTE_NETWORK_RANK:
        return val
    return "lcn"


def extract_bike_route_way_membership(elements):
    """Build {way_id: {bike_route_network, bike_route_name, bike_route_ref}} from OSM bicycle route relations."""
    membership = {}
    for element in elements:
        if element.get("type") != "relation":
            continue
        tags = element.get("tags") or {}
        if tags.get("type") != "route" or tags.get("route") != "bicycle":
            continue
        raw_network = str(tags.get("network") or "").strip().lower()
        name = str(tags.get("name") or "").strip()
        ref = str(tags.get("ref") or "").strip()
        # Require either an explicit lcn/rcn/ncn network or a signed name/ref
        if raw_network not in _BIKE_ROUTE_NETWORK_RANK and not name and not ref:
            continue
        network = normalize_bike_route_network(raw_network)
        rank = _BIKE_ROUTE_NETWORK_RANK[network]
        members = element.get("members") or []
        for member in members:
            if member.get("type") != "way":
                continue
            way_id = member.get("ref")
            if way_id is None:
                continue
            try:
                way_id = int(way_id)
            except (TypeError, ValueError):
                continue
            prev = membership.get(way_id)
            candidate_score = (rank, 1 if name else 0, 1 if ref else 0)
            if prev is None or candidate_score > prev["_score"]:
                info = {
                    "bike_route_network": network,
                    "_score": candidate_score,
                }
                if name:
                    info["bike_route_name"] = name
                if ref:
                    info["bike_route_ref"] = ref
                membership[way_id] = info
    # Strip internal score key
    for info in membership.values():
        info.pop("_score", None)
    return membership


def apply_bike_route_membership(elements, membership):
    """Propagate signed bicycle route metadata onto member way elements in-place."""
    if not membership:
        return 0
    tagged = 0
    for el in elements:
        if el.get("type") != "way":
            continue
        info = membership.get(el.get("id"))
        if not info:
            continue
        tags = el.setdefault("tags", {})
        prev_rank = _BIKE_ROUTE_NETWORK_RANK.get(str(tags.get("bike_route_network") or "").lower(), 0)
        new_rank = _BIKE_ROUTE_NETWORK_RANK.get(info.get("bike_route_network", ""), 0)
        if new_rank >= prev_rank:
            tags["bike_route_network"] = info["bike_route_network"]
            if info.get("bike_route_name"):
                tags["bike_route_name"] = info["bike_route_name"]
            if info.get("bike_route_ref"):
                tags["bike_route_ref"] = info["bike_route_ref"]
        tagged += 1
    return tagged


def merge_and_dedupe_elements(element_batches):
    all_raw = []
    for batch in element_batches:
        all_raw.extend(batch)
    bike_route_membership = extract_bike_route_way_membership(all_raw)

    seen = {}
    merged = []
    for element in all_raw:
        compact = compact_osm_element(element)
        if not compact:
            continue
        key = (compact["type"], compact["id"])
        existing = seen.get(key)
        if existing is not None:
            # Preserve bike_route_* tags if discovered in a later batch
            if compact["type"] == "way" and compact.get("tags"):
                for rk in ("bike_route_network", "bike_route_name", "bike_route_ref"):
                    if rk in compact["tags"] and rk not in (existing.get("tags") or {}):
                        existing.setdefault("tags", {})[rk] = compact["tags"][rk]
            continue
        seen[key] = compact
        merged.append(compact)

    apply_bike_route_membership(merged, bike_route_membership)
    return merged


def fetch_overpass_bbox(bbox):
    s, w, n, e = bbox
    query = f"""
    [out:json][timeout:180];
    (
      way["highway"]({s},{w},{n},{e});
      relation["type"="route"]["route"="bicycle"]({s},{w},{n},{e});
    );
    out body;
    >;
    out body qt;
    """
    payload = urllib.parse.urlencode({"data": query}).encode("utf-8")
    errors = []
    for url in OVERPASS_URLS:
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"User-Agent": "BoulderCasualBikeRouter/1.0 (OSM Tile Sync)"},
        )
        try:
            with urllib.request.urlopen(req, timeout=200) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("elements", [])
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    raise RuntimeError("All Overpass endpoints failed: " + "; ".join(errors))


def fetch_overpass_bike_relations(bbox):
    """Fetch only `relation[type=route][route=bicycle]` elements for a bbox (lightweight enrichment)."""
    s, w, n, e = bbox
    query = f"""
    [out:json][timeout:90];
    relation["type"="route"]["route"="bicycle"]({s},{w},{n},{e});
    out body;
    """
    payload = urllib.parse.urlencode({"data": query}).encode("utf-8")
    errors = []
    for url in OVERPASS_URLS:
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"User-Agent": "BoulderCasualBikeRouter/1.0 (OSM Bike Relations)"},
        )
        try:
            with urllib.request.urlopen(req, timeout=100) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("elements", [])
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    raise RuntimeError("All Overpass endpoints failed: " + "; ".join(errors))


def _run_osmium(args, mount_dirs):
    """Run osmium locally if installed, otherwise via a disposable Docker container."""
    osmium_bin = shutil.which("osmium")
    if osmium_bin:
        subprocess.run([osmium_bin, *args], check=True)
        return
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError(
            "osmium CLI (or docker) is required for --pbf mode. Install with "
            "`brew install osmium-tool` or `apt-get install osmium-tool`."
        )
    cmd = [docker_bin, "run", "--rm"]
    for host_dir in sorted(set(mount_dirs)):
        abs_dir = os.path.abspath(host_dir)
        cmd.extend(["-v", f"{abs_dir}:{abs_dir}"])
    # Use a tiny Debian image installing osmium-tool on the fly if no prebuilt image is cached
    osmium_image = os.environ.get("OSMIUM_DOCKER_IMAGE", "boulder-osmium-tool:local")
    inspect = subprocess.run([docker_bin, "image", "inspect", osmium_image], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if inspect.returncode != 0:
        dockerfile = "FROM debian:bookworm-slim\nRUN apt-get update && apt-get install -y --no-install-recommends osmium-tool && rm -rf /var/lib/apt/lists/*\nENTRYPOINT [\"osmium\"]\n"
        subprocess.run([docker_bin, "build", "-t", osmium_image, "-"], input=dockerfile.encode("utf-8"), check=True)
    cmd.append(osmium_image)
    cmd.extend(args)
    subprocess.run(cmd, check=True)


def download_geofabrik_colorado_pbf(dest_path, url=GEOFABRIK_COLORADO_PBF_URL):
    """Download Geofabrik Colorado .osm.pbf atomically to dest_path."""
    dest_abs = os.path.abspath(dest_path)
    os.makedirs(os.path.dirname(dest_abs), exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ColoradoBikeMap/1.0 (Geofabrik PBF Sync)"},
    )
    print(f"[OSM] Downloading {url} -> {dest_abs}...")
    with tempfile.NamedTemporaryFile("wb", dir=os.path.dirname(dest_abs), delete=False, suffix=".pbf.tmp") as tmp:
        tmp_path = tmp.name
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                shutil.copyfileobj(resp, tmp, length=1024 * 1024)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
    os.replace(tmp_path, dest_abs)
    os.chmod(dest_abs, 0o644)
    size_mb = os.path.getsize(dest_abs) / (1024 * 1024)
    print(f"[OSM] Downloaded {os.path.basename(dest_abs)} ({size_mb:.2f} MB)")
    return dest_abs


def clip_unified_pbf(pbf_path, bbox=None, out_path=None):
    """Clip a Geofabrik .osm.pbf to UNIFIED_SERVICE_BBOX and filter to highways + bicycle routes.

    Writes directly to `backend/front_range.osm.pbf` (atomic replace) for native Rust PBF streaming.
    """
    abs_pbf = os.path.abspath(pbf_path)
    if not os.path.exists(abs_pbf):
        raise FileNotFoundError(f"PBF file not found: {abs_pbf}")

    if bbox is None:
        from graph_cache import UNIFIED_SERVICE_BBOX
        bbox = UNIFIED_SERVICE_BBOX
    s, w, n, e = bbox

    if out_path is None:
        out_path = os.path.join(BACKEND_DIR, UNIFIED_PBF_FILENAME)
    out_abs = os.path.abspath(out_path)
    out_dir = os.path.dirname(out_abs)
    os.makedirs(out_dir, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="osm-unified-pbf-") as tmpdir:
        clipped = os.path.join(tmpdir, "clipped.osm.pbf")
        filtered = os.path.join(tmpdir, "filtered.osm.pbf")
        mount_dirs = [os.path.dirname(abs_pbf), tmpdir]
        print(f"[OSM] Clipping {os.path.basename(abs_pbf)} to bbox ({s}, {w}, {n}, {e})...")
        _run_osmium(
            ["extract", "-b", f"{w},{s},{e},{n}", "--strategy=complete_ways", abs_pbf, "-o", clipped],
            mount_dirs,
        )
        print("[OSM] Filtering clipped PBF to w/highway and r/route=bicycle...")
        _run_osmium(
            ["tags-filter", clipped, "w/highway", "r/route=bicycle", "-o", filtered],
            mount_dirs,
        )
        if not os.path.isfile(filtered) or os.path.getsize(filtered) == 0:
            raise ValueError("osmium tags-filter produced empty front_range.osm.pbf")

        fd, tmp_dest = tempfile.mkstemp(dir=out_dir, suffix=".osm.pbf.tmp")
        os.close(fd)
        try:
            shutil.copy2(filtered, tmp_dest)
            os.chmod(tmp_dest, 0o644)
            os.replace(tmp_dest, out_abs)
        except Exception:
            if os.path.exists(tmp_dest):
                os.unlink(tmp_dest)
            raise

    size_mb = os.path.getsize(out_abs) / (1024 * 1024)
    print(f"[OSM] Saved {os.path.basename(out_abs)} ({size_mb:.2f} MB)")
    return out_abs


def extract_tile_from_pbf(pbf_path, bboxes):
    """Clip bboxes from a local .osm.pbf using osmium CLI into Overpass-compatible elements."""
    abs_pbf = os.path.abspath(pbf_path)
    if not os.path.exists(abs_pbf):
        raise FileNotFoundError(f"PBF file not found: {abs_pbf}")

    batches = []
    with tempfile.TemporaryDirectory(prefix="osm-pbf-clip-") as tmpdir:
        mount_dirs = [os.path.dirname(abs_pbf), tmpdir]
        for idx, (s, w, n, e) in enumerate(bboxes):
            clipped = os.path.join(tmpdir, f"clip_{idx}.osm.pbf")
            filtered = os.path.join(tmpdir, f"highways_{idx}.osm.pbf")
            opl_path = os.path.join(tmpdir, f"highways_{idx}.opl")
            _run_osmium(
                ["extract", "-b", f"{w},{s},{e},{n}", "--strategy=complete_ways", abs_pbf, "-o", clipped],
                mount_dirs,
            )
            _run_osmium(
                ["tags-filter", clipped, "w/highway", "r/route=bicycle", "-o", filtered],
                mount_dirs,
            )
            _run_osmium(
                ["cat", filtered, "-o", opl_path],
                mount_dirs,
            )
            batches.append(_parse_opl_file(opl_path))
    return merge_and_dedupe_elements(batches)


def extract_places_from_pbf(pbf_path, bboxes):
    """Clip named place POIs from a local .osm.pbf into place-sync JSON elements."""
    abs_pbf = os.path.abspath(pbf_path)
    if not os.path.exists(abs_pbf):
        raise FileNotFoundError(f"PBF file not found: {abs_pbf}")

    place_filters = [
        "nwr/amenity",
        "nwr/shop",
        "nwr/tourism",
        "nwr/leisure",
        "nwr/natural",
        "nwr/historic",
        "nwr/public_transport",
        "nwr/place",
        "n/highway=bus_stop",
        "nw/highway=pedestrian",
        "nwr/highway=trailhead",
    ]
    batches = []
    with tempfile.TemporaryDirectory(prefix="osm-pbf-places-") as tmpdir:
        mount_dirs = [os.path.dirname(abs_pbf), tmpdir]
        for idx, (s, w, n, e) in enumerate(bboxes):
            clipped = os.path.join(tmpdir, f"clip_{idx}.osm.pbf")
            filtered = os.path.join(tmpdir, f"places_{idx}.osm.pbf")
            opl_path = os.path.join(tmpdir, f"places_{idx}.opl")
            _run_osmium(
                ["extract", "-b", f"{w},{s},{e},{n}", "--strategy=complete_ways", abs_pbf, "-o", clipped],
                mount_dirs,
            )
            _run_osmium(
                ["tags-filter", clipped, *place_filters, "-o", filtered],
                mount_dirs,
            )
            _run_osmium(
                ["cat", filtered, "-o", opl_path],
                mount_dirs,
            )
            batches.append(_parse_opl_file(opl_path))

    # Build node coordinate lookup so ways get center coordinates and only named POIs are saved
    node_coords = {}
    raw_elements = merge_and_dedupe_elements(batches)
    for el in raw_elements:
        if el["type"] == "node":
            node_coords[el["id"]] = (el["lat"], el["lon"])

    places = []
    for el in raw_elements:
        tags = el.get("tags") or {}
        if not tags.get("name"):
            continue
        if el["type"] == "node":
            places.append(el)
        elif el["type"] == "way":
            coords = [node_coords[nid] for nid in el.get("nodes", []) if nid in node_coords]
            if not coords:
                continue
            lat = round(sum(c[0] for c in coords) / len(coords), 6)
            lon = round(sum(c[1] for c in coords) / len(coords), 6)
            places.append({
                "type": "way",
                "id": el["id"],
                "center": {"lat": lat, "lon": lon},
                "tags": tags,
            })
    return places


_OPL_ESCAPE_RE = re.compile(r"%([0-9a-fA-F]+)%")


def decode_opl_string(value):
    """Decode Osmium OPL `%<hex>%` unicode escapes (e.g. `%20%` -> space)."""
    return _OPL_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), value)


def _decode_opl_tags(tag_token):
    if not tag_token or tag_token == "T":
        return {}
    tags = {}
    for pair in tag_token[1:].split(","):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        tags[decode_opl_string(k)] = decode_opl_string(v)
    return tags


def _parse_opl_members(member_token):
    if not member_token or member_token == "M":
        return []
    members = []
    for item in member_token[1:].split(","):
        if not item:
            continue
        ref_part, _, role = item.partition("@")
        if len(ref_part) < 2:
            continue
        m_kind = ref_part[0]
        m_type = {"n": "node", "w": "way", "r": "relation"}.get(m_kind)
        if not m_type:
            continue
        try:
            ref_id = int(ref_part[1:])
        except ValueError:
            continue
        members.append({"type": m_type, "ref": ref_id, "role": decode_opl_string(role)})
    return members


def _parse_opl_file(opl_path):
    """Parse osmium OPL output into Overpass-compatible node/way/relation dicts."""
    elements = []
    with open(opl_path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            tokens = line.split(" ")
            kind = tokens[0][0]
            el_id = int(tokens[0][1:])
            tags = {}
            lat = lon = None
            nodes = []
            members = []
            for tok in tokens[1:]:
                if tok.startswith("T"):
                    tags = _decode_opl_tags(tok)
                elif tok.startswith("x"):
                    lon = float(tok[1:])
                elif tok.startswith("y"):
                    lat = float(tok[1:])
                elif tok.startswith("N"):
                    raw_nodes = tok[1:]
                    if raw_nodes:
                        nodes = [int(n[1:]) for n in raw_nodes.split(",") if n.startswith("n")]
                elif tok.startswith("M"):
                    members = _parse_opl_members(tok)
            if kind == "n" and lat is not None and lon is not None:
                el = {"type": "node", "id": el_id, "lat": lat, "lon": lon}
                if tags:
                    el["tags"] = tags
                elements.append(el)
            elif kind == "w" and nodes:
                el = {"type": "way", "id": el_id, "nodes": nodes}
                if tags:
                    el["tags"] = tags
                elements.append(el)
            elif kind == "r" and members:
                el = {"type": "relation", "id": el_id, "members": members}
                if tags:
                    el["tags"] = tags
                elements.append(el)
    return elements


def sync_tile(tile_name, backend_dir=BACKEND_DIR, pbf_path=None):
    tile = OSM_TILES[tile_name]
    out_path = os.path.join(backend_dir, tile["filename"])
    if pbf_path:
        print(f"[OSM] Extracting tile '{tile_name}' from {pbf_path}...")
        elements = extract_tile_from_pbf(pbf_path, tile["bboxes"])
    else:
        print(f"[OSM] Fetching tile '{tile_name}' ({len(tile['bboxes'])} bbox(es)) from Overpass...")
        batches = []
        for idx, bbox in enumerate(tile["bboxes"], 1):
            print(f"  - bbox {idx}/{len(tile['bboxes'])}: {bbox}")
            batches.append(fetch_overpass_bbox(bbox))
        elements = merge_and_dedupe_elements(batches)

    node_count = sum(1 for el in elements if el["type"] == "node")
    way_count = sum(1 for el in elements if el["type"] == "way")
    if node_count == 0 or way_count == 0:
        raise ValueError(f"Tile '{tile_name}' produced empty OSM data (nodes={node_count}, ways={way_count})")

    atomic_json_write(out_path, {"elements": elements})
    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"[OSM] Saved {tile['filename']} ({node_count:,} nodes, {way_count:,} ways, {size_mb:.2f} MB)")
    return out_path


def main():
    parser = argparse.ArgumentParser(description="Sync Front Range OSM data via Geofabrik .osm.pbf or legacy Overpass tiles")
    parser.add_argument(
        "--unified",
        action="store_true",
        help="Clip Geofabrik Colorado .osm.pbf to UNIFIED_SERVICE_BBOX -> backend/front_range.osm.pbf",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help=f"Download latest Colorado PBF from {GEOFABRIK_COLORADO_PBF_URL} into --pbf (or /tmp/colorado-latest.osm.pbf)",
    )
    parser.add_argument(
        "--out",
        help=f"Output path for --unified PBF (default: backend/{UNIFIED_PBF_FILENAME})",
    )
    parser.add_argument(
        "--tile",
        action="append",
        choices=list(OSM_TILES.keys()),
        help="Legacy JSON tile(s) to refresh. Repeat flag for multiple tiles.",
    )
    parser.add_argument(
        "--pbf",
        help=f"Optional local Colorado .osm.pbf path (e.g. from {GEOFABRIK_COLORADO_PBF_URL})",
    )
    parser.add_argument(
        "--places",
        action="store_true",
        help="Also extract named place POIs into backend/<tile>_place_osm_data.json (requires --pbf)",
    )
    parser.add_argument(
        "--places-only",
        action="store_true",
        help="Extract only named place POIs into backend/<tile>_place_osm_data.json without writing legacy routing JSON (requires --pbf)",
    )
    parser.add_argument(
        "--enrich-bike-relations",
        action="store_true",
        help="Fetch route=bicycle relations for the unified bbox and propagate bike_route_* tags onto existing local OSM JSON tiles",
    )
    args = parser.parse_args()

    if args.enrich_bike_relations:
        # Enrich existing local OSM tile JSONs in-place with signed bicycle route relation metadata
        from graph_cache import UNIFIED_SERVICE_BBOX
        rel_elements = fetch_overpass_bike_relations(UNIFIED_SERVICE_BBOX)
        membership = extract_bike_route_way_membership(rel_elements)
        print(f"[OSM] Loaded {len(rel_elements)} bicycle route relations covering {len(membership)} member ways")
        target_tiles = args.tile or ["boulder", "broomfield", "corridor", "denver_corridor", "denver_metro"]
        for tile_name in target_tiles:
            path = os.path.join(BACKEND_DIR, OSM_TILES[tile_name]["filename"])
            if not os.path.exists(path):
                print(f"[OSM] Skipping missing tile {path}")
                continue
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            elements = data.get("elements", [])
            tagged = apply_bike_route_membership(elements, membership)
            atomic_json_write(path, {"elements": elements})
            print(f"[OSM] Enriched {OSM_TILES[tile_name]['filename']}: tagged {tagged} member ways")
        ok, reason = invalidate_unified_cache()
        print(f"[OSM] Proactively invalidated unified graph cache ({UNIFIED_GRAPH_ID}): {reason}")
        return

    pbf_path = args.pbf
    if args.download:
        pbf_path = pbf_path or "/tmp/colorado-latest.osm.pbf"
        download_geofabrik_colorado_pbf(pbf_path)

    # Default to unified PBF clip when --unified is set, or when --pbf/--download is used without --tile
    if args.unified or (pbf_path and not args.tile and not args.places and not args.places_only):
        if not pbf_path:
            pbf_path = "/tmp/colorado-latest.osm.pbf"
            if not os.path.exists(pbf_path):
                download_geofabrik_colorado_pbf(pbf_path)
        clip_unified_pbf(pbf_path, out_path=args.out)
        ok, reason = invalidate_unified_cache()
        print(f"[OSM] Proactively invalidated unified graph cache ({UNIFIED_GRAPH_ID}): {reason}")
        return

    tiles = args.tile or ["corridor"]
    replaced = False
    try:
        for tile_name in tiles:
            if not args.places_only:
                sync_tile(tile_name, BACKEND_DIR, pbf_path=pbf_path)
                replaced = True
            if args.places or args.places_only:
                if not pbf_path:
                    raise RuntimeError("--places extraction requires --pbf")
                places = extract_places_from_pbf(pbf_path, OSM_TILES[tile_name]["bboxes"])
                places_path = os.path.join(BACKEND_DIR, f"{tile_name}_place_osm_data.json")
                atomic_json_write(places_path, {"elements": places})
                size_mb = os.path.getsize(places_path) / (1024 * 1024)
                print(f"[OSM] Saved {os.path.basename(places_path)} ({len(places):,} places, {size_mb:.2f} MB)")
    finally:
        if replaced:
            ok, reason = invalidate_unified_cache()
            print(f"[OSM] Proactively invalidated unified graph cache ({UNIFIED_GRAPH_ID}): {reason}")


if __name__ == "__main__":
    main()
