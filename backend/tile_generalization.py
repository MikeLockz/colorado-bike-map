"""Multi-scale zoom-adaptive corridor generalization for bike-routes vector tiles.

Keeps Front Range bike-routes vector tiles clean and continuous at overview and
neighborhood zooms (z8-z14) while preserving 100% of real street-level geometry
(sidewalks on both sides of the street, dual curb-edge bike lanes, crosswalks)
at z15+:

- **Zero permanent data loss (default)**: `apply_multiscale_corridor_generalization`
  assigns zoom-tiered `tippecanoe.minzoom` thresholds instead of deleting geometry:
  - z8-z11 (regional): parallel duplicates within ~85 m defer to z12+
  - z12-z13 (city/corridor): parallel duplicates within ~52 m defer to z14+
  - z14 (neighborhood): close parallel duplicates within ~28 m defer to z15+
  - Orphaned short stubs/crosswalks (<= 48 m) and disconnected dead-end sidepath
    islands (<= 220 m) defer to z15+
  - z15+ (street level): 100% of original geometry renders continuously with full detail.

- **Continuity-first side selection at z8-z14**: When collapsing opposite-side
  generic detached sidewalks (`path_subtype == "sidepath"`, empty `label_name`)
  at z8-z14, segments that directly continue surviving primary trails/paths on the
  same side of the street (`<= 5 m` touch) and form through-connected chains beat
  partially-interrupted opposite-side sidewalks and dead-end leaves, preventing
  disjointed cross-street zigzags.

Collinear end-to-end segments along the same street/trail never suppress or nibble
each other because `_OrientedSpatialGrid` projects onto exact oriented micro-segments
with zero longitudinal slack at `perp == 0`.
"""

import heapq
import math
from collections import Counter, defaultdict

DEFAULT_TIER_MIN_ZOOM = {
    1: 8,
    2: 10,
    3: 12,
    4: 13,
    5: 15,
}

# Within the same bike_tier, prefer prominent / continuous road-centerline spines
# over fragmented curb-offset sidepaths and lower-hierarchy facilities.
_FACILITY_PROMINENCE_RANK = {
    ("featured", ""): 0,
    ("protected", ""): 1,
    ("paths", "paved"): 2,
    ("lanes", ""): 3,
    ("paths", "sidepath"): 4,
    ("paths", "soft"): 5,
    ("designated", ""): 6,
    ("connectors", "crosswalk"): 7,
}


def polyline_length_m(coords):
    """Approximate polyline length in meters using local equirectangular projection."""
    total = 0.0
    for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
        cos_lat = math.cos(math.radians((float(y1) + float(y2)) * 0.5))
        total += math.hypot(
            (float(x2) - float(x1)) * 111320.0 * cos_lat,
            (float(y2) - float(y1)) * 110540.0,
        )
    return total


class _OrientedSpatialGrid:
    """Uniform lat/lon grid storing oriented line micro-segments for exact abreast queries."""

    def __init__(self, cell_deg=0.0006):
        self.cell_deg = float(cell_deg)
        self.inv_cell = 1.0 / self.cell_deg
        self.cells = {}
        self.max_seg_len_m = 0.0

    def add_line(self, coords, step_m=15.0, tag=""):
        if not coords or len(coords) < 2:
            return
        cos_lat = math.cos(math.radians(float(coords[0][1])))
        sx = 111320.0 * cos_lat
        inv = self.inv_cell
        cells = self.cells
        for a, b in zip(coords, coords[1:]):
            ax, ay = float(a[0]), float(a[1])
            bx, by = float(b[0]), float(b[1])
            dx = (bx - ax) * sx
            dy = (by - ay) * 110540.0
            dist = math.hypot(dx, dy)
            if dist <= 1e-6:
                continue
            tx, ty = dx / dist, dy / dist
            steps = max(1, int(math.ceil(dist / step_m)))
            seg_len = dist / steps
            if seg_len > self.max_seg_len_m:
                self.max_seg_len_m = seg_len
            for k in range(steps):
                t0 = k / steps
                t1 = (k + 1) / steps
                x0 = ax + (bx - ax) * t0
                y0 = ay + (by - ay) * t0
                x1 = ax + (bx - ax) * t1
                y1 = ay + (by - ay) * t1
                mx = 0.5 * (x0 + x1)
                my = 0.5 * (y0 + y1)
                key = (int(math.floor(mx * inv)), int(math.floor(my * inv)))
                item = (x0, y0, tx, ty, seg_len, tag)
                bucket = cells.get(key)
                if bucket is None:
                    cells[key] = [item]
                else:
                    bucket.append(item)

    def has_parallel_abreast(
        self,
        lon,
        lat,
        radius_m,
        cos_lat,
        tx,
        ty,
        min_alignment=0.84,
        max_along_m=4.0,
        require_tag=None,
    ):
        """Return True iff (lon, lat) lies directly abreast of an indexed micro-segment.

        Projects onto each stored micro-segment `[0, seg_len]` with longitudinal slack
        proportional to lateral separation (`min(max_along_m, 0.25 * perp)`). At `perp == 0`
        (collinear end-to-end continuations) slack is strictly 0 m, preventing self-nibbling
        across shared endpoints while still bridging outer-bend wedges on curved corridors.
        """
        if not self.cells or (tx == 0.0 and ty == 0.0):
            return False
        sx = 111320.0 * cos_lat
        search_r = radius_m + 0.5 * max(self.max_seg_len_m, 15.0) + max_along_m + 4.0
        r_lat = search_r / 110540.0
        r_lon = search_r / sx if sx > 0 else r_lat
        inv = self.inv_cell
        cx0 = int(math.floor((lon - r_lon) * inv))
        cx1 = int(math.floor((lon + r_lon) * inv))
        cy0 = int(math.floor((lat - r_lat) * inv))
        cy1 = int(math.floor((lat + r_lat) * inv))
        cells = self.cells
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                segs = cells.get((cx, cy))
                if not segs:
                    continue
                for x0, y0, ptx, pty, seg_len, ptag in segs:
                    if require_tag is not None and ptag != require_tag:
                        continue
                    if abs(tx * ptx + ty * pty) < min_alignment:
                        continue
                    vx = (lon - x0) * sx
                    vy = (lat - y0) * 110540.0
                    perp = abs(vx * (-pty) + vy * ptx)
                    if perp > radius_m:
                        continue
                    along = vx * ptx + vy * pty
                    slack = min(max_along_m, 0.25 * perp)
                    if -slack <= along <= seg_len + slack:
                        return True
        return False

    def is_inside_corridor_envelope(self, lon, lat, radius_m, cos_lat, max_along_m=12.0):
        """Return True iff (lon, lat) lies abreast of an indexed corridor segment (any query angle)."""
        if not self.cells:
            return False
        sx = 111320.0 * cos_lat
        search_r = radius_m + 0.5 * max(self.max_seg_len_m, 15.0) + max_along_m + 4.0
        r_lat = search_r / 110540.0
        r_lon = search_r / sx if sx > 0 else r_lat
        inv = self.inv_cell
        cx0 = int(math.floor((lon - r_lon) * inv))
        cx1 = int(math.floor((lon + r_lon) * inv))
        cy0 = int(math.floor((lat - r_lat) * inv))
        cy1 = int(math.floor((lat + r_lat) * inv))
        cells = self.cells
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                segs = cells.get((cx, cy))
                if not segs:
                    continue
                for x0, y0, ptx, pty, seg_len, _ in segs:
                    vx = (lon - x0) * sx
                    vy = (lat - y0) * 110540.0
                    perp = abs(vx * (-pty) + vy * ptx)
                    if perp > radius_m:
                        continue
                    along = vx * ptx + vy * pty
                    if -max_along_m <= along <= seg_len + max_along_m:
                        return True
        return False


def _subdivide_line(coords, sample_step_m=10.0):
    cos_lat = math.cos(math.radians(float(coords[0][1])))
    sx = 111320.0 * cos_lat
    sub_pts = [[float(coords[0][0]), float(coords[0][1])]]
    seg_lens = []
    seg_dirs = []
    for a, b in zip(coords, coords[1:]):
        ax, ay = float(a[0]), float(a[1])
        bx, by = float(b[0]), float(b[1])
        dx = (bx - ax) * sx
        dy = (by - ay) * 110540.0
        dist = math.hypot(dx, dy)
        tx, ty = (dx / dist, dy / dist) if dist > 1e-6 else (0.0, 0.0)
        n = max(1, int(math.ceil(dist / sample_step_m)))
        step_len = dist / n
        for k in range(1, n + 1):
            t = k / n
            sub_pts.append([ax + (bx - ax) * t, ay + (by - ay) * t])
            seg_lens.append(step_len)
            seg_dirs.append((tx, ty))
    return sub_pts, seg_lens, seg_dirs, cos_lat


def _smooth_zoom_labels(
    labels,
    seg_lens,
    base_z,
    min_promote_m=28.0,
    min_defer_m=28.0,
    max_end_trim_m=12.0,
):
    """Smooth tiny flickers in per-segment minzoom arrays without discarding geometry."""
    n = len(labels)
    if n == 0:
        return labels
    out = list(labels)

    # Pass 1: Promote tiny deferred blips (< min_defer_m) surrounded by lower zoom
    i = 0
    while i < n:
        z = out[i]
        j = i + 1
        run_len = seg_lens[i]
        while j < n and out[j] == z:
            run_len += seg_lens[j]
            j += 1
        if z > base_z and run_len < min_defer_m:
            left_z = out[i - 1] if i > 0 else base_z
            right_z = out[j] if j < n else base_z
            if left_z < z and right_z < z:
                fill_z = max(left_z, right_z)
                for k in range(i, j):
                    out[k] = fill_z
        i = j

    # Pass 2: Absorb tiny low-zoom islands sandwiched between deferred runs (or tiny end nubs)
    i = 0
    while i < n:
        z = out[i]
        j = i + 1
        run_len = seg_lens[i]
        while j < n and out[j] == z:
            run_len += seg_lens[j]
            j += 1
        if run_len < min_promote_m:
            left_z = out[i - 1] if i > 0 else None
            right_z = out[j] if j < n else None
            if left_z is not None and right_z is not None and left_z > z and right_z > z:
                fill_z = min(left_z, right_z)
                for k in range(i, j):
                    out[k] = fill_z
            elif left_z is None and right_z is not None and right_z > z and run_len < max_end_trim_m:
                for k in range(i, j):
                    out[k] = right_z
            elif right_z is None and left_z is not None and left_z > z and run_len < max_end_trim_m:
                for k in range(i, j):
                    out[k] = left_z
        i = j

    return out


def _is_generic_sidepath(props):
    """Return True for unnamed, non-featured roadside detached sidewalks/sidepaths."""
    return (
        str(props.get("route_category") or "") == "paths"
        and str(props.get("path_subtype") or "") == "sidepath"
        and not str(props.get("featured_route") or "").strip()
        and not str(props.get("label_name") or "").strip()
    )


def _clip_line_against_oriented_grid(
    coords,
    grid,
    radius_m,
    min_alignment=0.84,
    max_along_m=4.0,
    min_suppress_m=24.0,
    min_keep_m=18.0,
):
    """Clip sub-segments of `coords` running parallel abreast of `grid`, preserving branches."""
    if not grid.cells or len(coords) < 2:
        return [coords]
    sub_pts, seg_lens, seg_dirs, cos_lat = _subdivide_line(coords, sample_step_m=8.0)
    covered = [
        grid.has_parallel_abreast(
            0.5 * (a[0] + b[0]),
            0.5 * (a[1] + b[1]),
            radius_m,
            cos_lat,
            tx,
            ty,
            min_alignment=min_alignment,
            max_along_m=max_along_m,
        )
        for a, b, (tx, ty) in zip(sub_pts, sub_pts[1:], seg_dirs)
    ]
    if all(covered):
        return []
    if not any(covered):
        return [coords]

    # Smooth tiny covered blips (< min_suppress_m) surrounded by uncovered geometry
    keep = [not c for c in covered]
    n = len(keep)
    i = 0
    while i < n:
        if not keep[i]:
            j = i
            run_len = 0.0
            while j < n and not keep[j]:
                run_len += seg_lens[j]
                j += 1
            if run_len < min_suppress_m and i > 0 and j < n:
                for k in range(i, j):
                    keep[k] = True
            i = j
        else:
            i += 1

    runs = []
    cur = []
    cur_len = 0.0
    for idx, is_kept in enumerate(keep):
        if is_kept:
            if not cur:
                cur = [sub_pts[idx], sub_pts[idx + 1]]
                cur_len = seg_lens[idx]
            else:
                cur.append(sub_pts[idx + 1])
                cur_len += seg_lens[idx]
        else:
            if cur:
                if cur_len >= min_keep_m:
                    runs.append(cur)
                cur = []
                cur_len = 0.0
    if cur and cur_len >= min_keep_m:
        runs.append(cur)
    return runs


