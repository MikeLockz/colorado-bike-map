"""Iterative energy-minimizing minzoom optimizer for multiscale bike-route tiles.

Given a warm-started list of generalized line runs (each with an integer
``minzoom`` in ``[orig_base_z, ceil_z]``), this solver precomputes the static
topological adjacency and parallel-conflict graphs once, then runs deterministic
iterative block moves (bridge restoration, featured-route repair, cross-street
side-flip swaps, stranded island resolution, parallel-double resolution, and
whisker/flicker cleanup).

Every candidate move is evaluated jointly across all affected overview zooms
(z12, z13, z14) under a single explicit energy function balancing:
  - Featured-route & corridor continuity (no pop-in cliffs / dashed gaps)
  - Overview non-redundancy (no >= 40 m parallel doubles at z12-z13)
  - Corridor side consistency (no cross-street curb zigzags)
  - Clean junctions (no T-junction undershoots, floating islands, or whiskers)
  - Coverage fidelity (never over-hiding legitimate overview routes)

Because every accepted move strictly reduces the unified objective (and moves
are bounded by finite discrete minzoom states), the loop is guaranteed to
converge without pass-ordering oscillation.
"""

from __future__ import annotations

import heapq
import math
from collections import Counter, defaultdict

# ---------------------------------------------------------------------------
# Objective Energy Weights (lower energy = cleaner map)
# ---------------------------------------------------------------------------

W_FEAT_SPLIT = 140.0     # Disconnected featured_route component (connected at z15)
W_COMP_SPLIT = 36.0      # General z15 component split at overview zoom
W_PARALLEL = 58.0        # Parallel double/triple (>= 40 m abreast at z<=13)
W_SIDE_FLIP = 28.0       # Cross-street lateral curb flip (8-40 m shift)
W_DASHED_GAP = 22.0      # Collinear dashed gap (8-100 m) bridged at z15
W_TJ_UNDERSHOOT = 18.0   # T-junction undershoot (5-15 m) with deferred touch
W_ISLAND = 26.0          # Generalization-stranded floating island (< 395 m at z<=13)
W_WHISKER = 15.0         # Truncated dead-end whisker (< 35 m)
W_FLICKER = 105.0        # Barber-pole style alternation (> compound non-featured moves, < W_FEAT_SPLIT)
W_SEAM_GAP = 20.0        # Jurisdiction seam gap at z13
W_COVERAGE_PER_M = 0.012 # Mild penalty per deferred meter (protects coverage floor)
W_FEAT_COV_PER_M = 0.08  # Strong fidelity weight for featured-route meters

_FACILITY_PROMINENCE_RANK = {
    ("featured", ""): 0,
    ("protected", ""): 1,
    ("paths", "paved"): 2,
    ("lanes", ""): 3,
    ("paths", "sidepath"): 4,
    ("paths", "soft"): 5,
    ("designated", ""): 6,
    ("connectors", ""): 7,
}


def _scale_x(lat: float) -> float:
    return 111320.0 * math.cos(math.radians(lat))


def _dist_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    sx = _scale_x(0.5 * (lat1 + lat2))
    return math.hypot((lon2 - lon1) * sx, (lat2 - lat1) * 110540.0)


def _subdivide_pts(coords: list, step_m: float = 10.0) -> list[tuple[float, float, float, float, float]]:
    """Return sampled points [(lon, lat, tx, ty, seg_len_m)] along a polyline."""
    if len(coords) < 2:
        return []
    out: list[tuple[float, float, float, float, float]] = []
    for a, b in zip(coords, coords[1:]):
        lon1, lat1 = float(a[0]), float(a[1])
        lon2, lat2 = float(b[0]), float(b[1])
        sx = _scale_x(0.5 * (lat1 + lat2))
        dx = (lon2 - lon1) * sx
        dy = (lat2 - lat1) * 110540.0
        ln = math.hypot(dx, dy)
        if ln <= 1e-6:
            continue
        tx, ty = dx / ln, dy / ln
        steps = max(1, int(math.ceil(ln / step_m)))
        sub_ln = ln / steps
        for k in range(steps):
            t = (k + 0.5) / steps
            out.append((lon1 + (lon2 - lon1) * t, lat1 + (lat2 - lat1) * t, tx, ty, sub_ln))
    return out


def _endpoint_outward_tangents(coords: list) -> tuple[tuple[float, float], tuple[float, float]]:
    """Return outward-pointing unit tangents at start (pointing away from line) and end."""
    if len(coords) < 2:
        return (0.0, 0.0), (0.0, 0.0)
    # Start tangent (walk forward until >= 1 m)
    lon0, lat0 = float(coords[0][0]), float(coords[0][1])
    sx0 = _scale_x(lat0)
    st = (0.0, 0.0)
    for pt in coords[1:]:
        dx = (float(pt[0]) - lon0) * sx0
        dy = (float(pt[1]) - lat0) * 110540.0
        ln = math.hypot(dx, dy)
        if ln >= 0.5:
            st = (-dx / ln, -dy / ln)
            break
    lon1, lat1 = float(coords[-1][0]), float(coords[-1][1])
    sx1 = _scale_x(lat1)
    et = (0.0, 0.0)
    for pt in reversed(coords[:-1]):
        dx = (lon1 - float(pt[0])) * sx1
        dy = (lat1 - float(pt[1])) * 110540.0
        ln = math.hypot(dx, dy)
        if ln >= 0.5:
            et = (dx / ln, dy / ln)
            break
    return st, et


class _UnionFind:
    __slots__ = ("parent",)

    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        p = self.parent
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb
        return True


def _build_components_from_adj(
    active_nodes: list[int],
    adj: dict[int, list[int]],
) -> tuple[dict[int, int], dict[int, list[int]]]:
    """Build connected components over active_nodes using precomputed adjacency lists."""
    active_set = set(active_nodes)
    node_to_cid: dict[int, int] = {}
    cid_to_members: dict[int, list[int]] = {}
    cid = 0
    for start in active_nodes:
        if start in node_to_cid:
            continue
        comp = []
        stack = [start]
        node_to_cid[start] = cid
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nb in adj.get(cur, ()):
                if nb in active_set and nb not in node_to_cid:
                    node_to_cid[nb] = cid
                    stack.append(nb)
        cid_to_members[cid] = comp
        cid += 1
    return node_to_cid, cid_to_members