def _make_endpoint_snapper(snap_m=14.0):
    inv = 1.0 / 0.00025
    grid = defaultdict(list)
    nodes = []

    def get_or_add(lon, lat):
        cos_lat = math.cos(math.radians(lat))
        sx = 111320.0 * cos_lat
        cx, cy = int(math.floor(lon * inv)), int(math.floor(lat * inv))
        best_id = None
        best_d2 = snap_m * snap_m
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for nx, ny, nid in grid.get((cx + dcx, cy + dcy), ()):
                    d2 = ((nx - lon) * sx) ** 2 + ((ny - lat) * 110540.0) ** 2
                    if d2 <= best_d2:
                        best_d2 = d2
                        best_id = nid
        if best_id is not None:
            return best_id
        nid = len(nodes)
        nodes.append((lon, lat))
        grid[(cx, cy)].append((lon, lat, nid))
        return nid

    return get_or_add


def _side_priority_key(coords):
    avg_lon = sum(float(p[0]) for p in coords) / len(coords)
    avg_lat = sum(float(p[1]) for p in coords) / len(coords)
    dx_span = abs(float(coords[-1][0]) - float(coords[0][0])) * math.cos(math.radians(avg_lat))
    dy_span = abs(float(coords[-1][1]) - float(coords[0][1]))
    return round(avg_lon, 5) if dy_span >= dx_span else -round(avg_lat, 5)


def deduplicate_corridor_sidepaths_and_dual_lanes(
    geojson,
    sidepath_radius_m=28.0,
    dual_lane_radius_m=25.0,
    min_alignment=0.84,
    anchor_snap_m=32.0,
    orphan_max_len_m=220.0,
    return_stats=False,
):
    """Permanently deduplicate redundant roadside generic sidepaths and dual curb-edge bike lanes.

    Preserves 100% of named/featured trails, unique sidepath branches diverging from roads,
    and standalone sidepaths with no parallel corridor partner.
    """
    features = geojson.get("features") or []
    stats = Counter()

    # Step 1: Index ALL original primary corridors (BEFORE collapsing dual curb-edge lanes)
    # so detached sidewalks on BOTH curbs of a dual-lane road are caught within `sidepath_radius_m`.
    # Also index anchor points across all non-generic-sidepath, non-connector routes for topology checks.
    primary_grid = _OrientedSpatialGrid(cell_deg=0.0005)
    anc_inv = 1.0 / 0.0004
    anc_grid = defaultdict(list)

    def _add_anchors(coords):
        sub_pts, _, _, _ = _subdivide_line(coords, sample_step_m=20.0)
        for ax, ay in sub_pts:
            anc_grid[(int(math.floor(ax * anc_inv)), int(math.floor(ay * anc_inv)))].append((ax, ay))

    def _is_near_anchor(pt):
        if not anc_grid:
            return False
        lon, lat = float(pt[0]), float(pt[1])
        cos_lat = math.cos(math.radians(lat))
        sx = 111320.0 * cos_lat
        r2 = anchor_snap_m * anchor_snap_m
        cx, cy = int(math.floor(lon * anc_inv)), int(math.floor(lat * anc_inv))
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for ax, ay in anc_grid.get((cx + dcx, cy + dcy), ()):
                    if ((ax - lon) * sx) ** 2 + ((ay - lat) * 110540.0) ** 2 <= r2:
                        return True
        return False

    for feat in features:
        geom = feat.get("geometry")
        if not geom or geom.get("type") != "LineString":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        props = feat.get("properties") or {}
        cat = str(props.get("route_category") or "")
        sub = str(props.get("path_subtype") or "")
        if cat == "connectors":
            continue
        if not _is_generic_sidepath(props):
            _add_anchors(coords)
            if (
                cat in ("lanes", "protected", "featured")
                or (cat == "paths" and sub in ("paved", "sidepath"))
            ):
                primary_grid.add_line(coords, step_m=15.0)

    # Step 2: Partition features; clip generic sidepaths against primary corridors immediately
    lanes_items = []
    other_items = []
    gen_sidepaths = []

    for orig_idx, feat in enumerate(features):
        geom = feat.get("geometry")
        if not geom or geom.get("type") != "LineString":
            other_items.append((orig_idx, 0, feat))
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            other_items.append((orig_idx, 0, feat))
            continue
        props = feat.get("properties") or {}
        cat = str(props.get("route_category") or "")
        featured_slug = str(props.get("featured_route") or "").strip()

        if cat == "lanes" and not featured_slug:
            try:
                tier = int(props.get("bike_tier") or 4)
            except (TypeError, ValueError):
                tier = 4
            length_m = polyline_length_m(coords)
            key = (
                tier,
                0 if str(props.get("label_name") or "").strip() else 1,
                0 if length_m >= 600.0 else 1,
                _side_priority_key(coords),
                -length_m,
                orig_idx,
            )
            lanes_items.append((key, orig_idx, feat))
        elif _is_generic_sidepath(props):
            runs = _clip_line_against_oriented_grid(
                coords,
                primary_grid,
                radius_m=sidepath_radius_m,
                min_alignment=min_alignment,
            )
            if not runs:
                stats["deduped_sidepaths_primary"] += 1
            elif len(runs) > 1 or runs[0] is not coords:
                stats["clipped_sidepaths_primary"] += 1
            for r_idx, run_coords in enumerate(runs):
                f_new = {
                    **feat,
                    "properties": dict(props),
                    "geometry": {"type": "LineString", "coordinates": run_coords},
                    "tippecanoe": dict(feat.get("tippecanoe") or {}),
                }
                gen_sidepaths.append((orig_idx, r_idx, f_new))
        else:
            other_items.append((orig_idx, 0, feat))

    # Step 3: Collapse dual curb-to-curb parallel on-street bike lanes (within `dual_lane_radius_m`)
    lanes_items.sort(key=lambda entry: entry[0])
    lanes_grid = _OrientedSpatialGrid(cell_deg=0.0005)
    kept_lanes = []
    for _, orig_idx, feat in lanes_items:
        coords = feat["geometry"]["coordinates"]
        runs = _clip_line_against_oriented_grid(
            coords,
            lanes_grid,
            radius_m=dual_lane_radius_m,
            min_alignment=min_alignment,
        )
        if not runs:
            stats["deduped_dual_lanes"] += 1
        elif len(runs) > 1 or runs[0] is not coords:
            stats["clipped_dual_lanes"] += 1
        for r_idx, run_coords in enumerate(runs):
            lanes_grid.add_line(run_coords, step_m=15.0)
            kept_lanes.append(
                (
                    orig_idx,
                    r_idx,
                    {
                        **feat,
                        "properties": dict(feat.get("properties") or {}),
                        "geometry": {"type": "LineString", "coordinates": run_coords},
                        "tippecanoe": dict(feat.get("tippecanoe") or {}),
                    },
                )
            )

    # Step 4: Identify dead-end generic sidepath branches via iterative degree-1 leaf peeling
    # so through-connecting sidepaths always beat parallel opposite-side dead-end sidewalks.
    get_node = _make_endpoint_snapper(snap_m=14.0)
    edge_nodes = []
    adj = defaultdict(set)
    node_is_anchor = {}
    for idx, (_, _, feat) in enumerate(gen_sidepaths):
        coords = feat["geometry"]["coordinates"]
        u = get_node(float(coords[0][0]), float(coords[0][1]))
        v = get_node(float(coords[-1][0]), float(coords[-1][1]))
        edge_nodes.append((u, v))
        adj[u].add(idx)
        adj[v].add(idx)
        node_is_anchor[u] = node_is_anchor.get(u, False) or _is_near_anchor(coords[0])
        node_is_anchor[v] = node_is_anchor.get(v, False) or _is_near_anchor(coords[-1])

    peeled = set()
    deg = {node: len(edges) for node, edges in adj.items()}
    queue = [node for node, d in deg.items() if d == 1 and not node_is_anchor.get(node, False)]
    while queue:
        node = queue.pop()
        for e_idx in list(adj[node]):
            if e_idx in peeled:
                continue
            peeled.add(e_idx)
            u, v = edge_nodes[e_idx]
            other = v if u == node else u
            deg[other] -= 1
            if deg[other] == 1 and not node_is_anchor.get(other, False):
                queue.append(other)

    # Step 5: Collapse opposite-side parallel generic sidepaths along the same street
    sp_order = []
    for idx, (orig_idx, r_idx, feat) in enumerate(gen_sidepaths):
        coords = feat["geometry"]["coordinates"]
        props = feat.get("properties") or {}
        try:
            tier = int(props.get("bike_tier") or 4)
        except (TypeError, ValueError):
            tier = 4
        length_m = polyline_length_m(coords)
        key = (
            1 if idx in peeled else 0,
            tier,
            0 if length_m >= 300.0 else 1,
            _side_priority_key(coords),
            -length_m,
            orig_idx,
            r_idx,
        )
        sp_order.append((key, orig_idx, r_idx, feat))

    sp_order.sort(key=lambda entry: entry[0])
    sp_grid = _OrientedSpatialGrid(cell_deg=0.0005)
    kept_sp = []
    for _, orig_idx, r_idx, feat in sp_order:
        coords = feat["geometry"]["coordinates"]
        runs = _clip_line_against_oriented_grid(
            coords,
            sp_grid,
            radius_m=sidepath_radius_m,
            min_alignment=min_alignment,
        )
        if not runs:
            stats["deduped_sidepaths_dual"] += 1
        elif len(runs) > 1 or runs[0] is not coords:
            stats["clipped_sidepaths_dual"] += 1
        for sub_i, run_coords in enumerate(runs):
            sp_grid.add_line(run_coords, step_m=15.0)
            kept_sp.append(
                (
                    orig_idx,
                    r_idx * 100 + sub_i,
                    {
                        **feat,
                        "properties": dict(feat.get("properties") or {}),
                        "geometry": {"type": "LineString", "coordinates": run_coords},
                        "tippecanoe": dict(feat.get("tippecanoe") or {}),
                    },
                )
            )

    # Step 6: Drop short floating orphan generic-sidepath islands left disconnected after clipping
    # (only when anchors exist in the dataset so isolated single-feature synthetic tests are unaffected).
    orphan_indices = set()
    if anc_grid and kept_sp:
        get_node2 = _make_endpoint_snapper(snap_m=14.0)
        adj2 = defaultdict(list)
        ep2 = []
        for idx, (_, _, feat) in enumerate(kept_sp):
            coords = feat["geometry"]["coordinates"]
            u = get_node2(float(coords[0][0]), float(coords[0][1]))
            v = get_node2(float(coords[-1][0]), float(coords[-1][1]))
            anchored = _is_near_anchor(coords[0]) or _is_near_anchor(coords[-1])
            ep2.append((u, v, anchored, polyline_length_m(coords)))
            adj2[u].append(idx)
            adj2[v].append(idx)

        visited = set()
        for idx in range(len(kept_sp)):
            if idx in visited:
                continue
            comp = []
            stack = [idx]
            visited.add(idx)
            has_anchor = False
            tot_len = 0.0
            while stack:
                cur = stack.pop()
                comp.append(cur)
                u, v, anc, ln = ep2[cur]
                if anc:
                    has_anchor = True
                tot_len += ln
                for nxt in adj2[u] + adj2[v]:
                    if nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
            if not has_anchor and tot_len <= orphan_max_len_m:
                orphan_indices.update(comp)

    if orphan_indices:
        stats["deduped_sidepaths_orphans"] += len(orphan_indices)
    final_sp = [item for idx, item in enumerate(kept_sp) if idx not in orphan_indices]

    combined = other_items + kept_lanes + final_sp
    combined.sort(key=lambda entry: (entry[0], entry[1]))
    result = {
        "type": "FeatureCollection",
        "features": [entry[2] for entry in combined],
    }
    if return_stats:
        return result, dict(stats)
    return result


def _endpoint_unit_tangent(coords, at_end=False):
    """Return unit tangent vector pointing inward/along the polyline at its start or end."""
    if not coords or len(coords) < 2:
        return (0.0, 0.0)
    cos_lat = math.cos(math.radians(float(coords[-1][1] if at_end else coords[0][1])))
    sx = 111320.0 * cos_lat
    if not at_end:
        ax, ay = float(coords[0][0]), float(coords[0][1])
        for pt in coords[1:]:
            dx = (float(pt[0]) - ax) * sx
            dy = (float(pt[1]) - ay) * 110540.0
            d = math.hypot(dx, dy)
            if d > 1e-6:
                return (dx / d, dy / d)
    else:
        ax, ay = float(coords[-1][0]), float(coords[-1][1])
        for pt in reversed(coords[:-1]):
            dx = (ax - float(pt[0])) * sx
            dy = (ay - float(pt[1])) * 110540.0
            d = math.hypot(dx, dy)
            if d > 1e-6:
                return (dx / d, dy / d)
    return (0.0, 0.0)


def apply_multiscale_corridor_generalization(
    geojson,
    layer_name="bike_routes",
    min_zoom=8,
    max_zoom=15,
    z11_radius_m=85.0,
    z13_radius_m=52.0,
    z14_radius_m=28.0,
    min_alignment=0.84,
    stub_max_len_m=48.0,
    stub_radius_m=36.0,
    dedupe_roadside_corridors=False,
    orphan_max_len_m=220.0,
    return_stats=False,
):
    """Assign zoom-tiered minzooms to parallel bike corridors without deleting geometry.

    Returns a new FeatureCollection preserving original draw order and 100% of street-level
    geometry at `max_zoom` (z15+), while collapsing redundant parallel corridors at z8-z14
    using continuity-first side selection so same-side trail continuations never zigzag
    across streets. Set `dedupe_roadside_corridors=True` only to opt into permanent clipping.
    """
    stats = Counter()
    if dedupe_roadside_corridors:
        geojson, dedupe_stats = deduplicate_corridor_sidepaths_and_dual_lanes(
            geojson,
            sidepath_radius_m=z14_radius_m,
            min_alignment=min_alignment,
            return_stats=True,
        )
        stats.update(dedupe_stats)

    features = geojson.get("features") or []
    floor_z = int(min_zoom)
    ceil_z = int(max_zoom)

    def clamp_z(z):
        return max(floor_z, min(ceil_z, int(z)))

    passthrough = []
    # Partition LineStrings into per-base_z waves so a higher-minzoom feature (e.g. z13
    # designated bikeway or soft trail) can NEVER suppress a lower-minzoom corridor (e.g.
    # z12 sidepath), and within each wave order backbone -> generic sidepaths -> soft/designated.
    raw_items = []
    lane_indices = []

    for orig_idx, feat in enumerate(features):
        props = feat.get("properties") or {}
        geom = feat.get("geometry")
        if not geom or geom.get("type") != "LineString":
            passthrough.append((orig_idx, 0, feat))
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            passthrough.append((orig_idx, 0, feat))
            continue

        try:
            tier = int(props.get("bike_tier") or 4)
        except (TypeError, ValueError):
            tier = 4
        raw_base_z = (feat.get("tippecanoe") or {}).get("minzoom")
        if raw_base_z is None:
            raw_base_z = DEFAULT_TIER_MIN_ZOOM.get(tier, 13)
        base_z = clamp_z(raw_base_z)

        cat = str(props.get("route_category") or "")
        sub = str(props.get("path_subtype") or "")
        featured_slug = str(props.get("featured_route") or "")
        length_m = polyline_length_m(coords)
        fac_rank = _FACILITY_PROMINENCE_RANK.get((cat, sub), 6)
        has_name = 0 if str(props.get("label_name") or "").strip() else 1
        len_bucket = 0 if length_m >= 600.0 else 1
        side_key = _side_priority_key(coords)

        item_idx = len(raw_items)
        raw_items.append(
            {
                "orig_idx": orig_idx,
                "feat": feat,
                "props": props,
                "coords": coords,
                "base_z": base_z,
                "tier": tier,
                "cat": cat,
                "sub": sub,
                "featured_slug": featured_slug,
                "length_m": length_m,
                "fac_rank": fac_rank,
                "has_name": has_name,
                "len_bucket": len_bucket,
                "side_key": side_key,
            }
        )
        if cat in ("lanes", "protected") and not featured_slug and base_z <= 14:
            lane_indices.append(item_idx)

    # Identify isolated tiny road-lane stubs (e.g. 32 m turn-pocket bike lanes disconnected
    # from any other bike lane) so they run after continuous sidepaths instead of chopping
    # holes out of 500 m detached sidewalks.
    isolated_lane_stubs = set()
    if lane_indices:
        get_lane_node = _make_endpoint_snapper(snap_m=14.0)
        l_adj = defaultdict(list)
        l_meta = {}
        for idx in lane_indices:
            coords = raw_items[idx]["coords"]
            u = get_lane_node(float(coords[0][0]), float(coords[0][1]))
            v = get_lane_node(float(coords[-1][0]), float(coords[-1][1]))
            l_meta[idx] = (u, v, raw_items[idx]["length_m"])
            l_adj[u].append(idx)
            l_adj[v].append(idx)
        l_visited = set()
        for idx in lane_indices:
            if idx in l_visited:
                continue
            comp = []
            stack = [idx]
            l_visited.add(idx)
            tot_len = 0.0
            while stack:
                cur = stack.pop()
                comp.append(cur)
                u, v, ln = l_meta[cur]
                tot_len += ln
                for nxt in l_adj[u] + l_adj[v]:
                    if nxt not in l_visited:
                        l_visited.add(nxt)
                        stack.append(nxt)
            if tot_len <= 60.0:
                isolated_lane_stubs.update(comp)

    waves_primary = defaultdict(list)
    waves_generic_sp = defaultdict(list)
    waves_secondary = defaultdict(list)
    waves_lanes_for_grid = defaultdict(list)

    for item_idx, it in enumerate(raw_items):
        base_z = it["base_z"]
        cat = it["cat"]
        sub = it["sub"]
        featured_slug = it["featured_slug"]
        fac_rank = it["fac_rank"]
        priority_key = (
            0 if featured_slug else 1,
            it["tier"],
            fac_rank,
            it["len_bucket"],
            it["has_name"],
            it["side_key"],
            -it["length_m"],
            it["orig_idx"],
        )

        if cat in ("lanes", "protected") and base_z <= 14 and item_idx not in isolated_lane_stubs:
            waves_lanes_for_grid[base_z].append(it["coords"])

        if _is_generic_sidepath(it["props"]) and base_z < ceil_z:
            waves_generic_sp[base_z].append(it)
        elif (
            cat == "connectors"
            or base_z >= ceil_z
            or item_idx in isolated_lane_stubs
            or (not featured_slug and (cat == "designated" or (cat == "paths" and sub == "soft")))
        ):
            waves_secondary[base_z].append((priority_key, it))
        else:
            waves_primary[base_z].append((priority_key, it))

    all_wave_zooms = sorted(
        set(waves_primary.keys()) | set(waves_generic_sp.keys()) | set(waves_secondary.keys())
    )

    grid_z11 = _OrientedSpatialGrid(cell_deg=0.0010)
    grid_z13 = _OrientedSpatialGrid(cell_deg=0.0006)
    grid_z14 = _OrientedSpatialGrid(cell_deg=0.0004)
    all_road_lanes_grid = _OrientedSpatialGrid(cell_deg=0.0005)

    emitted = []  # list of (orig_idx, run_idx, feature_dict)
    emitted_was_deferred = []
    emitted_orig_base_z = []

    # Spatial indices built from surviving higher-prominence z<=14 corridors
    # for continuity-first same-side selection and dead-end/orphan checks.
    pri_ep_inv = 1.0 / 0.00025
    pri_ep_grid = defaultdict(list)  # (cx, cy) -> [(lon, lat, tx, ty, is_offstreet)]
    anc_inv = 1.0 / 0.0004
    anc_grid = defaultdict(list)

    def _register_primary_run(run_coords, cat, run_z):
        if cat == "connectors" or run_z > 14:
            return
        sub_pts_a, _, _, _ = _subdivide_line(run_coords, sample_step_m=20.0)
        for ax, ay in sub_pts_a:
            anc_grid[(int(math.floor(ax * anc_inv)), int(math.floor(ay * anc_inv)))].append((ax, ay))
        is_offstreet = cat in ("paths", "featured", "protected")
        stx, sty = _endpoint_unit_tangent(run_coords, at_end=False)
        etx, ety = _endpoint_unit_tangent(run_coords, at_end=True)
        for (px, py), (ptx, pty) in ((run_coords[0], (stx, sty)), (run_coords[-1], (etx, ety))):
            key = (int(math.floor(float(px) * pri_ep_inv)), int(math.floor(float(py) * pri_ep_inv)))
            pri_ep_grid[key].append((float(px), float(py), ptx, pty, is_offstreet))

    def _is_near_anchor_pt(pt, snap_m=20.0):
        if not anc_grid:
            return False
        lon, lat = float(pt[0]), float(pt[1])
        cos_lat = math.cos(math.radians(lat))
        sx = 111320.0 * cos_lat
        r2 = snap_m * snap_m
        cx, cy = int(math.floor(lon * anc_inv)), int(math.floor(lat * anc_inv))
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for ax, ay in anc_grid.get((cx + dcx, cy + dcy), ()):
                    if ((ax - lon) * sx) ** 2 + ((ay - lat) * 110540.0) ** 2 <= r2:
                        return True
        return False

    def _line_touches_anchor(line_coords, snap_m=32.0):
        if not anc_grid:
            return False
        sub_pts_a, _, _, _ = _subdivide_line(line_coords, sample_step_m=20.0)
        return any(_is_near_anchor_pt(pt, snap_m=snap_m) for pt in sub_pts_a)

    def _primary_endpoint_touch(pt, tangent, touch_m=5.0, collinear_dot=0.70):
        """Return (collinear_touch, offstreet_touch) against surviving higher-prominence endpoints."""
        if not pri_ep_grid:
            return False, False
        lon, lat = float(pt[0]), float(pt[1])
        tx, ty = tangent
        cos_lat = math.cos(math.radians(lat))
        sx = 111320.0 * cos_lat
        r2 = touch_m * touch_m
        cx, cy = int(math.floor(lon * pri_ep_inv)), int(math.floor(lat * pri_ep_inv))
        collinear = False
        offstreet = False
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for px, py, ptx, pty, is_off in pri_ep_grid.get((cx + dcx, cy + dcy), ()):
                    if ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= r2:
                        if is_off:
                            offstreet = True
                        if (tx != 0.0 or ty != 0.0) and abs(tx * ptx + ty * pty) >= collinear_dot:
                            collinear = True
        return collinear, offstreet

    def _emit_generalized_item(
        orig_idx,
        feat,
        coords,
        base_z,
        featured_slug,
        cat,
        extra_z14_grid=None,
        register_as_primary=False,
    ):
        base_tip = dict(feat.get("tippecanoe") or {})
        base_tip["layer"] = base_tip.get("layer") or layer_name

        if cat == "connectors" or base_z >= ceil_z:
            f_out = {
                **feat,
                "tippecanoe": {**base_tip, "minzoom": base_z},
            }
            emitted.append((orig_idx, 0, f_out))
            emitted_was_deferred.append(False)
            emitted_orig_base_z.append(base_z)
            stats[f"unchanged_z{base_z}"] += 1
            return

        # Distinct featured routes never suppress each other; same-slug parallel tracks collapse
        # cleanly at z12-z14 (using 42 m at z13 so dual/braided tracks collapse while Pass 2c
        # restores any true featured-route connectivity bridges).
        req_tag = featured_slug if featured_slug else None
        eff_z13_r = min(z13_radius_m, 42.0) if featured_slug else z13_radius_m

        sub_pts, seg_lens, seg_dirs, cos_lat = _subdivide_line(coords, sample_step_m=10.0)
        seg_minzooms = []
        for a, b, (tx, ty) in zip(sub_pts, sub_pts[1:], seg_dirs):
            mx = 0.5 * (a[0] + b[0])
            my = 0.5 * (a[1] + b[1])
            z_eff = base_z
            if (
                grid_z14.cells
                and grid_z14.has_parallel_abreast(
                    mx,
                    my,
                    z14_radius_m,
                    cos_lat,
                    tx,
                    ty,
                    min_alignment=min_alignment,
                    max_along_m=4.0,
                    require_tag=req_tag,
                )
            ) or (
                extra_z14_grid is not None
                and extra_z14_grid.cells
                and extra_z14_grid.has_parallel_abreast(
                    mx,
                    my,
                    z14_radius_m,
                    cos_lat,
                    tx,
                    ty,
                    min_alignment=min_alignment,
                    max_along_m=4.0,
                )
            ):
                z_eff = max(z_eff, clamp_z(15))
            elif (
                z_eff <= 13
                and grid_z13.cells
                and grid_z13.has_parallel_abreast(
                    mx,
                    my,
                    eff_z13_r,
                    cos_lat,
                    tx,
                    ty,
                    min_alignment=min_alignment,
                    max_along_m=6.0,
                    require_tag=req_tag,
                )
            ):
                z_eff = max(z_eff, clamp_z(14))
            elif (
                z_eff <= 11
                and grid_z11.cells
                and grid_z11.has_parallel_abreast(
                    mx,
                    my,
                    z11_radius_m,
                    cos_lat,
                    tx,
                    ty,
                    min_alignment=min_alignment,
                    max_along_m=8.0,
                    require_tag=req_tag,
                )
            ):
                z_eff = max(z_eff, clamp_z(12))
            seg_minzooms.append(z_eff)

        seg_minzooms = _smooth_zoom_labels(seg_minzooms, seg_lens, base_z)

        runs = []
        if len(set(seg_minzooms)) == 1:
            runs.append((seg_minzooms[0], coords))
        else:
            cur_z = seg_minzooms[0]
            cur_pts = [sub_pts[0], sub_pts[1]]
            for si in range(1, len(seg_minzooms)):
                if seg_minzooms[si] == cur_z:
                    cur_pts.append(sub_pts[si + 1])
                else:
                    runs.append((cur_z, cur_pts))
                    cur_z = seg_minzooms[si]
                    cur_pts = [sub_pts[si], sub_pts[si + 1]]
            runs.append((cur_z, cur_pts))

        if len(runs) > 1:
            stats["split_features"] += 1

        for run_idx, (run_z, run_coords) in enumerate(runs):
            was_def = run_z != base_z
            if not was_def:
                stats[f"kept_z{run_z}"] += 1
            else:
                stats[f"deferred_z{base_z}_to_z{run_z}"] += 1

            f_out = {
                "type": "Feature",
                "properties": dict(feat.get("properties") or {}),
                "geometry": {"type": "LineString", "coordinates": run_coords},
                "tippecanoe": {**base_tip, "minzoom": run_z},
            }
            emitted.append((orig_idx, run_idx, f_out))
            emitted_was_deferred.append(was_def)
            emitted_orig_base_z.append(base_z)

            if run_z <= 11:
                grid_z11.add_line(run_coords, step_m=15.0, tag=featured_slug)
            if run_z <= 13:
                grid_z13.add_line(run_coords, step_m=12.0, tag=featured_slug)
            if run_z <= 14:
                grid_z14.add_line(run_coords, step_m=10.0, tag=featured_slug)
                if register_as_primary:
                    _register_primary_run(run_coords, cat, run_z)

    def _emit_generic_sidepath_wave(wave_sp_items):
        n_sp = len(wave_sp_items)
        sp_all_cov = [False] * n_sp
        sp_cov_len = [0.0] * n_sp
        sp_partial_split = [False] * n_sp
        sp_collinear_touch = [False] * n_sp
        sp_offstreet_touch = [False] * n_sp
        sp_end_tangents = []

        for i, it in enumerate(wave_sp_items):
            coords = it["coords"]
            length_m = it["length_m"]
            st = _endpoint_unit_tangent(coords, at_end=False)
            et = _endpoint_unit_tangent(coords, at_end=True)
            sp_end_tangents.append((st, et))

            sub_pts_s, seg_lens_s, seg_dirs_s, cos_lat_s = _subdivide_line(coords, sample_step_m=10.0)
            cov_len = 0.0
            cov_all = True
            for a, b, slen, (tx, ty) in zip(sub_pts_s, sub_pts_s[1:], seg_lens_s, seg_dirs_s):
                mx = 0.5 * (a[0] + b[0])
                my = 0.5 * (a[1] + b[1])
                c = (
                    grid_z14.cells
                    and grid_z14.has_parallel_abreast(
                        mx,
                        my,
                        z14_radius_m,
                        cos_lat_s,
                        tx,
                        ty,
                        min_alignment=min_alignment,
                        max_along_m=4.0,
                    )
                ) or (
                    all_road_lanes_grid.cells
                    and all_road_lanes_grid.has_parallel_abreast(
                        mx,
                        my,
                        z14_radius_m,
                        cos_lat_s,
                        tx,
                        ty,
                        min_alignment=min_alignment,
                        max_along_m=4.0,
                    )
                )
                if c:
                    cov_len += slen
                else:
                    cov_all = False
            sp_cov_len[i] = cov_len
            sp_all_cov[i] = bool(cov_len > 0.0 and cov_all)
            sp_partial_split[i] = (
                not sp_all_cov[i]
                and (cov_len >= 40.0 or (cov_len >= 24.0 and length_m > 0.0 and cov_len >= 0.25 * length_m))
            )

            if not sp_all_cov[i] and not sp_partial_split[i]:
                c0, o0 = _primary_endpoint_touch(coords[0], st)
                c1, o1 = _primary_endpoint_touch(coords[-1], et)
                sp_collinear_touch[i] = c0 or c1
                sp_offstreet_touch[i] = o0 or o1

        # Build tight same-side endpoint graph (snap_m=5.0 m, strictly narrower than a street)
        # to group aligned same-side chains, propagate continuity, and peel dead ends.
        get_sp_node = _make_endpoint_snapper(snap_m=5.0)
        sp_edge_nodes = [None] * n_sp
        sp_node_inc = defaultdict(list)  # node -> [(sp_idx, tangent_at_node)]
        sp_adj = defaultdict(set)
        sp_node_anchor = {}

        for i, it in enumerate(wave_sp_items):
            if sp_all_cov[i]:
                continue
            coords = it["coords"]
            u = get_sp_node(float(coords[0][0]), float(coords[0][1]))
            v = get_sp_node(float(coords[-1][0]), float(coords[-1][1]))
            sp_edge_nodes[i] = (u, v)
            st, et = sp_end_tangents[i]
            sp_node_inc[u].append((i, st))
            sp_node_inc[v].append((i, et))
            sp_adj[u].add(i)
            sp_adj[v].add(i)
            sp_node_anchor[u] = sp_node_anchor.get(u, False) or _is_near_anchor_pt(
                coords[0], snap_m=20.0
            )
            sp_node_anchor[v] = sp_node_anchor.get(v, False) or _is_near_anchor_pt(
                coords[-1], snap_m=20.0
            )

        def _propagate_aligned_chain(seed_flags, align_dot=0.65):
            flags = list(seed_flags)
            queue = [i for i, flag in enumerate(flags) if flag and sp_edge_nodes[i] is not None]
            while queue:
                cur = queue.pop()
                u, v = sp_edge_nodes[cur]
                st, et = sp_end_tangents[cur]
                for node, (tx, ty) in ((u, st), (v, et)):
                    if tx == 0.0 and ty == 0.0:
                        continue
                    for nb, (ntx, nty) in sp_node_inc.get(node, ()):
                        if flags[nb] or sp_partial_split[nb] or sp_all_cov[nb]:
                            continue
                        if abs(tx * ntx + ty * nty) >= align_dot:
                            flags[nb] = True
                            queue.append(nb)
            return flags

        sp_chain_collinear = _propagate_aligned_chain(sp_collinear_touch)
        sp_chain_offstreet = _propagate_aligned_chain(sp_offstreet_touch)

        # Iterative degree-1 leaf peeling so through-connecting sidepaths beat parallel dead ends
        sp_peeled = set()
        sp_deg = {node: len(edges) for node, edges in sp_adj.items()}
        peel_q = [node for node, d in sp_deg.items() if d == 1 and not sp_node_anchor.get(node, False)]
        while peel_q:
            node = peel_q.pop()
            for e_idx in list(sp_adj[node]):
                if e_idx in sp_peeled:
                    continue
                sp_peeled.add(e_idx)
                u, v = sp_edge_nodes[e_idx]
                other = v if u == node else u
                sp_deg[other] -= 1
                if sp_deg[other] == 1 and not sp_node_anchor.get(other, False):
                    peel_q.append(other)

        # Pre-identify disconnected short orphan sidepath components (<= orphan_max_len_m)
        # before emitting into z<=14 suppression grids so an orphan never hides a longer sidewalk.
        sp_pre_orphan = [False] * n_sp
        if anc_grid:
            get_pre_orphan_node = _make_endpoint_snapper(snap_m=14.0)
            po_adj = defaultdict(list)
            po_meta = {}
            for i, it in enumerate(wave_sp_items):
                coords = it["coords"]
                u = get_pre_orphan_node(float(coords[0][0]), float(coords[0][1]))
                v = get_pre_orphan_node(float(coords[-1][0]), float(coords[-1][1]))
                po_meta[i] = (u, v, _line_touches_anchor(coords, snap_m=32.0), it["length_m"])
                po_adj[u].append(i)
                po_adj[v].append(i)

            po_visited = set()
            for i in range(n_sp):
                if i in po_visited:
                    continue
                comp = []
                stack = [i]
                po_visited.add(i)
                has_anchor = False
                tot_len = 0.0
                while stack:
                    cur = stack.pop()
                    comp.append(cur)
                    u, v, anc, ln = po_meta[cur]
                    if anc:
                        has_anchor = True
                    tot_len += ln
                    for nxt in po_adj[u] + po_adj[v]:
                        if nxt not in po_visited:
                            po_visited.add(nxt)
                            stack.append(nxt)
                if not has_anchor and tot_len <= orphan_max_len_m:
                    for cur in comp:
                        sp_pre_orphan[cur] = True

        # Group connected, tangent-aligned same-side segments into chains (including strict
        # collinear cross-street gaps <= 22 m with lateral offset < 4 m) so multi-block
        # detached sidewalks stay on one consistent curb across intersections.
        sp_cross_adj = defaultdict(set)
        ep_cross_inv = 1.0 / 0.0003
        ep_cross_grid = defaultdict(list)
        for i, it in enumerate(wave_sp_items):
            if sp_pre_orphan[i] or sp_all_cov[i] or sp_edge_nodes[i] is None:
                continue
            coords = it["coords"]
            st, et = sp_end_tangents[i]
            # Outward tangents point away from the polyline
            ep_cross_grid[(int(math.floor(float(coords[0][0]) * ep_cross_inv)), int(math.floor(float(coords[0][1]) * ep_cross_inv)))].append(
                (float(coords[0][0]), float(coords[0][1]), -st[0], -st[1], i)
            )
            ep_cross_grid[(int(math.floor(float(coords[-1][0]) * ep_cross_inv)), int(math.floor(float(coords[-1][1]) * ep_cross_inv)))].append(
                (float(coords[-1][0]), float(coords[-1][1]), et[0], et[1], i)
            )
        for (cx, cy), pts in ep_cross_grid.items():
            for lon_a, lat_a, ta_x, ta_y, ia in pts:
                if ta_x == 0.0 and ta_y == 0.0:
                    continue
                sx = 111320.0 * math.cos(math.radians(lat_a))
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for lon_b, lat_b, tb_x, tb_y, ib in ep_cross_grid.get((cx + dcx, cy + dcy), ()):
                            if ib <= ia:
                                continue
                            dx = (lon_b - lon_a) * sx
                            dy = (lat_b - lat_a) * 110540.0
                            dist = math.hypot(dx, dy)
                            if dist <= 5.0 or dist > 22.0:
                                continue
                            ux, uy = dx / dist, dy / dist
                            if (ta_x * ux + ta_y * uy) >= 0.90 and (tb_x * (-ux) + tb_y * (-uy)) >= 0.90:
                                perp_a = abs(dx * (-ta_y) + dy * ta_x)
                                perp_b = abs((-dx) * (-tb_y) + (-dy) * tb_x)
                                if max(perp_a, perp_b) < 4.0:
                                    sp_cross_adj[ia].add(ib)
                                    sp_cross_adj[ib].add(ia)

        chain_id = [-1] * n_sp
        chains = []
        for i in range(n_sp):
            if chain_id[i] != -1 or sp_pre_orphan[i] or sp_all_cov[i] or sp_edge_nodes[i] is None:
                continue
            cid = len(chains)
            comp = []
            stack = [i]
            chain_id[i] = cid
            while stack:
                cur = stack.pop()
                comp.append(cur)
                u, v = sp_edge_nodes[cur]
                st, et = sp_end_tangents[cur]
                for node, (tx, ty) in ((u, st), (v, et)):
                    if tx == 0.0 and ty == 0.0:
                        continue
                    for nb, (ntx, nty) in sp_node_inc.get(node, ()):
                        if (
                            chain_id[nb] != -1
                            or sp_pre_orphan[nb]
                            or sp_all_cov[nb]
                            or sp_edge_nodes[nb] is None
                        ):
                            continue
                        if abs(tx * ntx + ty * nty) >= 0.65:
                            chain_id[nb] = cid
                            stack.append(nb)
                for nb in sp_cross_adj.get(cur, ()):
                    if chain_id[nb] == -1:
                        chain_id[nb] = cid
                        stack.append(nb)
            chains.append(comp)

        chain_keys = {}
        for cid, comp in enumerate(chains):
            tot_len = sum(wave_sp_items[k]["length_m"] for k in comp)
            tot_cov = sum(sp_cov_len[k] for k in comp)
            has_collinear = any(sp_chain_collinear[k] for k in comp)
            has_offstreet = any(sp_chain_offstreet[k] for k in comp)
            has_peeled = any(k in sp_peeled for k in comp)
            min_tier = min(wave_sp_items[k]["tier"] for k in comp)
            # Use all chain vertices to compute a consistent lateral side key across the corridor
            chain_pts = [pt for k in comp for pt in wave_sp_items[k]["coords"]]
            avg_lon = sum(float(p[0]) for p in chain_pts) / len(chain_pts)
            avg_lat = sum(float(p[1]) for p in chain_pts) / len(chain_pts)
            min_lon = min(float(p[0]) for p in chain_pts)
            max_lon = max(float(p[0]) for p in chain_pts)
            min_lat = min(float(p[1]) for p in chain_pts)
            max_lat = max(float(p[1]) for p in chain_pts)
            dx_span = (max_lon - min_lon) * math.cos(math.radians(avg_lat))
            dy_span = max_lat - min_lat
            c_side_key = round(avg_lon, 5) if dy_span >= dx_span else -round(avg_lat, 5)
            c_partial = tot_cov >= 40.0 or (tot_cov >= 24.0 and tot_len > 0.0 and tot_cov >= 0.25 * tot_len)
            chain_keys[cid] = (
                0,  # not pre-orphan
                0,  # not all-covered
                1 if c_partial else 0,
                0 if has_collinear else 1,
                1 if has_peeled else 0,
                0 if has_offstreet else 1,
                min_tier,
                0 if tot_len >= 600.0 else 1,
                -round(tot_len, -1),
                c_side_key,
                min(wave_sp_items[k]["orig_idx"] for k in comp),
            )

        sp_order = []
        for i, it in enumerate(wave_sp_items):
            cid = chain_id[i]
            if cid != -1:
                sp_key = (*chain_keys[cid], it["orig_idx"])
            else:
                sp_key = (
                    1 if sp_pre_orphan[i] else 0,
                    1 if sp_all_cov[i] else 0,
                    1 if sp_partial_split[i] else 0,
                    0 if sp_chain_collinear[i] else 1,
                    1 if i in sp_peeled else 0,
                    0 if sp_chain_offstreet[i] else 1,
                    it["tier"],
                    it["len_bucket"],
                    it["side_key"],
                    -it["length_m"],
                    it["orig_idx"],
                    it["orig_idx"],
                )
            sp_order.append((sp_key, i, it))

        sp_order.sort(key=lambda entry: entry[0])
        orphan_target_z = clamp_z(15)
        for _, sp_idx, it in sp_order:
            orig_idx = it["orig_idx"]
            feat = it["feat"]
            coords = it["coords"]
            base_z = it["base_z"]
            if sp_pre_orphan[sp_idx]:
                base_tip = dict(feat.get("tippecanoe") or {})
                base_tip["layer"] = base_tip.get("layer") or layer_name
                f_out = {
                    "type": "Feature",
                    "properties": dict(feat.get("properties") or {}),
                    "geometry": {"type": "LineString", "coordinates": coords},
                    "tippecanoe": {**base_tip, "minzoom": max(base_z, orphan_target_z)},
                }
                emitted.append((orig_idx, 0, f_out))
                emitted_was_deferred.append(True)
                emitted_orig_base_z.append(base_z)
                stats["orphan_deferred_z15"] += 1
                continue
            _emit_generalized_item(
                orig_idx,
                feat,
                coords,
                base_z,
                featured_slug="",
                cat="paths",
                extra_z14_grid=all_road_lanes_grid,
                register_as_primary=False,
            )

    # Process wave-by-base_z (z8 -> z10 -> z12 -> z13 -> z14 -> z15):
    # Within each wave: (1) high-prominence backbone, (2) aligned generic sidepaths,
    # (3) lower-prominence soft trails / designated routes / isolated short lane stubs.
    for wave_z in all_wave_zooms:
        for lane_coords in waves_lanes_for_grid.get(wave_z, ()):
            all_road_lanes_grid.add_line(lane_coords, step_m=15.0)

        pri_wave = waves_primary.get(wave_z)
        if pri_wave:
            # Group connected/collinear same-side chains of non-featured lanes & paved paths
            # so multi-block dual curb-edge lanes/paths share one consistent chain priority and
            # never zigzag across streets block-by-block.
            pri_items = [it for _, it in pri_wave]
            n_pri = len(pri_items)
            p_adj = defaultdict(set)
            p_ep_inv = 1.0 / 0.0003
            p_ep_grid = defaultdict(list)
            p_eligible = [
                not it["featured_slug"] and it["cat"] in ("lanes", "paths")
                for it in pri_items
            ]
            for i, it in enumerate(pri_items):
                if not p_eligible[i]:
                    continue
                coords = it["coords"]
                st = _endpoint_unit_tangent(coords, at_end=False)
                et = _endpoint_unit_tangent(coords, at_end=True)
                style = (it["cat"], it["sub"], it["tier"], it["has_name"])
                p_ep_grid[(int(math.floor(float(coords[0][0]) * p_ep_inv)), int(math.floor(float(coords[0][1]) * p_ep_inv)))].append(
                    (float(coords[0][0]), float(coords[0][1]), -st[0], -st[1], style, i)
                )
                p_ep_grid[(int(math.floor(float(coords[-1][0]) * p_ep_inv)), int(math.floor(float(coords[-1][1]) * p_ep_inv)))].append(
                    (float(coords[-1][0]), float(coords[-1][1]), et[0], et[1], style, i)
                )
            for (cx, cy), pts in p_ep_grid.items():
                for lon_a, lat_a, ta_x, ta_y, style_a, ia in pts:
                    if ta_x == 0.0 and ta_y == 0.0:
                        continue
                    sx = 111320.0 * math.cos(math.radians(lat_a))
                    for dcx in (-1, 0, 1):
                        for dcy in (-1, 0, 1):
                            for lon_b, lat_b, tb_x, tb_y, style_b, ib in p_ep_grid.get((cx + dcx, cy + dcy), ()):
                                if ib <= ia or style_b != style_a:
                                    continue
                                dx = (lon_b - lon_a) * sx
                                dy = (lat_b - lat_a) * 110540.0
                                dist = math.hypot(dx, dy)
                                if dist <= 5.0:
                                    if (ta_x * tb_x + ta_y * tb_y) <= -0.65:
                                        p_adj[ia].add(ib)
                                        p_adj[ib].add(ia)
                                elif dist <= 22.0:
                                    ux, uy = dx / dist, dy / dist
                                    if (ta_x * ux + ta_y * uy) >= 0.90 and (tb_x * (-ux) + tb_y * (-uy)) >= 0.90:
                                        perp_a = abs(dx * (-ta_y) + dy * ta_x)
                                        perp_b = abs((-dx) * (-tb_y) + (-dy) * tb_x)
                                        if max(perp_a, perp_b) < 4.0:
                                            p_adj[ia].add(ib)
                                            p_adj[ib].add(ia)

            p_cid = [-1] * n_pri
            p_chain_keys = {}
            for i in range(n_pri):
                if p_cid[i] != -1 or not p_eligible[i]:
                    continue
                cid = len(p_chain_keys)
                comp = []
                stack = [i]
                p_cid[i] = cid
                while stack:
                    cur = stack.pop()
                    comp.append(cur)
                    for nb in p_adj.get(cur, ()):
                        if p_cid[nb] == -1:
                            p_cid[nb] = cid
                            stack.append(nb)
                tot_len = sum(pri_items[k]["length_m"] for k in comp)
                min_tier = min(pri_items[k]["tier"] for k in comp)
                min_fac = min(pri_items[k]["fac_rank"] for k in comp)
                has_name = min(pri_items[k]["has_name"] for k in comp)
                c_pts = [pt for k in comp for pt in pri_items[k]["coords"]]
                avg_lon = sum(float(p[0]) for p in c_pts) / len(c_pts)
                avg_lat = sum(float(p[1]) for p in c_pts) / len(c_pts)
                dx_span = (max(float(p[0]) for p in c_pts) - min(float(p[0]) for p in c_pts)) * math.cos(math.radians(avg_lat))
                dy_span = max(float(p[1]) for p in c_pts) - min(float(p[1]) for p in c_pts)
                c_side = round(avg_lon, 5) if dy_span >= dx_span else -round(avg_lat, 5)
                p_chain_keys[cid] = (
                    1,  # non-featured
                    min_tier,
                    min_fac,
                    0 if tot_len >= 600.0 else 1,
                    has_name,
                    -round(tot_len, -1),
                    c_side,
                    min(pri_items[k]["orig_idx"] for k in comp),
                )

            pri_ordered = []
            for idx_p, (base_pkey, it) in enumerate(pri_wave):
                cid = p_cid[idx_p]
                if cid != -1:
                    sort_k = (*p_chain_keys[cid], it["orig_idx"])
                else:
                    sort_k = (*base_pkey, it["orig_idx"])
                pri_ordered.append((sort_k, it))

            pri_ordered.sort(key=lambda entry: entry[0])
            for _, it in pri_ordered:
                _emit_generalized_item(
                    it["orig_idx"],
                    it["feat"],
                    it["coords"],
                    it["base_z"],
                    it["featured_slug"],
                    it["cat"],
                    register_as_primary=True,
                )

        sp_wave = waves_generic_sp.get(wave_z)
        if sp_wave:
            _emit_generic_sidepath_wave(sp_wave)

        sec_wave = waves_secondary.get(wave_z)
        if sec_wave:
            sec_wave.sort(key=lambda entry: entry[0])
            for _, it in sec_wave:
                _emit_generalized_item(
                    it["orig_idx"],
                    it["feat"],
                    it["coords"],
                    it["base_z"],
                    it["featured_slug"],
                    it["cat"],
                    register_as_primary=False,
                )

    # Pass 2c: Post-wave topological bridge & T-junction restoration (z=12 -> z=13 -> z=14).
    # Restores short/non-parallel deferred runs (orig_base_z <= z < cur_minzoom) that bridge
    # two disconnected surviving components, reconnect a featured-route gap, or heal a
    # generalization-induced T-junction undershoot — strictly guarded against creating new
    # >= 40 m parallel doubles at overview zooms z12-z13.
    n_emitted = len(emitted)
    emitted_lens = [polyline_length_m(emitted[i][2]["geometry"]["coordinates"]) for i in range(n_emitted)]
    emitted_tangents = [
        (
            _endpoint_unit_tangent(emitted[i][2]["geometry"]["coordinates"], at_end=False),
            _endpoint_unit_tangent(emitted[i][2]["geometry"]["coordinates"], at_end=True),
        )
        for i in range(n_emitted)
    ]

    def _point_dist_m(p1, p2):
        cos_l = math.cos(math.radians(0.5 * (float(p1[1]) + float(p2[1]))))
        return math.hypot(
            (float(p2[0]) - float(p1[0])) * 111320.0 * cos_l,
            (float(p2[1]) - float(p1[1])) * 110540.0,
        )

    def _build_comp_map(indices, ep_snap_m=6.0, tj_snap_m=5.0):
        """Return (idx -> comp_id, comp_id -> [idx, ...], seg_grid_pts) over `indices`."""
        m = len(indices)
        if m == 0:
            return {}, {}, defaultdict(list)
        parent = list(range(m))
        rank = [0] * m

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra == rb:
                return
            if rank[ra] < rank[rb]:
                ra, rb = rb, ra
            parent[rb] = ra
            if rank[ra] == rank[rb]:
                rank[ra] += 1

        pt_inv = 1.0 / 0.00025
        pt_grid = defaultdict(list)
        # Index both endpoints and interior sample points (for T-junction snapping)
        for li, e_idx in enumerate(indices):
            coords = emitted[e_idx][2]["geometry"]["coordinates"]
            for pt in (coords[0], coords[-1]):
                lon, lat = float(pt[0]), float(pt[1])
                sx = 111320.0 * math.cos(math.radians(lat))
                r2 = ep_snap_m * ep_snap_m
                cx, cy = int(math.floor(lon * pt_inv)), int(math.floor(lat * pt_inv))
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py, oli, is_ep in pt_grid.get((cx + dcx, cy + dcy), ()):
                            lim2 = r2 if is_ep else (tj_snap_m * tj_snap_m)
                            if ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= lim2:
                                union(li, oli)
            sub_p, _, _, _ = _subdivide_line(coords, sample_step_m=12.0)
            for k_pt, pt in enumerate(sub_p):
                is_ep = k_pt == 0 or k_pt == len(sub_p) - 1
                lon, lat = float(pt[0]), float(pt[1])
                pt_grid[(int(math.floor(lon * pt_inv)), int(math.floor(lat * pt_inv)))].append(
                    (lon, lat, li, is_ep)
                )

        # Second pass for endpoints added before interior points of later lines
        if tj_snap_m > 0:
            tj2 = tj_snap_m * tj_snap_m
            for li, e_idx in enumerate(indices):
                coords = emitted[e_idx][2]["geometry"]["coordinates"]
                for pt in (coords[0], coords[-1]):
                    lon, lat = float(pt[0]), float(pt[1])
                    sx = 111320.0 * math.cos(math.radians(lat))
                    cx, cy = int(math.floor(lon * pt_inv)), int(math.floor(lat * pt_inv))
                    for dcx in (-1, 0, 1):
                        for dcy in (-1, 0, 1):
                            for px, py, oli, is_ep in pt_grid.get((cx + dcx, cy + dcy), ()):
                                if oli == li:
                                    continue
                                if ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= tj2:
                                    union(li, oli)

        root_to_cid = {}
        idx_to_cid = {}
        cid_to_members = defaultdict(list)
        for li, e_idx in enumerate(indices):
            r = find(li)
            cid = root_to_cid.get(r)
            if cid is None:
                cid = len(root_to_cid)
                root_to_cid[r] = cid
            idx_to_cid[e_idx] = cid
            cid_to_members[cid].append(e_idx)
        return idx_to_cid, cid_to_members, pt_grid

    def _parallel_overlap_m(coords, o_grid, min_perp_m=5.0, max_perp_m=40.0):
        """Measure length (m) of coords running abreast within [min_perp_m, max_perp_m] of o_grid."""
        if not o_grid.cells or len(coords) < 2:
            return 0.0
        sub_p, s_lens, s_dirs, cos_l = _subdivide_line(coords, sample_step_m=12.0)
        ov = 0.0
        for a, b, slen, (tx, ty) in zip(sub_p, sub_p[1:], s_lens, s_dirs):
            if tx == 0.0 and ty == 0.0:
                continue
            mx = 0.5 * (a[0] + b[0])
            my = 0.5 * (a[1] + b[1])
            if o_grid.has_parallel_abreast(
                mx, my, max_perp_m, cos_l, tx, ty, min_alignment=0.84, max_along_m=4.0
            ):
                if min_perp_m <= 0.0 or not o_grid.has_parallel_abreast(
                    mx, my, min_perp_m, cos_l, tx, ty, min_alignment=0.84, max_along_m=2.0
                ):
                    ov += slen
        return ov

    for target_z in (12, 13, 14):
        if target_z >= ceil_z or target_z < floor_z:
            continue
        vis_indices = [
            i for i in range(n_emitted)
            if int((emitted[i][2].get("tippecanoe") or {}).get("minzoom") or 15) <= target_z
            and str((emitted[i][2].get("properties") or {}).get("route_category") or "") != "connectors"
        ]
        deferred_cands = [
            i for i in range(n_emitted)
            if emitted_orig_base_z[i] <= target_z
            and int((emitted[i][2].get("tippecanoe") or {}).get("minzoom") or 15) > target_z
            and str((emitted[i][2].get("properties") or {}).get("route_category") or "") != "connectors"
        ]
        if not vis_indices or not deferred_cands:
            continue

        idx_to_cid, cid_to_members, _ = _build_comp_map(vis_indices, ep_snap_m=6.0, tj_snap_m=5.0)
        # Union-find over current components so restoring a bridge merges components dynamically
        comp_parent = {cid: cid for cid in cid_to_members}

        def _cfind(c):
            while comp_parent[c] != c:
                comp_parent[c] = comp_parent[comp_parent[c]]
                c = comp_parent[c]
            return c

        def _cunion(c1, c2):
            r1, r2 = _cfind(c1), _cfind(c2)
            if r1 != r2:
                comp_parent[r2] = r1

        # Spatial grid of surviving <= target_z vertices + tangents for fast endpoint touch queries
        vis_pt_inv = 1.0 / 0.00025
        vis_pt_grid = defaultdict(list)  # (cx, cy) -> [(lon, lat, e_idx, tx, ty)]
        vis_grid_z = _OrientedSpatialGrid(cell_deg=0.0006)
        for e_idx in vis_indices:
            coords = emitted[e_idx][2]["geometry"]["coordinates"]
            vis_grid_z.add_line(coords, step_m=15.0)
            sub_p, _, s_dirs, _ = _subdivide_line(coords, sample_step_m=10.0)
            for k_pt, pt in enumerate(sub_p):
                tx, ty = s_dirs[min(k_pt, len(s_dirs) - 1)] if s_dirs else (0.0, 0.0)
                lon, lat = float(pt[0]), float(pt[1])
                vis_pt_grid[(int(math.floor(lon * vis_pt_inv)), int(math.floor(lat * vis_pt_inv)))].append(
                    (lon, lat, e_idx, tx, ty)
                )

        def _touching_vis(pt, snap_m=7.0):
            lon, lat = float(pt[0]), float(pt[1])
            sx = 111320.0 * math.cos(math.radians(lat))
            r2 = snap_m * snap_m
            cx, cy = int(math.floor(lon * vis_pt_inv)), int(math.floor(lat * vis_pt_inv))
            hits = []
            for dcx in (-1, 0, 1):
                for dcy in (-1, 0, 1):
                    for px, py, o_idx, tx, ty in vis_pt_grid.get((cx + dcx, cy + dcy), ()):
                        if ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= r2:
                            hits.append((o_idx, tx, ty))
            return hits

        def _promote_run(e_idx, reason_key):
            emitted[e_idx][2]["tippecanoe"]["minzoom"] = target_z
            coords = emitted[e_idx][2]["geometry"]["coordinates"]
            vis_grid_z.add_line(coords, step_m=15.0)
            sub_p, _, s_dirs, _ = _subdivide_line(coords, sample_step_m=10.0)
            for k_pt, pt in enumerate(sub_p):
                tx, ty = s_dirs[min(k_pt, len(s_dirs) - 1)] if s_dirs else (0.0, 0.0)
                lon, lat = float(pt[0]), float(pt[1])
                vis_pt_grid[(int(math.floor(lon * vis_pt_inv)), int(math.floor(lat * vis_pt_inv)))].append(
                    (lon, lat, e_idx, tx, ty)
                )
            stats[reason_key] += 1

        # Pre-pass: Per-slug featured-route bridge restoration.
        # Restores deferred segments of a featured route that reconnect two disconnected
        # components of that SAME featured slug (snap=15 m), guarded against creating
        # >= 40 m same-slug parallel doubles at z<=13.
        feat_vis_by_slug = defaultdict(list)
        feat_def_by_slug = defaultdict(list)
        for i in vis_indices:
            slug = str((emitted[i][2].get("properties") or {}).get("featured_route") or "")
            if slug:
                feat_vis_by_slug[slug].append(i)
        for i in deferred_cands:
            slug = str((emitted[i][2].get("properties") or {}).get("featured_route") or "")
            if slug:
                feat_def_by_slug[slug].append(i)
        feat_promoted = set()
        for slug, def_list in feat_def_by_slug.items():
            vis_slug = feat_vis_by_slug.get(slug, [])
            if len(vis_slug) < 2:
                continue
            s_i2c, s_c2m, _ = _build_comp_map(vis_slug, ep_snap_m=15.0, tj_snap_m=10.0)
            if len(s_c2m) < 2:
                continue
            s_parent = {c: c for c in s_c2m}

            def _sfind(c):
                while s_parent[c] != c:
                    s_parent[c] = s_parent[s_parent[c]]
                    c = s_parent[c]
                return c

            slug_grid = _OrientedSpatialGrid(cell_deg=0.0006)
            slug_pt_inv = 1.0 / 0.0003
            slug_pt_grid = defaultdict(list)  # (cx, cy) -> [(lon, lat, vi, is_ep)]

            def _index_slug_vis(vi):
                vc = emitted[vi][2]["geometry"]["coordinates"]
                slug_grid.add_line(vc, step_m=12.0)
                sub_v, _, _, _ = _subdivide_line(vc, sample_step_m=12.0)
                for k_v, pt in enumerate(sub_v):
                    is_ep = k_v == 0 or k_v == len(sub_v) - 1
                    lon_v, lat_v = float(pt[0]), float(pt[1])
                    slug_pt_grid[(int(math.floor(lon_v * slug_pt_inv)), int(math.floor(lat_v * slug_pt_inv)))].append(
                        (lon_v, lat_v, vi, is_ep)
                    )

            for vi in vis_slug:
                _index_slug_vis(vi)

            def _slug_touched_comps(pt):
                lon_p, lat_p = float(pt[0]), float(pt[1])
                sx_p = 111320.0 * math.cos(math.radians(lat_p))
                cx_p, cy_p = int(math.floor(lon_p * slug_pt_inv)), int(math.floor(lat_p * slug_pt_inv))
                out_cs = set()
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py, vi, is_ep in slug_pt_grid.get((cx_p + dcx, cy_p + dcy), ()):
                            lim2 = 225.0 if is_ep else 100.0  # 15 m endpoint snap, 10 m T-junction interior snap
                            if ((px - lon_p) * sx_p) ** 2 + ((py - lat_p) * 110540.0) ** 2 <= lim2:
                                out_cs.add(_sfind(s_i2c[vi]))
                return out_cs

            # Dijkstra shortest-path bridge search through deferred segments of this featured slug
            # (up to 4 hops, <= 240 m total) so multi-segment deferred gaps on US 36 Bikeway,
            # Broomfield Trail, Boulder Creek, SE Community Loop, etc. reconnect cleanly.
            def_ep_inv = 1.0 / 0.0003
            def_ep_grid = defaultdict(list)
            for e_idx in def_list:
                ec = emitted[e_idx][2]["geometry"]["coordinates"]
                for pt in (ec[0], ec[-1]):
                    def_ep_grid[(int(math.floor(float(pt[0]) * def_ep_inv)), int(math.floor(float(pt[1]) * def_ep_inv)))].append(
                        (float(pt[0]), float(pt[1]), e_idx)
                    )
            def_adj = defaultdict(set)
            for e_idx in def_list:
                ec = emitted[e_idx][2]["geometry"]["coordinates"]
                for pt in (ec[0], ec[-1]):
                    lon, lat = float(pt[0]), float(pt[1])
                    sx = 111320.0 * math.cos(math.radians(lat))
                    cx, cy = int(math.floor(lon * def_ep_inv)), int(math.floor(lat * def_ep_inv))
                    for dcx in (-1, 0, 1):
                        for dcy in (-1, 0, 1):
                            for px, py, o_idx in def_ep_grid.get((cx + dcx, cy + dcy), ()):
                                if o_idx != e_idx and ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= 225.0:
                                    def_adj[e_idx].add(o_idx)

            def_touch_comps = {}
            for e_idx in def_list:
                ec = emitted[e_idx][2]["geometry"]["coordinates"]
                touched = _slug_touched_comps(ec[0]) | _slug_touched_comps(ec[-1])
                if touched:
                    def_touch_comps[e_idx] = touched

            # Iteratively find shortest 1..4-hop deferred bridges joining two distinct slug components
            rejected_paths = set()
            for _iter in range(len(def_list)):
                best_path = None  # (total_len, [e_idx, ...], c1, c2)
                for start_e, start_cs in def_touch_comps.items():
                    if start_e in feat_promoted:
                        continue
                    s_roots = {_sfind(c) for c in start_cs}
                    # 1-hop direct bridge
                    if len(s_roots) >= 2:
                        if (start_e,) not in rejected_paths:
                            ln = emitted_lens[start_e]
                            if ln <= 240.0 and (best_path is None or ln < best_path[0]):
                                r_list = sorted(s_roots)
                                best_path = (ln, [start_e], r_list[0], r_list[1])
                        continue
                    if not s_roots:
                        continue
                    src_c = next(iter(s_roots))
                    # Dijkstra shortest-path search up to 4 hops, <= 240 m
                    pq = [(emitted_lens[start_e], 1, [start_e])]
                    best_dist = {start_e: emitted_lens[start_e]}
                    while pq:
                        cur_len, hops, path = heapq.heappop(pq)
                        if best_path is not None and cur_len >= best_path[0]:
                            break
                        last_e = path[-1]
                        if cur_len > best_dist.get(last_e, float("inf")) + 1e-6:
                            continue
                        if hops >= 4:
                            continue
                        for nb in def_adj.get(last_e, ()):
                            if nb in feat_promoted or nb in path:
                                continue
                            new_len = cur_len + emitted_lens[nb]
                            if new_len > 240.0:
                                continue
                            new_path = path + [nb]
                            nb_roots = {_sfind(c) for c in def_touch_comps.get(nb, ())}
                            other_roots = nb_roots - {src_c}
                            if other_roots:
                                if tuple(sorted(new_path)) not in rejected_paths:
                                    if best_path is None or new_len < best_path[0]:
                                        best_path = (new_len, new_path, src_c, next(iter(other_roots)))
                            elif new_len < best_dist.get(nb, float("inf")):
                                best_dist[nb] = new_len
                                heapq.heappush(pq, (new_len, hops + 1, new_path))

                if best_path is None:
                    break
                _, path_idxs, c1, c2 = best_path
                # Parallel guard at z<=13 (record rejected path locally without blocking other repairs)
                if target_z <= 13:
                    tot_ov = sum(
                        _parallel_overlap_m(emitted[pi][2]["geometry"]["coordinates"], slug_grid, min_perp_m=5.0, max_perp_m=40.0)
                        for pi in path_idxs
                    )
                    if tot_ov >= 38.0:
                        rejected_paths.add(tuple(sorted(path_idxs)))
                        continue
                for e_idx in path_idxs:
                    _promote_run(e_idx, f"featured_bridge_restored_z{target_z}")
                    feat_promoted.add(e_idx)
                    s_i2c[e_idx] = _sfind(c1)
                    _index_slug_vis(e_idx)
                    ec = emitted[e_idx][2]["geometry"]["coordinates"]
                    g_cs = {_cfind(idx_to_cid[o]) for o, _, _ in _touching_vis(ec[0], snap_m=14.0) if o in idx_to_cid}
                    g_ce = {_cfind(idx_to_cid[o]) for o, _, _ in _touching_vis(ec[-1], snap_m=14.0) if o in idx_to_cid}
                    all_gc = list(g_cs | g_ce)
                    if all_gc:
                        idx_to_cid[e_idx] = all_gc[0]
                        for ogc in all_gc[1:]:
                            _cunion(all_gc[0], ogc)
                r1, r2 = _sfind(c1), _sfind(c2)
                if r1 != r2:
                    s_parent[r2] = r1

        # Prioritize featured routes first, then style-matching bridges (avoiding unnecessary
        # barber-pole category flickers when multiple bridge candidates exist), then shorter spans.
        def _bridge_sort_key(i):
            f_i = emitted[i][2]
            p_i = f_i.get("properties") or {}
            c_i = f_i["geometry"]["coordinates"]
            style_i = (str(p_i.get("route_category") or ""), str(p_i.get("path_subtype") or ""))
            hs = _touching_vis(c_i[0], snap_m=7.5)
            he = _touching_vis(c_i[-1], snap_m=7.5)
            match_s = any(
                (str((emitted[o][2].get("properties") or {}).get("route_category") or ""),
                 str((emitted[o][2].get("properties") or {}).get("path_subtype") or "")) == style_i
                for o, _, _ in hs
            )
            match_e = any(
                (str((emitted[o][2].get("properties") or {}).get("route_category") or ""),
                 str((emitted[o][2].get("properties") or {}).get("path_subtype") or "")) == style_i
                for o, _, _ in he
            )
            style_pen = 0 if (match_s and match_e) else (1 if (match_s or match_e) else 2)
            return (0 if p_i.get("featured_route") else 1, style_pen, emitted_lens[i], i)

        deferred_cands = [i for i in deferred_cands if i not in feat_promoted]
        deferred_cands.sort(key=_bridge_sort_key)

        # Rule A: 1-hop component bridges (and T-junction undershoot reconnects)
        promoted_set = set(feat_promoted)
        remaining_cands = []
        for e_idx in deferred_cands:
            f_out = emitted[e_idx][2]
            props = f_out.get("properties") or {}
            coords = f_out["geometry"]["coordinates"]
            ln = emitted_lens[e_idx]
            is_feat = bool(props.get("featured_route"))
            if not is_feat and ln > 160.0:
                remaining_cands.append(e_idx)
                continue

            hits_s = _touching_vis(coords[0], snap_m=7.5 if not is_feat else 14.0)
            hits_e = _touching_vis(coords[-1], snap_m=7.5 if not is_feat else 14.0)
            if not hits_s or not hits_e:
                remaining_cands.append(e_idx)
                continue

            cids_s = {_cfind(idx_to_cid[o]) for o, _, _ in hits_s if o in idx_to_cid}
            cids_e = {_cfind(idx_to_cid[o]) for o, _, _ in hits_e if o in idx_to_cid}

            bridges_comp = bool(cids_s and cids_e and cids_s.isdisjoint(cids_e))
            bridges_tj = False
            if not bridges_comp and ln <= 35.0:
                # Check T-junction undershoot: end A touches line X, end B touches non-parallel line Y
                st_t, et_t = emitted_tangents[e_idx]
                for oa, _, _ in hits_s:
                    for ob, otx, oty in hits_e:
                        if oa == ob:
                            continue
                        if abs(et_t[0] * otx + et_t[1] * oty) < 0.85:
                            bridges_tj = True
                            break
                    if bridges_tj:
                        break

            if not bridges_comp and not bridges_tj:
                remaining_cands.append(e_idx)
                continue

            # Avoid injecting a new A -> B -> A barber-pole style flicker on non-featured bridges
            # when both sides share the same style A and the bridge has a mismatched style B.
            if bridges_comp and not is_feat:
                style_e = (str(props.get("route_category") or ""), str(props.get("path_subtype") or ""))
                styles_s = {
                    (str((emitted[o][2].get("properties") or {}).get("route_category") or ""),
                     str((emitted[o][2].get("properties") or {}).get("path_subtype") or ""))
                    for o, _, _ in hits_s
                }
                styles_e = {
                    (str((emitted[o][2].get("properties") or {}).get("route_category") or ""),
                     str((emitted[o][2].get("properties") or {}).get("path_subtype") or ""))
                    for o, _, _ in hits_e
                }
                if style_e not in styles_s and style_e not in styles_e and not styles_s.isdisjoint(styles_e):
                    remaining_cands.append(e_idx)
                    continue

            # Guard against creating a new >= 40 m overview parallel double at z<=13 (for ALL routes)
            if target_z <= 13:
                max_ov = 36.0 if bridges_comp else 24.0
                if ln >= max_ov and _parallel_overlap_m(coords, vis_grid_z) >= max_ov:
                    remaining_cands.append(e_idx)
                    continue

            _promote_run(e_idx, f"bridge_restored_z{target_z}" if bridges_comp else f"tjunction_restored_z{target_z}")
            promoted_set.add(e_idx)
            all_c = list(cids_s | cids_e)
            if all_c:
                base_c = all_c[0]
                idx_to_cid[e_idx] = base_c
                for oc in all_c[1:]:
                    _cunion(base_c, oc)

        # Rule B: 2-hop deferred component bridges (<= 110 m combined)
        short_rem = [i for i in remaining_cands if emitted_lens[i] <= 75.0]
        if short_rem:
            rem_ep_inv = 1.0 / 0.00025
            rem_ep_grid = defaultdict(list)
            rem_comp_touch = {}  # e_idx -> (cids_at_start, cids_at_end)
            for e_idx in short_rem:
                coords = emitted[e_idx][2]["geometry"]["coordinates"]
                cs = {_cfind(idx_to_cid[o]) for o, _, _ in _touching_vis(coords[0], snap_m=7.5) if o in idx_to_cid}
                ce = {_cfind(idx_to_cid[o]) for o, _, _ in _touching_vis(coords[-1], snap_m=7.5) if o in idx_to_cid}
                rem_comp_touch[e_idx] = (cs, ce)
                # Index the FREE endpoint of single-ended deferred stubs
                if bool(cs) != bool(ce):
                    free_pt = coords[-1] if cs else coords[0]
                    free_cids = cs if cs else ce
                    lon, lat = float(free_pt[0]), float(free_pt[1])
                    rem_ep_grid[(int(math.floor(lon * rem_ep_inv)), int(math.floor(lat * rem_ep_inv)))].append(
                        (lon, lat, e_idx, free_cids)
                    )
            used_2hop = set()
            for (cx, cy), items in rem_ep_grid.items():
                for lon_a, lat_a, ea, cids_a in items:
                    if ea in used_2hop:
                        continue
                    sx = 111320.0 * math.cos(math.radians(lat_a))
                    for dcx in (-1, 0, 1):
                        for dcy in (-1, 0, 1):
                            for lon_b, lat_b, eb, cids_b in rem_ep_grid.get((cx + dcx, cy + dcy), ()):
                                if eb <= ea or eb in used_2hop:
                                    continue
                                if ((lon_b - lon_a) * sx) ** 2 + ((lat_b - lat_a) * 110540.0) ** 2 > 49.0:
                                    continue
                                if emitted_lens[ea] + emitted_lens[eb] > 110.0:
                                    continue
                                ra_set = {_cfind(c) for c in cids_a}
                                rb_set = {_cfind(c) for c in cids_b}
                                if not ra_set or not rb_set or not ra_set.isdisjoint(rb_set):
                                    continue
                                if target_z <= 13:
                                    ov_a = _parallel_overlap_m(emitted[ea][2]["geometry"]["coordinates"], vis_grid_z)
                                    ov_b = _parallel_overlap_m(emitted[eb][2]["geometry"]["coordinates"], vis_grid_z)
                                    if ov_a + ov_b >= 36.0:
                                        continue
                                _promote_run(ea, f"bridge_2hop_restored_z{target_z}")
                                _promote_run(eb, f"bridge_2hop_restored_z{target_z}")
                                used_2hop.add(ea)
                                used_2hop.add(eb)
                                all_c = list(ra_set | rb_set)
                                base_c = all_c[0]
                                idx_to_cid[ea] = base_c
                                idx_to_cid[eb] = base_c
                                for oc in all_c[1:]:
                                    _cunion(base_c, oc)
                                break
                            if ea in used_2hop:
                                break
                        if ea in used_2hop:
                            break

    # Pass 2a-gen: Defer generalization-stranded floating short islands (< 390 m at z12-z13)
    # ONLY when the component has no featured route AND was genuinely fragmented by generalization
    # (either its pre-generalization orig_base_z <= island_z component was >= 420 m, OR one of its
    # endpoints directly touches a generalization-deferred neighbor with orig_base_z <= island_z
    # inside a >= 420 m z15 component). Naturally short overview routes touching only z15-only local
    # streets, standalone test lines, and raw GIS islands are strictly preserved.
    all_non_conn = [
        i for i in range(n_emitted)
        if str((emitted[i][2].get("properties") or {}).get("route_category") or "") != "connectors"
    ]
    z15_c_map, z15_c_members, _ = _build_comp_map(all_non_conn, ep_snap_m=6.0, tj_snap_m=5.0)
    z15_c_len = {
        cid: sum(emitted_lens[m] for m in members)
        for cid, members in z15_c_members.items()
    }
    for island_z in (12, 13):
        if island_z >= ceil_z or island_z < floor_z:
            continue
        orig_z_eligible = [i for i in all_non_conn if emitted_orig_base_z[i] <= island_z]
        orig_c_map, orig_c_members, _ = _build_comp_map(orig_z_eligible, ep_snap_m=6.0, tj_snap_m=5.0)
        orig_c_len = {
            cid: sum(emitted_lens[m] for m in members)
            for cid, members in orig_c_members.items()
        }
        # Index endpoints of runs deferred away from island_z by generalization
        def_ep_inv = 1.0 / 0.0003
        def_ep_grid = defaultdict(list)
        for i in orig_z_eligible:
            cur_mz = int((emitted[i][2].get("tippecanoe") or {}).get("minzoom") or 15)
            if cur_mz > island_z:
                c_i = emitted[i][2]["geometry"]["coordinates"]
                for pt in (c_i[0], c_i[-1]):
                    def_ep_grid[(int(math.floor(float(pt[0]) * def_ep_inv)), int(math.floor(float(pt[1]) * def_ep_inv)))].append(
                        (float(pt[0]), float(pt[1]))
                    )

        def _touches_deferred_at_z(coords, snap_m=12.0):
            if not def_ep_grid:
                return False
            r2 = snap_m * snap_m
            for pt in (coords[0], coords[-1]):
                lon, lat = float(pt[0]), float(pt[1])
                sx = 111320.0 * math.cos(math.radians(lat))
                cx, cy = int(math.floor(lon * def_ep_inv)), int(math.floor(lat * def_ep_inv))
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py in def_ep_grid.get((cx + dcx, cy + dcy), ()):
                            if ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= r2:
                                return True
            return False

        vis_z = [
            i for i in all_non_conn
            if int((emitted[i][2].get("tippecanoe") or {}).get("minzoom") or 15) <= island_z
        ]
        _, z_members, _ = _build_comp_map(vis_z, ep_snap_m=10.0, tj_snap_m=6.0)
        # Index vertices of large (>= 400 m) surviving components at island_z so unique branches
        # turning off a main corridor (within 32 m of a >= 400 m spine) are NEVER mistaken for
        # floating islands!
        large_inv = 1.0 / 0.0004
        large_pts_grid = defaultdict(list)
        for cid, members in z_members.items():
            if sum(emitted_lens[m] for m in members) >= 400.0:
                for m in members:
                    sub_l, _, _, _ = _subdivide_line(emitted[m][2]["geometry"]["coordinates"], sample_step_m=20.0)
                    for px, py in sub_l:
                        large_pts_grid[(int(math.floor(float(px) * large_inv)), int(math.floor(float(py) * large_inv)))].append(
                            (float(px), float(py))
                        )

        def _near_large_spine(coords, snap_m=32.0):
            if not large_pts_grid:
                return False
            r2 = snap_m * snap_m
            for pt in (coords[0], coords[-1]):
                lon, lat = float(pt[0]), float(pt[1])
                sx = 111320.0 * math.cos(math.radians(lat))
                cx, cy = int(math.floor(lon * large_inv)), int(math.floor(lat * large_inv))
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py in large_pts_grid.get((cx + dcx, cy + dcy), ()):
                            if ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= r2:
                                return True
            return False

        defer_target = clamp_z(15)
        for cid, members in z_members.items():
            tot_len = sum(emitted_lens[m] for m in members)
            if tot_len >= 390.0:
                continue
            if any((emitted[m][2].get("properties") or {}).get("featured_route") for m in members):
                continue
            # Preserve unique branches (>= 120 m) anchored within 32 m of a surviving >= 400 m corridor
            if tot_len >= 120.0 and any(_near_large_spine(emitted[m][2]["geometry"]["coordinates"], snap_m=32.0) for m in members):
                continue
            parent_orig_max = max(orig_c_len.get(orig_c_map.get(m, -1), 0.0) for m in members)
            parent_z15_max = max(z15_c_len.get(z15_c_map.get(m, -1), 0.0) for m in members)
            gen_fragmented = (
                (parent_orig_max >= 420.0 and parent_orig_max > tot_len * 1.25)
                or (
                    parent_z15_max >= 420.0
                    and parent_z15_max > tot_len * 1.25
                    and any(_touches_deferred_at_z(emitted[m][2]["geometry"]["coordinates"]) for m in members)
                )
            )
            if gen_fragmented:
                for m in members:
                    emitted[m][2]["tippecanoe"]["minzoom"] = max(
                        int(emitted[m][2]["tippecanoe"]["minzoom"]), defer_target
                    )
                    stats[f"gen_island_deferred_z{island_z}"] += 1

    # Pass 2d: Final overview parallel-double guard at z12-z13.
    # Catches any residual non-bridge line still running parallel abreast within 5-40 m for >= 42 m
    # next to a higher-prominence surviving z<=13 corridor (excluding distinct featured routes).
    surv_z13_par = [
        i for i in all_non_conn
        if int((emitted[i][2].get("tippecanoe") or {}).get("minzoom") or 15) <= 13
        and emitted_lens[i] >= 42.0
    ]
    if surv_z13_par:
        def _par_rank(i):
            p = emitted[i][2].get("properties") or {}
            cat = str(p.get("route_category") or "")
            sub = str(p.get("path_subtype") or "")
            feat = str(p.get("featured_route") or "")
            try:
                tier = int(p.get("bike_tier") or 4)
            except (TypeError, ValueError):
                tier = 4
            return (
                0 if feat else 1,
                tier,
                _FACILITY_PROMINENCE_RANK.get((cat, sub), 6),
                -emitted_lens[i],
                i,
            )

        surv_z13_par.sort(key=_par_rank)
        par_keep_grid = _OrientedSpatialGrid(cell_deg=0.0006)
        par_defer_z = clamp_z(14)
        for i in surv_z13_par:
            f_out = emitted[i][2]
            p = f_out.get("properties") or {}
            feat = str(p.get("featured_route") or "")
            coords = f_out["geometry"]["coordinates"]
            ln = emitted_lens[i]
            # Distinct featured routes never suppress each other
            req_tag = feat if feat else None
            sub_p, s_lens, s_dirs, cos_l = _subdivide_line(coords, sample_step_m=12.0)
            ov = 0.0
            for a, b, slen, (tx, ty) in zip(sub_p, sub_p[1:], s_lens, s_dirs):
                if tx == 0.0 and ty == 0.0:
                    continue
                mx = 0.5 * (a[0] + b[0])
                my = 0.5 * (a[1] + b[1])
                if par_keep_grid.has_parallel_abreast(
                    mx, my, 40.0, cos_l, tx, ty, min_alignment=0.85, max_along_m=4.0, require_tag=req_tag
                ) and not par_keep_grid.has_parallel_abreast(
                    mx, my, 5.0, cos_l, tx, ty, min_alignment=0.85, max_along_m=2.0, require_tag=req_tag
                ):
                    ov += slen
            if ov >= 42.0 and ov >= 0.40 * ln:
                f_out["tippecanoe"]["minzoom"] = max(int(f_out["tippecanoe"]["minzoom"]), par_defer_z)
                stats["parallel_guard_deferred_z14"] += 1
            else:
                par_keep_grid.add_line(coords, step_m=12.0, tag=feat)

    # Pass 2b-whisker: Defer short (< 35 m) non-featured dead-end whiskers whose free end was
    # truncated by a z > target_z deferral (leaving an ugly dangling stub sticking off a corridor).
    # Reads live minzoom from `emitted` so adjacent whiskers cascade cleanly in a single pass.
    all_def_pt_inv = 1.0 / 0.00025
    all_ep_grid = defaultdict(list)
    for i in all_non_conn:
        coords_i = emitted[i][2]["geometry"]["coordinates"]
        for pt in (coords_i[0], coords_i[-1]):
            lon, lat = float(pt[0]), float(pt[1])
            all_ep_grid[(int(math.floor(lon * all_def_pt_inv)), int(math.floor(lat * all_def_pt_inv)))].append(
                (lon, lat, i)
            )
    whisker_target = clamp_z(15)
    for wz in (12, 13, 14):
        if wz >= ceil_z or wz < floor_z:
            continue
        for i in all_non_conn:
            f_out = emitted[i][2]
            mz_i = int((f_out.get("tippecanoe") or {}).get("minzoom") or 15)
            if mz_i > wz or emitted_lens[i] >= 35.0 or emitted_lens[i] < 2.0:
                continue
            props = f_out.get("properties") or {}
            if props.get("featured_route") or props.get("route_category") == "featured":
                continue
            coords_i = f_out["geometry"]["coordinates"]
            end_vis = [False, False]
            end_long_vis = [False, False]
            end_def_cont = [False, False]
            for ei, pt in enumerate((coords_i[0], coords_i[-1])):
                lon, lat = float(pt[0]), float(pt[1])
                sx = 111320.0 * math.cos(math.radians(lat))
                cx, cy = int(math.floor(lon * all_def_pt_inv)), int(math.floor(lat * all_def_pt_inv))
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py, o_idx in all_ep_grid.get((cx + dcx, cy + dcy), ()):
                            if o_idx == i:
                                continue
                            o_mz = int((emitted[o_idx][2].get("tippecanoe") or {}).get("minzoom") or 15)
                            d2 = ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2
                            if o_mz <= wz and d2 <= 144.0:  # <= 12 m
                                end_vis[ei] = True
                                if d2 <= 36.0 and emitted_lens[o_idx] > 50.0:
                                    end_long_vis[ei] = True
                            elif o_mz > wz and d2 <= 36.0:  # <= 6 m deferred continuation
                                end_def_cont[ei] = True
            if (end_long_vis[0] and not end_vis[1] and end_def_cont[1]) or (
                end_long_vis[1] and not end_vis[0] and end_def_cont[0]
            ):
                f_out["tippecanoe"]["minzoom"] = max(mz_i, whisker_target)
                stats[f"whisker_deferred_z{wz}"] += 1

    # Pass 2a: Defer short floating orphan generic-sidepath islands (<= orphan_max_len_m)
    # left disconnected at z<=14 after parallel splitting to z15+ instead of deleting them.
    if anc_grid:
        surviving_sp_z14 = [
            e_idx
            for e_idx, (_, _, f_out) in enumerate(emitted)
            if int((f_out.get("tippecanoe") or {}).get("minzoom") or 13) <= 14
            and _is_generic_sidepath(f_out.get("properties") or {})
        ]
        if surviving_sp_z14:
            get_orphan_node = _make_endpoint_snapper(snap_m=14.0)
            o_adj = defaultdict(list)
            o_meta = {}
            for e_idx in surviving_sp_z14:
                coords = emitted[e_idx][2]["geometry"]["coordinates"]
                u = get_orphan_node(float(coords[0][0]), float(coords[0][1]))
                v = get_orphan_node(float(coords[-1][0]), float(coords[-1][1]))
                sub_pts_o, _, _, _ = _subdivide_line(coords, sample_step_m=20.0)
                anchored = any(_is_near_anchor_pt(pt, snap_m=32.0) for pt in sub_pts_o)
                o_meta[e_idx] = (u, v, anchored, polyline_length_m(coords))
                o_adj[u].append(e_idx)
                o_adj[v].append(e_idx)

            visited = set()
            orphan_target_z = clamp_z(15)
            for e_idx in surviving_sp_z14:
                if e_idx in visited:
                    continue
                comp = []
                stack = [e_idx]
                visited.add(e_idx)
                has_anchor = False
                tot_len = 0.0
                while stack:
                    cur = stack.pop()
                    comp.append(cur)
                    u, v, anc, ln = o_meta[cur]
                    if anc:
                        has_anchor = True
                    tot_len += ln
                    for nxt in o_adj[u] + o_adj[v]:
                        if nxt not in visited:
                            visited.add(nxt)
                            stack.append(nxt)
                if not has_anchor and tot_len <= orphan_max_len_m:
                    for cur in comp:
                        emitted[cur][2]["tippecanoe"]["minzoom"] = max(
                            int(emitted[cur][2]["tippecanoe"]["minzoom"]), orphan_target_z
                        )
                        stats["orphan_deferred_z15"] += 1

    # Pass 2b: Topological dangling corridor-stub cleanup.
    # Defer short (<= stub_max_len_m) non-featured, non-arterial-lane features at z<=13
    # ONLY when at least one endpoint is dangling (doesn't touch another surviving z<=13
    # segment within 12 m) AND every sample point lies inside the corridor envelope
    # (<= stub_radius_m) of longer surviving z<=13 corridors.
    ep_cell_deg = 0.00025
    ep_inv = 1.0 / ep_cell_deg
    ep_grid = defaultdict(list)
    surviving_z13 = []
    for e_idx, (_, _, f_out) in enumerate(emitted):
        mz = int((f_out.get("tippecanoe") or {}).get("minzoom") or 13)
        if mz > 13:
            continue
        surviving_z13.append(e_idx)
        coords = f_out["geometry"]["coordinates"]
        for pt in (coords[0], coords[-1]):
            key = (int(math.floor(float(pt[0]) * ep_inv)), int(math.floor(float(pt[1]) * ep_inv)))
            ep_grid[key].append((float(pt[0]), float(pt[1]), e_idx))

    def _endpoint_connected(pt, self_idx, snap_m=12.0):
        lon, lat = float(pt[0]), float(pt[1])
        cos_lat = math.cos(math.radians(lat))
        sx = 111320.0 * cos_lat
        r2 = snap_m * snap_m
        cx, cy = int(math.floor(lon * ep_inv)), int(math.floor(lat * ep_inv))
        for dcx in (-1, 0, 1):
            for dcy in (-1, 0, 1):
                for px, py, oidx in ep_grid.get((cx + dcx, cy + dcy), ()):
                    if oidx == self_idx:
                        continue
                    dx = (px - lon) * sx
                    dy = (py - lat) * 110540.0
                    if dx * dx + dy * dy <= r2:
                        return True
        return False

    backbone_grid = _OrientedSpatialGrid(cell_deg=0.0006)
    for e_idx in surviving_z13:
        coords = emitted[e_idx][2]["geometry"]["coordinates"]
        if polyline_length_m(coords) > stub_max_len_m:
            backbone_grid.add_line(coords, step_m=10.0)

    if backbone_grid.cells:
        stub_target_z = clamp_z(15)
        for e_idx in surviving_z13:
            f_out = emitted[e_idx][2]
            props = f_out.get("properties") or {}
            if props.get("featured_route") or props.get("route_category") in (
                "featured",
                "lanes",
                "protected",
            ):
                continue
            coords = f_out["geometry"]["coordinates"]
            if polyline_length_m(coords) > stub_max_len_m:
                continue
            if _endpoint_connected(coords[0], e_idx) and _endpoint_connected(coords[-1], e_idx):
                continue
            sub_pts_stub, _, _, cos_lat_stub = _subdivide_line(coords, sample_step_m=8.0)
            if all(
                backbone_grid.is_inside_corridor_envelope(
                    pt[0], pt[1], stub_radius_m, cos_lat_stub, max_along_m=12.0
                )
                for pt in sub_pts_stub
            ):
                f_out["tippecanoe"]["minzoom"] = max(int(f_out["tippecanoe"]["minzoom"]), stub_target_z)
                stats["stub_deferred_z15"] += 1

    # Restore original draw order so layer stacking (e.g. loops above trails) stays deterministic.
    combined = emitted + passthrough
    combined.sort(key=lambda entry: (entry[0], entry[1]))
    result = {
        "type": "FeatureCollection",
        "features": [entry[2] for entry in combined],
    }
    if return_stats:
        return result, dict(stats)
    return result