def optimize_minzoom_assignments(
    emitted: list,
    emitted_orig_base_z: list[int],
    *,
    floor_z: int = 8,
    ceil_z: int = 15,
    max_rounds: int = 10,
) -> dict[str, int | float]:
    """Iteratively optimize emitted feature minzooms to minimize visual defects.

    Mutates ``emitted[i][2]["tippecanoe"]["minzoom"]`` in place and returns
    summary statistics (rounds run, moves accepted by family, energy before/after).
    """
    n_all = len(emitted)
    stats: dict[str, int | float] = Counter()
    target_zooms = [z for z in (12, 13, 14) if floor_z <= z < ceil_z]
    if n_all < 2 or not target_zooms:
        return dict(stats)

    def _clamp(z: int) -> int:
        return max(floor_z, min(ceil_z, int(z)))

    # ------------------------------------------------------------------
    # 1. Extract lightweight per-run metadata (non-connector runs only)
    # ------------------------------------------------------------------
    active_ids: list[int] = []
    coords_by_i: dict[int, list] = {}
    lens: list[float] = [0.0] * n_all
    starts: list[tuple[float, float]] = [(0.0, 0.0)] * n_all
    ends: list[tuple[float, float]] = [(0.0, 0.0)] * n_all
    t_starts: list[tuple[float, float]] = [(0.0, 0.0)] * n_all
    t_ends: list[tuple[float, float]] = [(0.0, 0.0)] * n_all
    feat_slugs: list[str] = [""] * n_all
    style_keys: list[tuple[str, str]] = [("", "")] * n_all
    tiers: list[int] = [4] * n_all
    fac_ranks: list[int] = [6] * n_all
    source_regions: list[str] = [""] * n_all
    mz: list[int] = [ceil_z] * n_all
    orig_z: list[int] = [ceil_z] * n_all

    for i in range(n_all):
        f_out = emitted[i][2]
        props = f_out.get("properties") or {}
        cat = str(props.get("route_category") or "")
        if cat == "connectors":
            continue
        coords = (f_out.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        ln = sum(_dist_m(float(a[0]), float(a[1]), float(b[0]), float(b[1])) for a, b in zip(coords, coords[1:]))
        if ln < 0.5:
            continue
        sub = str(props.get("path_subtype") or "")
        slug = str(props.get("featured_route") or "")
        try:
            tier = int(props.get("bike_tier") or 4)
        except (TypeError, ValueError):
            tier = 4
        sr = str(props.get("SOURCE_REGION") or props.get("source_region") or "")
        cur_z = _clamp(int((f_out.get("tippecanoe") or {}).get("minzoom") or ceil_z))
        bz = _clamp(int(emitted_orig_base_z[i]))

        active_ids.append(i)
        coords_by_i[i] = coords
        lens[i] = ln
        starts[i] = (float(coords[0][0]), float(coords[0][1]))
        ends[i] = (float(coords[-1][0]), float(coords[-1][1]))
        st, et = _endpoint_outward_tangents(coords)
        t_starts[i] = st
        t_ends[i] = et
        feat_slugs[i] = slug
        style_keys[i] = (cat, sub)
        tiers[i] = tier
        fac_ranks[i] = _FACILITY_PROMINENCE_RANK.get((cat, sub), 6)
        source_regions[i] = sr
        mz[i] = cur_z
        orig_z[i] = bz

    if len(active_ids) < 2:
        return dict(stats)

    # Full native Rust solver (spatial graphs + iterative energy convergence) when available.
    try:
        import bike_routing_core  # type: ignore

        if hasattr(bike_routing_core, "rust_optimize_minzoom_assignments"):
            sk_intern: dict[tuple[str, str], int] = {}
            sk_ids: list[int] = []
            for i in active_ids:
                sk = style_keys[i]
                sid = sk_intern.get(sk)
                if sid is None:
                    sid = len(sk_intern)
                    sk_intern[sk] = sid
                sk_ids.append(sid)
            new_mzs, rust_stats = bike_routing_core.rust_optimize_minzoom_assignments(
                active_ids,
                [[(float(p[0]), float(p[1])) for p in coords_by_i[i]] for i in active_ids],
                [lens[i] for i in active_ids],
                [starts[i] for i in active_ids],
                [ends[i] for i in active_ids],
                [t_starts[i] for i in active_ids],
                [t_ends[i] for i in active_ids],
                [feat_slugs[i] for i in active_ids],
                sk_ids,
                [tiers[i] for i in active_ids],
                [fac_ranks[i] for i in active_ids],
                [mz[i] for i in active_ids],
                [orig_z[i] for i in active_ids],
                int(floor_z),
                int(ceil_z),
                int(max_rounds),
            )
            for orig_i, opt_z in zip(active_ids, new_mzs):
                emitted[orig_i][2]["tippecanoe"]["minzoom"] = int(opt_z)
            return dict(rust_stats)
    except Exception:
        pass

    active_set = set(active_ids)

    def _priority_key(i: int) -> tuple:
        return (0 if feat_slugs[i] else 1, tiers[i], fac_ranks[i], -lens[i], i)

    # ------------------------------------------------------------------
    # 2. Precompute Static Spatial Adjacency Graphs (built ONCE)
    # ------------------------------------------------------------------
    rust_spatial = None
    try:
        import bike_routing_core  # type: ignore

        if hasattr(bike_routing_core, "rust_build_minzoom_spatial_graphs"):
            rust_spatial = bike_routing_core.rust_build_minzoom_spatial_graphs(
                active_ids,
                [[(float(p[0]), float(p[1])) for p in coords_by_i[i]] for i in active_ids],
                [lens[i] for i in active_ids],
                [starts[i] for i in active_ids],
                [ends[i] for i in active_ids],
                [t_starts[i] for i in active_ids],
                [t_ends[i] for i in active_ids],
                [feat_slugs[i] for i in active_ids],
                [orig_z[i] for i in active_ids],
            )
    except Exception:
        rust_spatial = None

    touch6_adj: dict[int, set[int]] = defaultdict(set)
    touch10_adj: dict[int, set[int]] = defaultdict(set)
    feat_touch15_adj: dict[int, set[int]] = defaultdict(set)
    end_touch6: dict[tuple[int, int], list[tuple[int, float, bool]]] = defaultdict(list)
    end_touch10: dict[tuple[int, int], list[tuple[int, float, bool, float, float]]] = defaultdict(list)
    end_undershoot15: dict[tuple[int, int], list[tuple[int, float, float, float]]] = defaultdict(list)
    parallel_adj: dict[int, list[tuple[int, float, float]]] = defaultdict(list)
    collinear_ep: dict[tuple[int, int], list[tuple[float, float, int, int]]] = defaultdict(list)
    side_flip_adj: dict[tuple[int, int], list[tuple[int, int, float, float]]] = defaultdict(list)

    if rust_spatial is not None:
        for u, v in rust_spatial["touch6_edges"]:
            touch6_adj[u].add(v)
            touch6_adj[v].add(u)
        for u, v in rust_spatial["touch10_edges"]:
            touch10_adj[u].add(v)
            touch10_adj[v].add(u)
        for u, v in rust_spatial["feat_touch15_edges"]:
            feat_touch15_adj[u].add(v)
            feat_touch15_adj[v].add(u)
        for i, ef, j, d, is_tj in rust_spatial["end_touch6"]:
            end_touch6[(i, ef)].append((j, d, is_tj))
        for i, ef, j, d, is_tj, tx, ty in rust_spatial["end_touch10"]:
            end_touch10[(i, ef)].append((j, d, is_tj, tx, ty))
        for i, ef, j, d, tx, ty in rust_spatial["end_undershoot15"]:
            end_undershoot15[(i, ef)].append((j, d, tx, ty))

        touch6_list = {k: list(v) for k, v in touch6_adj.items()}
        touch10_list = {k: list(v) for k, v in touch10_adj.items()}
        feat_touch15_list = {k: list(v) for k, v in feat_touch15_adj.items()}

        z15_comp, z15_comp_members = _build_components_from_adj(active_ids, touch6_list)
        z15_comp_len = {cid: sum(lens[m] for m in ms) for cid, ms in z15_comp_members.items()}

        orig_comp_by_z: dict[int, dict[int, int]] = {}
        orig_comp_len_by_z: dict[int, dict[int, float]] = {}
        for z in target_zooms:
            elig = [i for i in active_ids if orig_z[i] <= z]
            oc, om = _build_components_from_adj(elig, touch6_list)
            orig_comp_by_z[z] = oc
            orig_comp_len_by_z[z] = {cid: sum(lens[m] for m in ms) for cid, ms in om.items()}

        feat_by_slug: dict[str, list[int]] = defaultdict(list)
        for i in active_ids:
            if feat_slugs[i]:
                feat_by_slug[feat_slugs[i]].append(i)
        feat_z15_comp: dict[str, dict[int, int]] = {}
        for slug, members in feat_by_slug.items():
            fc_map, _ = _build_components_from_adj(members, feat_touch15_list)
            feat_z15_comp[slug] = fc_map

        for i, j, ov_m, avg_p in rust_spatial["parallel_pairs"]:
            parallel_adj[i].append((j, ov_m, avg_p))
            parallel_adj[j].append((i, ov_m, avg_p))

        for i, ef, j, jef, dot, d in rust_spatial["collinear_pairs"]:
            collinear_ep[(i, ef)].append((dot, d, j, jef))
            collinear_ep[(j, jef)].append((dot, d, i, ef))
        for k_c in collinear_ep:
            collinear_ep[k_c].sort(key=lambda t: (t[0], t[1]))

        for i, ef, j, jef, lat_shift, along in rust_spatial["side_flip_pairs"]:
            side_flip_adj[(i, ef)].append((j, jef, lat_shift, along))
            side_flip_adj[(j, jef)].append((i, ef, lat_shift, along))
    else:
        # 2a. Endpoint grid (0.0003 deg ~= 26-33 m) + Interior sample grid (0.00025 deg ~= 22-28 m)
        ep_inv = 1.0 / 0.0003
        ep_grid: dict[tuple[int, int], list[tuple[float, float, int, int]]] = defaultdict(list)
        pt_inv = 1.0 / 0.00025
        pt_grid: dict[tuple[int, int], list[tuple[float, float, float, float, int]]] = defaultdict(list)

        for i in active_ids:
            slon, slat = starts[i]
            elon, elat = ends[i]
            ep_grid[(int(math.floor(slon * ep_inv)), int(math.floor(slat * ep_inv)))].append((slon, slat, i, 0))
            ep_grid[(int(math.floor(elon * ep_inv)), int(math.floor(elat * ep_inv)))].append((elon, elat, i, 1))
            for mlon, mlat, tx, ty, _slen in _subdivide_pts(coords_by_i[i], step_m=8.0):
                pt_grid[(int(math.floor(mlon * pt_inv)), int(math.floor(mlat * pt_inv)))].append((mlon, mlat, tx, ty, i))

        for i in active_ids:
            slug_i = feat_slugs[i]
            for ef, (lon, lat) in ((0, starts[i]), (1, ends[i])):
                sx = _scale_x(lat)
                cx, cy = int(math.floor(lon * ep_inv)), int(math.floor(lat * ep_inv))
                seen_ep_nb: dict[int, float] = {}
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py, j, _jef in ep_grid.get((cx + dcx, cy + dcy), ()):
                            if j == i:
                                continue
                            d = math.hypot((px - lon) * sx, (py - lat) * 110540.0)
                            if d <= 15.0 and (j not in seen_ep_nb or d < seen_ep_nb[j]):
                                seen_ep_nb[j] = d
                for j, d in seen_ep_nb.items():
                    if d <= 6.0:
                        touch6_adj[i].add(j)
                        touch6_adj[j].add(i)
                        end_touch6[(i, ef)].append((j, d, False))
                    if d <= 10.0:
                        touch10_adj[i].add(j)
                        touch10_adj[j].add(i)
                        end_touch10[(i, ef)].append((j, d, False, 0.0, 0.0))
                    if d <= 15.0 and slug_i and slug_i == feat_slugs[j]:
                        feat_touch15_adj[i].add(j)
                        feat_touch15_adj[j].add(i)

                # Interior point touches (T-junctions + 5-15 m undershoot targets)
                pcx, pcy = int(math.floor(lon * pt_inv)), int(math.floor(lat * pt_inv))
                best_pt: dict[int, tuple[float, float, float]] = {}
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py, tx, ty, j in pt_grid.get((pcx + dcx, pcy + dcy), ()):
                            if j == i:
                                continue
                            d = math.hypot((px - lon) * sx, (py - lat) * 110540.0)
                            if d <= 15.5:
                                prev = best_pt.get(j)
                                if prev is None or d < prev[0]:
                                    best_pt[j] = (d, tx, ty)
                for j, (d, tx, ty) in best_pt.items():
                    if d <= 5.0:
                        touch6_adj[i].add(j)
                        touch6_adj[j].add(i)
                        end_touch6[(i, ef)].append((j, d, True))
                    if d <= 6.0:
                        touch10_adj[i].add(j)
                        touch10_adj[j].add(i)
                        end_touch10[(i, ef)].append((j, d, True, tx, ty))
                    if d <= 10.0 and slug_i and slug_i == feat_slugs[j]:
                        feat_touch15_adj[i].add(j)
                        feat_touch15_adj[j].add(i)
                    if 5.0 < d <= 15.0:
                        end_undershoot15[(i, ef)].append((j, d, tx, ty))

        touch6_list = {k: list(v) for k, v in touch6_adj.items()}
        touch10_list = {k: list(v) for k, v in touch10_adj.items()}
        feat_touch15_list = {k: list(v) for k, v in feat_touch15_adj.items()}

        # z15 truth connected components & pre-generalization orig_base_z components
        z15_comp, z15_comp_members = _build_components_from_adj(active_ids, touch6_list)
        z15_comp_len = {cid: sum(lens[m] for m in ms) for cid, ms in z15_comp_members.items()}

        orig_comp_by_z = {}
        orig_comp_len_by_z = {}
        for z in target_zooms:
            elig = [i for i in active_ids if orig_z[i] <= z]
            oc, om = _build_components_from_adj(elig, touch6_list)
            orig_comp_by_z[z] = oc
            orig_comp_len_by_z[z] = {cid: sum(lens[m] for m in ms) for cid, ms in om.items()}

        # Featured-route z15 truth components per slug
        feat_by_slug = defaultdict(list)
        for i in active_ids:
            if feat_slugs[i]:
                feat_by_slug[feat_slugs[i]].append(i)
        feat_z15_comp = {}
        for slug, members in feat_by_slug.items():
            fc_map, _ = _build_components_from_adj(members, feat_touch15_list)
            feat_z15_comp[slug] = fc_map

        # 2b. Parallel-Abreast Conflict Graph (5-40 m lateral, alignment >= 0.85)
        par_inv = 1.0 / 0.0006
        par_grid: dict[tuple[int, int], list[tuple[float, float, float, float, float, int]]] = defaultdict(list)
        samples_by_i: dict[int, list[tuple[float, float, float, float, float]]] = {}
        for i in active_ids:
            if lens[i] < 10.0 or (orig_z[i] >= 15 and not feat_slugs[i]):
                continue
            spts = _subdivide_pts(coords_by_i[i], step_m=12.0)
            samples_by_i[i] = spts
            for mlon, mlat, tx, ty, slen in spts:
                par_grid[(int(math.floor(mlon * par_inv)), int(math.floor(mlat * par_inv)))].append(
                    (mlon, mlat, tx, ty, slen, i)
                )

        par_pair_acc: dict[tuple[int, int], list[float]] = {}
        for i, spts in samples_by_i.items():
            slug_i = feat_slugs[i]
            for mlon, mlat, tx, ty, slen in spts:
                sx = _scale_x(mlat)
                cx, cy = int(math.floor(mlon * par_inv)), int(math.floor(mlat * par_inv))
                best_j: dict[int, float] = {}
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for plon, plat, ptx, pty, _pslen, j in par_grid.get((cx + dcx, cy + dcy), ()):
                            if j <= i:
                                continue
                            slug_j = feat_slugs[j]
                            if slug_i and slug_j and slug_i != slug_j:
                                continue
                            if abs(tx * ptx + ty * pty) < 0.85:
                                continue
                            dx = (mlon - plon) * sx
                            dy = (mlat - plat) * 110540.0
                            along = abs(dx * ptx + dy * pty)
                            if along > 10.0:
                                continue
                            perp = abs(dx * (-pty) + dy * ptx)
                            if 5.0 <= perp <= 40.0:
                                if j not in best_j or perp < best_j[j]:
                                    best_j[j] = perp
                for j, perp in best_j.items():
                    key = (i, j)
                    cur = par_pair_acc.get(key)
                    if cur is None:
                        par_pair_acc[key] = [slen, perp * slen]
                    else:
                        cur[0] += slen
                        cur[1] += perp * slen

        for (i, j), (ov_m, perp_sum) in par_pair_acc.items():
            if ov_m >= 14.0:
                avg_p = perp_sum / max(ov_m, 1e-6)
                parallel_adj[i].append((j, ov_m, avg_p))
                parallel_adj[j].append((i, ov_m, avg_p))

        # 2c. Precompute opposite-side facing endpoint pairs & collinear continuation links
        for i in active_ids:
            if lens[i] < 2.0:
                continue
            for ef, (lon_a, lat_a), (ta_x, ta_y) in ((0, starts[i], t_starts[i]), (1, ends[i], t_ends[i])):
                if ta_x == 0.0 and ta_y == 0.0:
                    continue
                sx = _scale_x(lat_a)
                cx, cy = int(math.floor(lon_a * ep_inv)), int(math.floor(lat_a * ep_inv))
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for px, py, j, jef in ep_grid.get((cx + dcx, cy + dcy), ()):
                            if j <= i or lens[j] < 2.0:
                                continue
                            d = math.hypot((px - lon_a) * sx, (py - lat_a) * 110540.0)
                            if d > 6.0:
                                continue
                            tb_x, tb_y = t_starts[j] if jef == 0 else t_ends[j]
                            dot = ta_x * tb_x + ta_y * tb_y
                            if dot <= -0.70:
                                collinear_ep[(i, ef)].append((dot, d, j, jef))
                                collinear_ep[(j, jef)].append((dot, d, i, ef))
        for k_c in collinear_ep:
            collinear_ep[k_c].sort(key=lambda t: (t[0], t[1]))

        sf_inv = 1.0 / 0.0005
        sf_grid: dict[tuple[int, int], list[tuple[float, float, float, float, int, int]]] = defaultdict(list)
        for i in active_ids:
            for ef, (lon, lat), (tx, ty) in ((0, starts[i], t_starts[i]), (1, ends[i], t_ends[i])):
                if tx == 0.0 and ty == 0.0:
                    continue
                sf_grid[(int(math.floor(lon * sf_inv)), int(math.floor(lat * sf_inv)))].append((lon, lat, tx, ty, i, ef))

        for i in active_ids:
            zi = z15_comp[i]
            for ef, (lon_a, lat_a), (ta_x, ta_y) in ((0, starts[i], t_starts[i]), (1, ends[i], t_ends[i])):
                if ta_x == 0.0 and ta_y == 0.0:
                    continue
                sx = _scale_x(lat_a)
                cx, cy = int(math.floor(lon_a * sf_inv)), int(math.floor(lat_a * sf_inv))
                for dcx in (-1, 0, 1):
                    for dcy in (-1, 0, 1):
                        for lon_b, lat_b, tb_x, tb_y, j, jef in sf_grid.get((cx + dcx, cy + dcy), ()):
                            if j <= i or z15_comp[j] != zi:
                                continue
                            if (ta_x * tb_x + ta_y * tb_y) > -0.78:
                                continue
                            dx = (lon_b - lon_a) * sx
                            dy = (lat_b - lat_a) * 110540.0
                            along = dx * ta_x + dy * ta_y
                            lat_shift = abs(dx * (-ta_y) + dy * ta_x)
                            if -20.0 <= along <= 35.0 and 8.0 <= lat_shift <= 40.0:
                                side_flip_adj[(i, ef)].append((j, jef, lat_shift, along))
                                side_flip_adj[(j, jef)].append((i, ef, lat_shift, along))

    # ------------------------------------------------------------------
    # 3. Helper State & Exact Local Energy Evaluator
    # ------------------------------------------------------------------
    def _is_dangling_end(i: int, ef: int, z: int) -> bool:
        for nb, _d, _tj, _tx, _ty in end_touch10.get((i, ef), ()):
            if mz[nb] <= z:
                return False
        return True

    def _has_vis_touch_at_end(i: int, ef: int, z: int, max_d: float = 10.0) -> bool:
        for nb, d, _tj, _tx, _ty in end_touch10.get((i, ef), ()):
            if mz[nb] <= z and d <= max_d:
                return True
        return False

    def _has_deferred_cont_at_end(i: int, ef: int, z: int) -> bool:
        for nb, _d, _tj in end_touch6.get((i, ef), ()):
            if mz[nb] > z:
                return True
        return False

    def _has_gen_deferred_cont_at_end(i: int, ef: int, z: int) -> bool:
        """True if endpoint touches a neighbor that was eligible at zoom z (orig_z <= z) but deferred."""
        for nb, _d, _tj in end_touch6.get((i, ef), ()):
            if mz[nb] > z and orig_z[nb] <= z:
                return True
        return False

    def _endpoint_is_tj_undershoot(i: int, ef: int, z: int) -> bool:
        if not _is_dangling_end(i, ef, z):
            return False
        if not _has_deferred_cont_at_end(i, ef, z):
            return False
        tx, ty = t_starts[i] if ef == 0 else t_ends[i]
        for nb, _d, ntx, nty in end_undershoot15.get((i, ef), ()):
            if mz[nb] <= z and abs(tx * ntx + ty * nty) < 0.85:
                return True
        return False

    def _is_whisker(i: int, z: int) -> bool:
        if mz[i] > z or feat_slugs[i] or lens[i] >= 35.0 or lens[i] < 2.0:
            return False
        vis0 = _has_vis_touch_at_end(i, 0, z, max_d=10.0)
        vis1 = _has_vis_touch_at_end(i, 1, z, max_d=10.0)
        if vis0 == vis1:
            return False
        free_ef = 1 if vis0 else 0
        att_ef = 0 if vis0 else 1
        att_long = any(
            mz[nb] <= z and d <= 6.0 and lens[nb] > 50.0
            for nb, d, _tj, _tx, _ty in end_touch10.get((i, att_ef), ())
        )
        return att_long and _has_deferred_cont_at_end(i, free_ef, z)

    def _find_flicker_windows_in(nodes: set[int], z: int) -> list[list[int]]:
        """Exact mutual collinear chain walk returning segment lists of barber-pole windows."""
        if len(nodes) < 3:
            return []
        links: dict[tuple[int, int], tuple[int, int]] = {}
        for i in nodes:
            for ef in (0, 1):
                for _dot, _d, nb, nef in collinear_ep.get((i, ef), ()):
                    if nb in nodes:
                        links[(i, ef)] = (nb, nef)
                        break
        mutual = {k: v for k, v in links.items() if links.get(v) == k}

        visited: set[int] = set()
        windows: list[list[int]] = []
        for start_i in nodes:
            if start_i in visited:
                continue
            cur = start_i
            enter_ef = 0
            walk_seen = {cur}
            steps = 0
            while (cur, enter_ef) in mutual and steps < 120:
                nxt, nef = mutual[(cur, enter_ef)]
                if nxt in walk_seen:
                    break
                walk_seen.add(nxt)
                cur = nxt
                enter_ef = 1 - nef
                steps += 1
            chain = [cur]
            visited.add(cur)
            exit_ef = 1 - enter_ef
            steps = 0
            while (cur, exit_ef) in mutual and steps < 120:
                nxt, nef = mutual[(cur, exit_ef)]
                if nxt in visited:
                    break
                visited.add(nxt)
                chain.append(nxt)
                cur = nxt
                exit_ef = 1 - nef
                steps += 1
            if len(chain) < 3:
                continue
            runs = []
            for seg_idx in chain:
                sk = style_keys[seg_idx]
                ln = lens[seg_idx]
                if runs and runs[-1][0] == sk:
                    runs[-1][1] += ln
                    runs[-1][2].append(seg_idx)
                else:
                    runs.append([sk, ln, [seg_idx]])
            if len(runs) < 3:
                continue
            ri = 0
            while ri <= len(runs) - 3:
                r0, r1, r2 = runs[ri], runs[ri + 1], runs[ri + 2]
                is_aba = r0[0] == r2[0] and r1[1] < 250.0
                is_rapid_4 = (
                    ri <= len(runs) - 4
                    and (r1[1] + r2[1]) < 350.0
                    and len({r0[0], r1[0], r2[0], runs[ri + 3][0]}) >= 2
                )
                if is_aba or is_rapid_4:
                    end_ri = min(len(runs), ri + (4 if is_rapid_4 else 3))
                    while end_ri < len(runs) and runs[end_ri - 1][1] < 220.0 and end_ri - ri < 8:
                        end_ri += 1
                    windows.append([s for r in runs[ri:end_ri] for s in r[2]])
                    ri = end_ri
                else:
                    ri += 1
        return windows

    def _local_flicker_window_count(seed_nodes: set[int], z: int) -> int:
        """Exact local count of barber-pole windows (A->B->A <250m or rapid 4-run <350m)."""
        chain_nodes: set[int] = set()
        q = [i for i in seed_nodes if mz[i] <= z and lens[i] >= 2.0]
        for i in seed_nodes:
            for ef in (0, 1):
                for _dot, _d, j, _jef in collinear_ep.get((i, ef), ()):
                    if mz[j] <= z:
                        q.append(j)
        seen_d: dict[int, int] = {}
        for s in q:
            if s not in seen_d:
                seen_d[s] = 0
                chain_nodes.add(s)
        bfs = list(seen_d.keys())
        head = 0
        while head < len(bfs):
            cur = bfs[head]
            head += 1
            cd = seen_d[cur]
            if cd >= 8:
                continue
            for ef in (0, 1):
                for _dot, _d, nb, _nef in collinear_ep.get((cur, ef), ()):
                    if mz[nb] <= z and nb not in seen_d:
                        seen_d[nb] = cd + 1
                        chain_nodes.add(nb)
                        bfs.append(nb)
        return len(_find_flicker_windows_in(chain_nodes, z))

    def _is_flicker_segment(i: int, z: int) -> bool:
        if mz[i] > z or lens[i] >= 360.0:
            return False
        si = style_keys[i]
        s0 = {style_keys[nb] for nb, d, _tj, _tx, _ty in end_touch10.get((i, 0), ()) if mz[nb] <= z and d <= 10.0}
        s1 = {style_keys[nb] for nb, d, _tj, _tx, _ty in end_touch10.get((i, 1), ()) if mz[nb] <= z and d <= 10.0}
        if s0 and s1 and si not in s0 and si not in s1 and not s0.isdisjoint(s1):
            return True
        # Also detect 2-segment inner flicker span: A -> [i (style B) + nb (style B)] -> A within 360 m
        for ef_other, s_side in ((1, s0), (0, s1)):
            if not s_side or si in s_side:
                continue
            for nb, d, _tj, _tx, _ty in end_touch10.get((i, ef_other), ()):
                if mz[nb] > z or d > 10.0 or style_keys[nb] != si or lens[i] + lens[nb] >= 360.0:
                    continue
                for nb_ef in (0, 1):
                    s_far = {
                        style_keys[k]
                        for k, dk, _tk, _x, _y in end_touch10.get((nb, nb_ef), ())
                        if k != i and mz[k] <= z and dk <= 10.0
                    }
                    if s_far and si not in s_far and not s_side.isdisjoint(s_far):
                        return True
        return False

    def _parallel_overlap_against_vis(i: int, z: int, ignore: set[int] | None = None) -> float:
        """Return max single-neighbor overlap and summed overlap (capped at length) at zoom z."""
        if z > 13:
            return 0.0
        max_ov = 0.0
        tot_ov = 0.0
        for nb, ov_m, _perp in parallel_adj.get(i, ()):
            if ignore and nb in ignore:
                continue
            if mz[nb] <= z:
                if ov_m > max_ov:
                    max_ov = ov_m
                tot_ov += ov_m
        return max(max_ov, min(tot_ov, lens[i]))

    def _count_parallel_pairs_in(nodes: set[int], z: int) -> int:
        if z > 13:
            return 0
        seen: set[tuple[int, int]] = set()
        cnt = 0
        for i in nodes:
            if mz[i] > z:
                continue
            for nb, ov_m, _perp in parallel_adj.get(i, ()):
                if mz[nb] <= z and ov_m >= 40.0:
                    key = (i, nb) if i < nb else (nb, i)
                    if key not in seen:
                        seen.add(key)
                        cnt += 1
        return cnt

    def _defer_cost(i: int, cur_z: int) -> float:
        if cur_z <= orig_z[i]:
            return 0.0
        scale = W_FEAT_COV_PER_M if feat_slugs[i] else (W_COVERAGE_PER_M * (1.5 if tiers[i] <= 2 else 0.7))
        # Penalty proportional to how many overview zoom levels above orig_z were lost
        lost_zooms = sum(1 for z in target_zooms if orig_z[i] <= z < cur_z)
        return scale * lens[i] * max(1, lost_zooms)

    def _local_connectivity_metrics(
        seed_nodes: set[int],
        z: int,
        comp_map: dict[int, int],
        comp_members: dict[int, list[int]],
    ) -> tuple[int, int, int]:
        """Compute exact (split_excess, feat_split_excess, gen_island_count) over affected components."""
        # Gather all z15 components touched by seed_nodes (bounded BFS over z15-relevant visible components)
        affected_z15_cids = {z15_comp[i] for i in seed_nodes}
        # Only inspect visible runs in those z15 components that are within 2 component hops or directly touched
        local_vis: set[int] = set()
        # Use touch10_list to collect visible runs within affected existing components + seed_nodes
        visited_cids: set[int] = set()
        for i in seed_nodes:
            if i in comp_map:
                visited_cids.add(comp_map[i])
            for nb in touch10_list.get(i, ()):
                if nb in comp_map:
                    visited_cids.add(comp_map[nb])
            if mz[i] <= z:
                local_vis.add(i)
        # Cap component expansion if a mega-component is touched (use bounded local BFS of 35 hops!)
        mega = any(len(comp_members.get(c, ())) > 180 for c in visited_cids)
        if not mega:
            for c in visited_cids:
                for m in comp_members.get(c, ()):
                    if mz[m] <= z:
                        local_vis.add(m)
        else:
            # Bounded BFS from seed_nodes up to 40 hops through currently visible nodes
            q = [i for i in seed_nodes if mz[i] <= z]
            for i in seed_nodes:
                for nb in touch10_list.get(i, ()):
                    if mz[nb] <= z:
                        q.append(nb)
            seen = set(q)
            depth = {x: 0 for x in q}
            head = 0
            while head < len(q):
                cur = q[head]
                head += 1
                d = depth[cur]
                if d >= 40:
                    continue
                for nb in touch10_list.get(cur, ()):
                    if mz[nb] <= z and nb not in seen:
                        seen.add(nb)
                        depth[nb] = d + 1
                        q.append(nb)
            local_vis = seen

        if not local_vis:
            return 0, 0, 0

        _, sub_c2m = _build_components_from_adj(list(local_vis), touch10_list)
        # Count splits per z15_comp
        z15_to_sub_cids: dict[int, set[int]] = defaultdict(set)
        islands = 0
        for scid, members in sub_c2m.items():
            tot_ln = 0.0
            has_feat = False
            for m in members:
                tot_ln += lens[m]
                if feat_slugs[m]:
                    has_feat = True
                if z15_comp[m] in affected_z15_cids:
                    z15_to_sub_cids[z15_comp[m]].add(scid)
            if z <= 13 and not has_feat and tot_ln < 395.0:
                # Check if genuinely generalization-fragmented
                p_orig = max(orig_comp_len_by_z[z].get(orig_comp_by_z[z].get(m, -1), 0.0) for m in members)
                p_z15 = max(z15_comp_len.get(z15_comp[m], 0.0) for m in members)
                if (p_orig >= 420.0 and p_orig > tot_ln * 1.25) or (
                    p_z15 >= 420.0
                    and p_z15 > tot_ln * 1.25
                    and any(_has_gen_deferred_cont_at_end(m, 0, z) or _has_gen_deferred_cont_at_end(m, 1, z) for m in members)
                ):
                    islands += 1

        split_excess = sum(max(0, len(scids) - 1) for scids in z15_to_sub_cids.values())

        # Featured slug splits over affected slugs
        affected_slugs = {feat_slugs[i] for i in seed_nodes if feat_slugs[i]}
        feat_splits = 0
        for slug in affected_slugs:
            vis_s = [m for m in feat_by_slug[slug] if mz[m] <= z]
            if len(vis_s) < 2:
                continue
            _, s_c2m = _build_components_from_adj(vis_s, feat_touch15_list)
            fz15 = feat_z15_comp[slug]
            z15_s_map: dict[int, set[int]] = defaultdict(set)
            for scid, ms in s_c2m.items():
                for m in ms:
                    z15_s_map[fz15[m]].add(scid)
            feat_splits += sum(max(0, len(scids) - 1) for scids in z15_s_map.values())

        return split_excess, feat_splits, islands

    def _local_neighborhood_energy(
        move_nodes: set[int],
        z: int,
        comp_map: dict[int, int],
        comp_members: dict[int, list[int]],
    ) -> float:
        """Exact local potential energy on move_nodes + their 1-hop spatial neighborhood at zoom z."""
        nbhd: set[int] = set(move_nodes)
        for i in move_nodes:
            for nb in touch10_list.get(i, ()):
                nbhd.add(nb)
            for nb, _ov, _p in parallel_adj.get(i, ()):
                nbhd.add(nb)
            for ef in (0, 1):
                for j, _jef, _ls, _al in side_flip_adj.get((i, ef), ()):
                    nbhd.add(j)

        splits, feat_splits, islands = _local_connectivity_metrics(move_nodes, z, comp_map, comp_members)
        par_pairs = _count_parallel_pairs_in(nbhd, z)

        tj_cnt = 0
        whisker_cnt = 0
        sf_pairs: set[tuple[int, int]] = set()
        for i in nbhd:
            if mz[i] > z:
                continue
            if _is_whisker(i, z):
                whisker_cnt += 1
            for ef in (0, 1):
                if _endpoint_is_tj_undershoot(i, ef, z):
                    tj_cnt += 1
                if _is_dangling_end(i, ef, z):
                    for j, jef, _ls, _al in side_flip_adj.get((i, ef), ()):
                        if mz[j] <= z and _is_dangling_end(j, jef, z):
                            pk = (i, j) if i < j else (j, i)
                            sf_pairs.add(pk)

        flicker_cnt = _local_flicker_window_count(move_nodes, z)

        return (
            W_FEAT_SPLIT * feat_splits
            + W_COMP_SPLIT * splits
            + W_PARALLEL * par_pairs
            + W_ISLAND * islands
            + W_SIDE_FLIP * len(sf_pairs)
            + W_TJ_UNDERSHOOT * tj_cnt
            + W_WHISKER * whisker_cnt
            + W_FLICKER * flicker_cnt
        )

    def _count_feat_splits_for_slug(slug: str, z: int) -> int:
        if not slug:
            return 0
        vis_s = [m for m in feat_by_slug[slug] if mz[m] <= z]
        if len(vis_s) < 2:
            return 0
        _, s_c2m = _build_components_from_adj(vis_s, feat_touch15_list)
        fz15 = feat_z15_comp[slug]
        z15_s_map: dict[int, set[int]] = defaultdict(set)
        for scid, ms in s_c2m.items():
            for m in ms:
                z15_s_map[fz15[m]].add(scid)
        return sum(max(0, len(scids) - 1) for scids in z15_s_map.values())

    def _creates_barber_pole_flicker(d_idx: int, z: int) -> bool:
        """True if promoting non-featured d_idx strictly increases local barber-pole windows."""
        if feat_slugs[d_idx] or lens[d_idx] >= 360.0:
            return False
        before_fw = _local_flicker_window_count({d_idx}, z)
        old_z = mz[d_idx]
        mz[d_idx] = min(old_z, z)
        try:
            after_fw = _local_flicker_window_count({d_idx}, z)
            return after_fw > before_fw
        finally:
            mz[d_idx] = old_z

    def _evaluate_move_delta(
        proposal: dict[int, int],
        comp_maps_by_z: dict[int, dict[int, int]],
        comp_members_by_z: dict[int, dict[int, list[int]]],
    ) -> float:
        """Compute exact ΔE across all affected zooms for an atomic minzoom proposal."""
        old_vals = {i: mz[i] for i in proposal}
        affected_z = [
            z for z in target_zooms
            if any((old_vals[i] <= z) != (proposal[i] <= z) for i in proposal)
        ]
        if not affected_z:
            return 0.0

        move_nodes = set(proposal.keys())
        e_before = sum(_defer_cost(i, old_vals[i]) for i in proposal)
        for z in affected_z:
            e_before += _local_neighborhood_energy(move_nodes, z, comp_maps_by_z[z], comp_members_by_z[z])

        # Apply tentatively
        for i, nz in proposal.items():
            mz[i] = nz

        e_after = sum(_defer_cost(i, proposal[i]) for i in proposal)
        for z in affected_z:
            e_after += _local_neighborhood_energy(move_nodes, z, comp_maps_by_z[z], comp_members_by_z[z])

        # Restore
        for i, oz in old_vals.items():
            mz[i] = oz

        return e_after - e_before

    # Helper to check whether a short component is a protected unique branch anchored near a >=400m spine
    def _build_large_spine_grid(z: int, comp_members: dict[int, list[int]]):
        inv = 1.0 / 0.0004
        grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
        for _cid, members in comp_members.items():
            if sum(lens[m] for m in members) >= 400.0:
                for m in members:
                    for mlon, mlat, _tx, _ty, _sl in _subdivide_pts(coords_by_i[m], step_m=20.0):
                        grid[(int(math.floor(mlon * inv)), int(math.floor(mlat * inv)))].append((mlon, mlat))
        return inv, grid

    def _near_large_spine(i: int, inv: float, grid: dict, snap_m: float = 32.0) -> bool:
        if not grid:
            return False
        r2 = snap_m * snap_m
        for lon, lat in (starts[i], ends[i]):
            sx = _scale_x(lat)
            cx, cy = int(math.floor(lon * inv)), int(math.floor(lat * inv))
            for dcx in (-1, 0, 1):
                for dcy in (-1, 0, 1):
                    for px, py in grid.get((cx + dcx, cy + dcy), ()):
                        if ((px - lon) * sx) ** 2 + ((py - lat) * 110540.0) ** 2 <= r2:
                            return True
        return False

    # ------------------------------------------------------------------
    # 4. Iterative Energy-Minimizing Convergence Loop
    # ------------------------------------------------------------------
    for round_idx in range(1, max_rounds + 1):
        round_moves = 0

        # Refresh exact per-zoom connected components at the start of each round
        comp_maps_by_z: dict[int, dict[int, int]] = {}
        comp_members_by_z: dict[int, dict[int, list[int]]] = {}
        next_cid_by_z: dict[int, int] = {}
        dirty_zooms: set[int] = set()
        for z in target_zooms:
            vis_z = [i for i in active_ids if mz[i] <= z]
            cm, cmem = _build_components_from_adj(vis_z, touch10_list)
            comp_maps_by_z[z] = cm
            comp_members_by_z[z] = cmem
            next_cid_by_z[z] = (max(cmem.keys()) + 1) if cmem else 0

        def _ensure_fresh_comps(zooms_to_check: list[int] | tuple[int, ...] = target_zooms) -> None:
            for cz in zooms_to_check:
                if cz in dirty_zooms:
                    vis_cz = [i for i in active_ids if mz[i] <= cz]
                    cm_cz, cmem_cz = _build_components_from_adj(vis_cz, touch10_list)
                    comp_maps_by_z[cz] = cm_cz
                    comp_members_by_z[cz] = cmem_cz
                    next_cid_by_z[cz] = (max(cmem_cz.keys()) + 1) if cmem_cz else 0
                    dirty_zooms.discard(cz)

        def _patch_comps_after_commit(proposal: dict[int, int], old_vals: dict[int, int]) -> None:
            """Keep comp_maps_by_z / comp_members_by_z synchronized after every accepted move."""
            for cz in target_zooms:
                promoted_cz = [k for k, nz in proposal.items() if old_vals[k] > cz >= nz]
                deferred_cz = [k for k, nz in proposal.items() if old_vals[k] <= cz < nz]
                if not promoted_cz and not deferred_cz:
                    continue
                if cz in dirty_zooms:
                    continue
                cm_cz = comp_maps_by_z[cz]
                cmem_cz = comp_members_by_z[cz]
                if promoted_cz and not deferred_cz:
                    # Pure promotion: merge touched components incrementally
                    for p in promoted_cz:
                        touched_cids = {cm_cz[nb] for nb in touch10_list.get(p, ()) if nb in cm_cz}
                        if not touched_cids:
                            ncid = next_cid_by_z[cz]
                            next_cid_by_z[cz] = ncid + 1
                            cm_cz[p] = ncid
                            cmem_cz[ncid] = [p]
                        else:
                            # Merge smaller components into the largest touched component
                            base_c = max(touched_cids, key=lambda c: len(cmem_cz.get(c, ())))
                            cm_cz[p] = base_c
                            cmem_cz[base_c].append(p)
                            for oc in touched_cids:
                                if oc != base_c and oc in cmem_cz:
                                    for m in cmem_cz[oc]:
                                        cm_cz[m] = base_c
                                    cmem_cz[base_c].extend(cmem_cz.pop(oc))
                else:
                    # Deferral or atomic swap: re-partition affected components locally when bounded
                    touched_cids = set()
                    for k in promoted_cz + deferred_cz:
                        if k in cm_cz:
                            touched_cids.add(cm_cz[k])
                        for nb in touch10_list.get(k, ()):
                            if nb in cm_cz:
                                touched_cids.add(cm_cz[nb])
                    tot_sz = sum(len(cmem_cz.get(c, ())) for c in touched_cids)
                    if tot_sz > 250:
                        dirty_zooms.add(cz)
                    else:
                        local_nodes = []
                        for c in touched_cids:
                            for m in cmem_cz.pop(c, ()):
                                cm_cz.pop(m, None)
                                if mz[m] <= cz:
                                    local_nodes.append(m)
                        for p in promoted_cz:
                            if p not in cm_cz and mz[p] <= cz:
                                local_nodes.append(p)
                        if local_nodes:
                            _, sub_cmem = _build_components_from_adj(list(set(local_nodes)), touch10_list)
                            for ms in sub_cmem.values():
                                ncid = next_cid_by_z[cz]
                                next_cid_by_z[cz] = ncid + 1
                                cmem_cz[ncid] = ms
                                for m in ms:
                                    cm_cz[m] = ncid

        def _eval_fresh(proposal: dict[int, int]) -> float:
            _ensure_fresh_comps()
            return _evaluate_move_delta(proposal, comp_maps_by_z, comp_members_by_z)

        def _commit(proposal: dict[int, int], stat_key: str) -> None:
            nonlocal round_moves
            old_vals = {k: mz[k] for k in proposal}
            for k, nz in proposal.items():
                # Defense-in-depth: never lower minzoom below orig_z[k]
                mz[k] = max(orig_z[k], nz)
            _patch_comps_after_commit({k: mz[k] for k in proposal}, old_vals)
            stats[stat_key] += 1
            round_moves += 1

        # ==============================================================
        # MOVE FAMILY A: Featured-Route Continuity Repair (z12, z13, z14)
        # Dijkstra up to 6 hops / <= 350 m; also tests joint (promote bridge +
        # defer redundant non-featured parallel sibling) when blocked!
        # ==============================================================
        for z in target_zooms:
            for slug, all_slug_ids in sorted(feat_by_slug.items()):
                vis_slug = [i for i in all_slug_ids if mz[i] <= z]
                if len(vis_slug) < 2:
                    continue
                s_c2id, s_c2m = _build_components_from_adj(vis_slug, feat_touch15_list)
                if len(s_c2m) < 2:
                    continue
                fz15 = feat_z15_comp[slug]
                # Only repair component pairs that are connected at z15
                z15_groups: dict[int, set[int]] = defaultdict(set)
                for scid, ms in s_c2m.items():
                    for m in ms:
                        z15_groups[fz15[m]].add(scid)
                broken_scids = {scid for scids in z15_groups.values() if len(scids) >= 2 for scid in scids}
                if not broken_scids:
                    continue

                # Candidate deferred segments: ONLY segments originally eligible at zoom z
                # (orig_z <= z) so z15-only local streets never leak onto overview maps.
                def_slug_set = {i for i in all_slug_ids if mz[i] > z and orig_z[i] <= z}
                def_pool = set(def_slug_set)
                for vi in vis_slug:
                    for nb in touch10_list.get(vi, ()):
                        if mz[nb] > z and orig_z[nb] <= z and not feat_slugs[nb] and lens[nb] <= 60.0:
                            def_pool.add(nb)
                if not def_pool:
                    continue

                # Map each deferred candidate to the visible slug components it touches
                def_touch_sc: dict[int, set[int]] = {}
                for d_idx in def_pool:
                    touched = set()
                    adj_src = feat_touch15_list if d_idx in def_slug_set else touch10_list
                    for nb in adj_src.get(d_idx, ()):
                        if nb in s_c2id:
                            touched.add(s_c2id[nb])
                    if touched:
                        def_touch_sc[d_idx] = touched

                uf_s = _UnionFind(len(s_c2m))
                rejected_feat_paths: set[tuple[int, ...]] = set()
                for _attempt in range(min(30, len(def_pool))):
                    best_cand = None  # (total_len, path)
                    for start_d, scs in def_touch_sc.items():
                        if mz[start_d] <= z:
                            continue
                        roots = {uf_s.find(c) for c in scs}
                        if len(roots) >= 2:
                            pkey = (start_d,)
                            if pkey not in rejected_feat_paths and lens[start_d] <= 800.0:
                                if best_cand is None or lens[start_d] < best_cand[0]:
                                    best_cand = (lens[start_d], [start_d], sorted(roots)[:2])
                            continue
                        if not roots:
                            continue
                        src_r = next(iter(roots))
                        pq = [(lens[start_d], 1, [start_d])]
                        best_d = {start_d: lens[start_d]}
                        while pq:
                            cur_ln, hops, path = heapq.heappop(pq)
                            if best_cand is not None and cur_ln >= best_cand[0]:
                                break
                            last_d = path[-1]
                            if cur_ln > best_d.get(last_d, float("inf")) + 1e-6 or hops >= 6:
                                continue
                            adj_step = feat_touch15_list if last_d in def_slug_set else touch10_list
                            for nb in adj_step.get(last_d, ()):
                                if nb not in def_pool or mz[nb] <= z or nb in path:
                                    continue
                                n_ln = cur_ln + lens[nb]
                                if n_ln > 800.0:
                                    continue
                                n_path = path + [nb]
                                nb_roots = {uf_s.find(c) for c in def_touch_sc.get(nb, ())} - {src_r}
                                if nb_roots:
                                    pkey = tuple(sorted(n_path))
                                    if pkey not in rejected_feat_paths:
                                        if best_cand is None or n_ln < best_cand[0]:
                                            best_cand = (n_ln, n_path, [src_r, next(iter(nb_roots))])
                                elif n_ln < best_d.get(nb, float("inf")):
                                    best_d[nb] = n_ln
                                    heapq.heappush(pq, (n_ln, hops + 1, n_path))

                    if best_cand is None:
                        break
                    _tot_ln, path, (r1, r2) = best_cand
                    proposal = {p: max(orig_z[p], min(mz[p], z)) for p in path}

                    # If promoting this featured bridge at z<=13 conflicts with ANY parallel siblings
                    # (non-featured or redundant same-slug stubs), evaluate jointly deferring those
                    # blockers so the featured backbone stays continuous without parallel doubles!
                    if z <= 13:
                        path_set = set(path)
                        par_blockers_nonfeat = set()
                        par_blockers_all = set()
                        for p in path:
                            for nb, ov_m, _perp in parallel_adj.get(p, ()):
                                if nb not in path_set and mz[nb] <= z and ov_m >= 14.0:
                                    if not feat_slugs[nb]:
                                        par_blockers_nonfeat.add(nb)
                                        par_blockers_all.add(nb)
                                    elif feat_slugs[nb] == slug:
                                        par_blockers_all.add(nb)
                        best_prop = proposal
                        best_de = _eval_fresh(proposal)
                        for bset in (par_blockers_nonfeat, par_blockers_all):
                            if bset and len(bset) <= 6:
                                joint_prop = dict(proposal)
                                for b in bset:
                                    joint_prop[b] = max(mz[b], _clamp(14))
                                de_joint = _eval_fresh(joint_prop)
                                if de_joint < best_de:
                                    best_prop = joint_prop
                                    best_de = de_joint
                    else:
                        best_prop = proposal
                        best_de = _eval_fresh(proposal)

                    # Hard guards: featured bridge must strictly reduce featured splits and never
                    # create a NEW >= 40 m parallel double at z<=13
                    if best_de < -0.5:
                        before_fs = _count_feat_splits_for_slug(slug, z)
                        old_m = {k: mz[k] for k in best_prop}
                        for k, nv in best_prop.items():
                            mz[k] = nv
                        after_fs = _count_feat_splits_for_slug(slug, z)
                        creates_par = z <= 13 and any(
                            _parallel_overlap_against_vis(p, z) >= 40.0
                            for p in path
                        )
                        for k, ov in old_m.items():
                            mz[k] = ov
                        if after_fs >= before_fs or creates_par:
                            rejected_feat_paths.add(tuple(sorted(path)))
                            continue

                    if best_de < -0.5:
                        _commit(best_prop, f"opt_featured_bridge_z{z}")
                        uf_s.union(r1, r2)
                        for p in path:
                            s_c2id[p] = uf_s.find(r1)
                    else:
                        rejected_feat_paths.add(tuple(sorted(path)))

        # ==============================================================
        # MOVE FAMILY B: General Bridge & T-Junction Undershoot Repair
        # ==============================================================
        for z in target_zooms:
            _ensure_fresh_comps()
            cm = comp_maps_by_z[z]
            cmem = comp_members_by_z[z]

            # Collect deferred candidates eligible for bridging at zoom z
            # (strictly orig_z[i] <= z so z15-only local streets never leak into z12-z14)
            def_cands = [
                i for i in active_ids
                if mz[i] > z and orig_z[i] <= z and lens[i] <= 220.0
            ]
            # Sort: featured first, shorter bridges first, style-matching first
            def_cands.sort(key=lambda i: (0 if feat_slugs[i] else 1, lens[i], i))

            # B1: 1-hop component bridges & T-junction undershoot reconnects
            single_end_stubs: list[tuple[int, int, list[int]]] = []
            for d_idx in def_cands:
                if mz[d_idx] <= z:
                    continue
                _ensure_fresh_comps((z,))
                cm = comp_maps_by_z[z]
                vis_nbs0 = [nb for nb, d, _tj, _tx, _ty in end_touch10.get((d_idx, 0), ()) if mz[nb] <= z and d <= 8.0 and nb in cm]
                vis_nbs1 = [nb for nb, d, _tj, _tx, _ty in end_touch10.get((d_idx, 1), ()) if mz[nb] <= z and d <= 8.0 and nb in cm]
                c0 = {cm[nb] for nb in vis_nbs0}
                c1 = {cm[nb] for nb in vis_nbs1}
                if bool(c0) != bool(c1) and lens[d_idx] <= 90.0:
                    single_end_stubs.append((d_idx, 1 if c0 else 0, vis_nbs0 if c0 else vis_nbs1))
                    continue
                if not c0 or not c1:
                    continue

                bridges_comp = c0.isdisjoint(c1)
                bridges_tj = False
                if not bridges_comp and lens[d_idx] <= 42.0:
                    # Check if d_idx reconnects a T-junction undershoot
                    tx1, ty1 = t_ends[d_idx]
                    tx0, ty0 = t_starts[d_idx]
                    for nb0, _d0, _tj0, _x0, _y0 in end_touch10.get((d_idx, 0), ()):
                        if mz[nb0] > z:
                            continue
                        for nb1, _d1, tj1, ntx1, nty1 in end_touch10.get((d_idx, 1), ()):
                            if mz[nb1] <= z and nb1 != nb0 and tj1 and abs(tx1 * ntx1 + ty1 * nty1) < 0.85:
                                bridges_tj = True
                                break
                        if bridges_tj:
                            break
                    if not bridges_tj:
                        for nb1, _d1, _tj1, _x1, _y1 in end_touch10.get((d_idx, 1), ()):
                            if mz[nb1] > z:
                                continue
                            for nb0, _d0, tj0, ntx0, nty0 in end_touch10.get((d_idx, 0), ()):
                                if mz[nb0] <= z and nb0 != nb1 and tj0 and abs(tx0 * ntx0 + ty0 * nty0) < 0.85:
                                    bridges_tj = True
                                    break
                            if bridges_tj:
                                break

                if not bridges_comp and not bridges_tj:
                    continue
                if _creates_barber_pole_flicker(d_idx, z):
                    continue
                # Non-featured short bridge must not introduce >= 38 m parallel double at z<=13
                if z <= 13 and _parallel_overlap_against_vis(d_idx, z) >= 38.0:
                    continue

                proposal = {d_idx: max(orig_z[d_idx], min(mz[d_idx], z))}
                de = _eval_fresh(proposal)
                if de < -0.5:
                    _commit(proposal, f"opt_bridge_1hop_z{z}" if bridges_comp else f"opt_tj_reconnect_z{z}")

            # B2: 2-hop deferred bridges (<= 150 m combined) connecting distinct components
            if single_end_stubs:
                stub_map = {d_idx: (free_ef, vis_nbs) for d_idx, free_ef, vis_nbs in single_end_stubs if mz[d_idx] > z}
                used_b2: set[int] = set()
                for ea, (free_a, vis_nbs_a) in stub_map.items():
                    if ea in used_b2 or mz[ea] <= z:
                        continue
                    for nb, d_ab, _tj in end_touch6.get((ea, free_a), ()):
                        if nb <= ea or nb in used_b2 or nb not in stub_map or mz[nb] <= z:
                            continue
                        if lens[ea] + lens[nb] > 150.0:
                            continue
                        _free_b, vis_nbs_b = stub_map[nb]
                        # Read LIVE component IDs via attached visible neighbor nodes
                        _ensure_fresh_comps((z,))
                        cm = comp_maps_by_z[z]
                        ra = {cm[m] for m in vis_nbs_a if m in cm}
                        rb = {cm[m] for m in vis_nbs_b if m in cm}
                        if not ra or not rb or not ra.isdisjoint(rb):
                            continue
                        # Check barber-pole flicker jointly with both ea and nb visible
                        before_fw = _local_flicker_window_count({ea, nb}, z)
                        old_ea, old_nb = mz[ea], mz[nb]
                        mz[ea] = max(orig_z[ea], min(old_ea, z))
                        mz[nb] = max(orig_z[nb], min(old_nb, z))
                        after_fw = _local_flicker_window_count({ea, nb}, z)
                        mz[ea], mz[nb] = old_ea, old_nb
                        if after_fw > before_fw:
                            continue
                        if z <= 13:
                            if (
                                _parallel_overlap_against_vis(ea, z)
                                + _parallel_overlap_against_vis(nb, z)
                                >= 38.0
                            ):
                                continue
                        proposal = {
                            ea: max(orig_z[ea], min(mz[ea], z)),
                            nb: max(orig_z[nb], min(mz[nb], z)),
                        }
                        de = _eval_fresh(proposal)
                        if de < -0.5:
                            _commit(proposal, f"opt_bridge_2hop_z{z}")
                            used_b2.add(ea)
                            used_b2.add(nb)
                            break

        # ==============================================================
        # MOVE FAMILY C: Cross-Street Side-Flip Atomic Swap (z12, z13, z14)
        # When visible endpoints A and B face each other across a 8-40 m lateral
        # shift, try atomically promoting A's deferred same-side continuation D
        # while deferring B (its opposite-side parallel sibling).
        # ==============================================================
        for z in target_zooms:
            vis_z = [i for i in active_ids if mz[i] <= z]
            cm, cmem = _build_components_from_adj(vis_z, touch10_list)
            comp_maps_by_z[z] = cm
            comp_members_by_z[z] = cmem

            swapped_this_z: set[int] = set()
            for (ia, efa), sf_list in side_flip_adj.items():
                if mz[ia] > z or ia in swapped_this_z or not _is_dangling_end(ia, efa, z):
                    continue
                for ib, efb, _lat_s, _along_s in sf_list:
                    if mz[ib] > z or ib in swapped_this_z or not _is_dangling_end(ib, efb, z):
                        continue
                    # Try both directions: (keep ia, swap ib -> d) or (keep ib, swap ia -> d)
                    best_swap = None  # (delta_e, proposal)
                    for keep_i, keep_ef, victim_i in ((ia, efa, ib), (ib, efb, ia)):
                        if feat_slugs[victim_i] and feat_slugs[victim_i] != feat_slugs[keep_i]:
                            continue
                        # Find deferred parallel sibling d of victim_i that touches keep_i's dangling end
                        # (or is within 15 m collinearly of keep_i's dangling end)
                        for d_cand, ov_m, _perp in parallel_adj.get(victim_i, ()):
                            if mz[d_cand] <= z or orig_z[d_cand] > z or d_cand in swapped_this_z:
                                continue
                            # Preserve style consistency so a side-flip swap never introduces a barber-pole flicker
                            if style_keys[d_cand] not in (style_keys[keep_i], style_keys[victim_i]):
                                continue
                            if ov_m < 0.55 * min(lens[victim_i], lens[d_cand]):
                                continue
                            if lens[d_cand] < 0.70 * lens[victim_i] or lens[d_cand] > 1.45 * lens[victim_i]:
                                continue
                            # Check d_cand connects to keep_i's dangling end (within 10 m)
                            touches_keep = any(
                                nb == d_cand for nb, _d, _tj, _tx, _ty in end_touch10.get((keep_i, keep_ef), ())
                            )
                            if not touches_keep:
                                continue
                            # Ensure promoting d_cand (ignoring victim_i) won't create a parallel double at z<=13
                            if z <= 13 and _parallel_overlap_against_vis(d_cand, z, ignore={victim_i}) >= 38.0:
                                continue
                            prop = {d_cand: max(orig_z[d_cand], min(mz[d_cand], z)), victim_i: max(mz[victim_i], _clamp(15))}
                            de = _eval_fresh(prop)
                            if de < -1.0 and (best_swap is None or de < best_swap[0]):
                                best_swap = (de, prop)
                    if best_swap is not None:
                        _, prop = best_swap
                        _commit(prop, f"opt_side_flip_swap_z{z}")
                        swapped_this_z.update(prop.keys())
                        break

        # ==============================================================
        # MOVE FAMILY D: Stranded Floating Island Resolution (z12, z13)
        # Compete Bridge vs. Defer under the same energy function!
        # ==============================================================
        for z in (12, 13):
            if z not in target_zooms:
                continue
            _ensure_fresh_comps()
            cmem = comp_members_by_z[z]
            spine_inv, spine_grid = _build_large_spine_grid(z, cmem)

            for cid, members in list(cmem.items()):
                members = [m for m in members if mz[m] <= z]
                if not members:
                    continue
                tot_ln = sum(lens[m] for m in members)
                if tot_ln >= 390.0:
                    continue
                if any(feat_slugs[m] for m in members):
                    continue
                # Protect >= 120 m unique branches anchored within 32 m of a >= 400 m spine
                if tot_ln >= 120.0 and any(_near_large_spine(m, spine_inv, spine_grid, snap_m=32.0) for m in members):
                    continue
                # Must be genuinely fragmented by generalization (deferred neighbor must have orig_z <= z)
                p_orig = max(orig_comp_len_by_z[z].get(orig_comp_by_z[z].get(m, -1), 0.0) for m in members)
                p_z15 = max(z15_comp_len.get(z15_comp[m], 0.0) for m in members)
                touches_gen_def = any(
                    _has_gen_deferred_cont_at_end(m, 0, z) or _has_gen_deferred_cont_at_end(m, 1, z)
                    for m in members
                )
                gen_frag = (p_orig >= 420.0 and p_orig > tot_ln * 1.25) or (
                    p_z15 >= 420.0 and p_z15 > tot_ln * 1.25 and touches_gen_def
                )
                if not gen_frag:
                    continue

                # Defer genuinely stranded z12-z13 fragments directly to z15 so they do not
                # pop up half-connected as raw dangling spurs at z14.
                defer_target = _clamp(15)
                if defer_target <= z:
                    continue
                prop = {m: max(mz[m], defer_target) for m in members}
                de = _eval_fresh(prop)
                if de < -0.5:
                    _commit(prop, f"opt_island_deferred_z{z}")

        # ==============================================================
        # MOVE FAMILY E: Overview Parallel Double Resolution (z12, z13)
        # Evaluates deferring the lower-priority member to z+1/z14 ONLY when
        # total energy strictly drops (never breaks a featured route!).
        # ==============================================================
        for z in (12, 13):
            if z not in target_zooms:
                continue
            _ensure_fresh_comps()
            vis_z = [i for i in active_ids if mz[i] <= z]

            par_pairs_z: list[tuple[float, int, int]] = []
            seen_pp: set[tuple[int, int]] = set()
            for i in vis_z:
                for j, ov_m, _perp in parallel_adj.get(i, ()):
                    if j <= i or mz[j] > z or ov_m < 40.0:
                        continue
                    if (i, j) not in seen_pp:
                        seen_pp.add((i, j))
                        par_pairs_z.append((ov_m, i, j))
            par_pairs_z.sort(key=lambda t: (-t[0], t[1], t[2]))

            defer_z = _clamp(14)
            for _ov_m, i, j in par_pairs_z:
                if mz[i] > z or mz[j] > z:
                    continue
                # Try deferring lower-priority first, then higher-priority (if non-featured)
                lo, hi = (j, i) if _priority_key(i) <= _priority_key(j) else (i, j)
                cands = [lo]
                if not feat_slugs[hi]:
                    cands.append(hi)
                best_prop = None
                best_de = -0.5
                for victim in cands:
                    if mz[victim] >= defer_z:
                        continue
                    # Hard invariant: never defer a featured segment if it splits its featured route
                    v_slug = feat_slugs[victim]
                    if v_slug:
                        before_fs = _count_feat_splits_for_slug(v_slug, z)
                        old_v = mz[victim]
                        mz[victim] = defer_z
                        after_fs = _count_feat_splits_for_slug(v_slug, z)
                        mz[victim] = old_v
                        if after_fs > before_fs:
                            continue
                    prop = {victim: defer_z}
                    de = _eval_fresh(prop)
                    if de < best_de:
                        best_de = de
                        best_prop = prop
                if best_prop is not None:
                    _commit(best_prop, f"opt_parallel_deferred_z{z}")

        # ==============================================================
        # MOVE FAMILY F: Whisker & Barber-Pole Flicker Cleanup (z12..z14)
        # ==============================================================
        for z in target_zooms:
            _ensure_fresh_comps()
            vis_z = [i for i in active_ids if mz[i] <= z]

            # F1: Truncated < 35 m dead-end whiskers
            for i in vis_z:
                if mz[i] > z or not _is_whisker(i, z):
                    continue
                prop = {i: max(mz[i], _clamp(15))}
                de = _eval_fresh(prop)
                if de < -0.5:
                    _commit(prop, f"opt_whisker_deferred_z{z}")

            # F2: Barber-pole flicker swap (scan exact flicker windows & swap mismatched segments
            # with style-consistent deferred parallel siblings)
            vis_z_set = {i for i in vis_z if mz[i] <= z and lens[i] >= 2.0}
            flicker_wins = _find_flicker_windows_in(vis_z_set, z)
            for win_segs in flicker_wins:
                win_styles = Counter(style_keys[s] for s in win_segs)
                dom_style = win_styles.most_common(1)[0][0]
                for i in win_segs:
                    if mz[i] > z or feat_slugs[i] or style_keys[i] == dom_style:
                        continue
                    swapped_fl = False
                    for alt, ov_m, _perp in parallel_adj.get(i, ()):
                        if mz[alt] <= z or orig_z[alt] > z or style_keys[alt] != dom_style:
                            continue
                        if ov_m < 0.35 * min(lens[i], lens[alt]):
                            continue
                        if z <= 13 and _parallel_overlap_against_vis(alt, z, ignore={i}) >= 38.0:
                            continue
                        prop = {alt: max(orig_z[alt], min(mz[alt], z)), i: max(mz[i], _clamp(15))}
                        de = _eval_fresh(prop)
                        if de < -0.5:
                            _commit(prop, f"opt_flicker_swap_z{z}")
                            swapped_fl = True
                            break
                    if not swapped_fl and lens[i] < 140.0:
                        # Also test deferring a short redundant non-featured flicker middle ONLY if
                        # deferring eliminates the flicker without introducing splits/undershoots.
                        prop = {i: max(mz[i], _clamp(15))}
                        de = _eval_fresh(prop)
                        if de < -25.0:
                            _commit(prop, f"opt_flicker_defer_z{z}")

        stats["opt_rounds"] = round_idx
        if round_moves == 0:
            break

    # Commit optimized minzooms back to emitted features
    for i in active_ids:
        emitted[i][2]["tippecanoe"]["minzoom"] = mz[i]

    return dict(stats)
