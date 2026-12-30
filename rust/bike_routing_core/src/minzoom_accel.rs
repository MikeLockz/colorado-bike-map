//! Parallel Rust spatial graph builder for `backend/minzoom_optimizer.py` (Tier 2).
//!
//! Precomputes the four static spatial adjacency graphs (Steps 2a, 2b, 2c of
//! `optimize_minzoom_assignments`) with exact mathematical parity to Python,
//! accelerated via `rayon` and flat `FxHashMap` cell grids:
//!   - Endpoint & T-junction touches (`touch6_adj`, `touch10_adj`, `feat_touch15_adj`,
//!     `end_touch6`, `end_touch10`, `end_undershoot15`)
//!   - Parallel-abreast conflict graph (`parallel_adj`, >= 14 m abreast within 5-40 m)
//!   - Collinear endpoint continuations (`collinear_ep`)
//!   - Cross-street side-flip facing pairs (`side_flip_adj`)

use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};

#[inline]
fn scale_x(lat: f64) -> f64 {
    111320.0 * lat.to_radians().cos()
}

fn subdivide_pts(coords: &[(f64, f64)], step_m: f64) -> Vec<(f64, f64, f64, f64, f64)> {
    if coords.len() < 2 {
        return Vec::new();
    }
    let mut out = Vec::new();
    for pair in coords.windows(2) {
        let (lon1, lat1) = pair[0];
        let (lon2, lat2) = pair[1];
        let sx = scale_x(0.5 * (lat1 + lat2));
        let dx = (lon2 - lon1) * sx;
        let dy = (lat2 - lat1) * 110540.0;
        let ln = dx.hypot(dy);
        if ln <= 1e-6 {
            continue;
        }
        let tx = dx / ln;
        let ty = dy / ln;
        let steps = ((ln / step_m).ceil() as usize).max(1);
        let sub_ln = ln / (steps as f64);
        for k in 0..steps {
            let t = (k as f64 + 0.5) / (steps as f64);
            out.push((lon1 + (lon2 - lon1) * t, lat1 + (lat2 - lat1) * t, tx, ty, sub_ln));
        }
    }
    out
}

pub struct MinzoomSpatialInput {
    pub active_ids: Vec<usize>,
    pub coords: Vec<Vec<(f64, f64)>>,
    pub lens: Vec<f64>,
    pub starts: Vec<(f64, f64)>,
    pub ends: Vec<(f64, f64)>,
    pub t_starts: Vec<(f64, f64)>,
    pub t_ends: Vec<(f64, f64)>,
    pub feat_slugs: Vec<String>,
    pub orig_z: Vec<i32>,
}

pub struct MinzoomSpatialOutput {
    pub touch6_edges: Vec<(usize, usize)>,
    pub touch10_edges: Vec<(usize, usize)>,
    pub feat_touch15_edges: Vec<(usize, usize)>,
    pub end_touch6: Vec<(usize, u8, usize, f64, bool)>,
    pub end_touch10: Vec<(usize, u8, usize, f64, bool, f64, f64)>,
    pub end_undershoot15: Vec<(usize, u8, usize, f64, f64, f64)>,
    pub parallel_pairs: Vec<(usize, usize, f64, f64)>,
    pub collinear_pairs: Vec<(usize, u8, usize, u8, f64, f64)>,
    pub side_flip_pairs: Vec<(usize, u8, usize, u8, f64, f64)>,
    pub z15_comp_pairs: Vec<(usize, usize)>,
}

fn build_z15_components(
    active_ids: &[usize],
    touch6_edges: &[(usize, usize)],
) -> FxHashMap<usize, usize> {
    let mut adj: FxHashMap<usize, Vec<usize>> = FxHashMap::default();
    for &(u, v) in touch6_edges {
        adj.entry(u).or_default().push(v);
        adj.entry(v).or_default().push(u);
    }
    let active_set: FxHashSet<usize> = active_ids.iter().copied().collect();
    let mut node_to_cid: FxHashMap<usize, usize> = FxHashMap::default();
    let mut cid = 0usize;
    let mut stack = Vec::new();
    for &start in active_ids {
        if node_to_cid.contains_key(&start) {
            continue;
        }
        node_to_cid.insert(start, cid);
        stack.push(start);
        while let Some(cur) = stack.pop() {
            if let Some(nbs) = adj.get(&cur) {
                for &nb in nbs {
                    if active_set.contains(&nb) && !node_to_cid.contains_key(&nb) {
                        node_to_cid.insert(nb, cid);
                        stack.push(nb);
                    }
                }
            }
        }
        cid += 1;
    }
    node_to_cid
}

pub fn build_minzoom_spatial_graphs(input: &MinzoomSpatialInput) -> MinzoomSpatialOutput {
    let n = input.active_ids.len();
    if n < 2 {
        return MinzoomSpatialOutput {
            touch6_edges: Vec::new(),
            touch10_edges: Vec::new(),
            feat_touch15_edges: Vec::new(),
            end_touch6: Vec::new(),
            end_touch10: Vec::new(),
            end_undershoot15: Vec::new(),
            parallel_pairs: Vec::new(),
            collinear_pairs: Vec::new(),
            side_flip_pairs: Vec::new(),
            z15_comp_pairs: Vec::new(),
        };
    }

    // ------------------------------------------------------------------
    // 2a. Endpoint grid (0.0003 deg) + Interior sample grid (0.00025 deg)
    // ------------------------------------------------------------------
    let ep_inv = 1.0 / 0.0003;
    let pt_inv = 1.0 / 0.00025;

    let mut ep_grid: FxHashMap<(i32, i32), Vec<(f64, f64, usize, u8)>> = FxHashMap::default();
    for idx in 0..n {
        let orig_i = input.active_ids[idx];
        let (slon, slat) = input.starts[idx];
        let (elon, elat) = input.ends[idx];
        ep_grid
            .entry(((slon * ep_inv).floor() as i32, (slat * ep_inv).floor() as i32))
            .or_default()
            .push((slon, slat, idx, 0));
        ep_grid
            .entry(((elon * ep_inv).floor() as i32, (elat * ep_inv).floor() as i32))
            .or_default()
            .push((elon, elat, idx, 1));
        let _ = orig_i;
    }

    // Parallel subdivision at 8m for interior pt_grid
    let pts8_by_idx: Vec<Vec<(f64, f64, f64, f64, f64)>> = input
        .coords
        .par_iter()
        .map(|c| subdivide_pts(c, 8.0))
        .collect();

    let mut pt_grid: FxHashMap<(i32, i32), Vec<(f64, f64, f64, f64, usize)>> = FxHashMap::default();
    for (idx, spts) in pts8_by_idx.iter().enumerate() {
        for &(mlon, mlat, tx, ty, _slen) in spts {
            pt_grid
                .entry(((mlon * pt_inv).floor() as i32, (mlat * pt_inv).floor() as i32))
                .or_default()
                .push((mlon, mlat, tx, ty, idx));
        }
    }

    // Parallel endpoint-to-endpoint & endpoint-to-interior touch discovery
    #[allow(clippy::type_complexity)]
    let touch_per_idx: Vec<(
        Vec<(usize, usize)>,
        Vec<(usize, usize)>,
        Vec<(usize, usize)>,
        Vec<(usize, u8, usize, f64, bool)>,
        Vec<(usize, u8, usize, f64, bool, f64, f64)>,
        Vec<(usize, u8, usize, f64, f64, f64)>,
    )> = (0..n)
        .into_par_iter()
        .map(|idx| {
            let orig_i = input.active_ids[idx];
            let slug_i = &input.feat_slugs[idx];
            let mut t6 = Vec::new();
            let mut t10 = Vec::new();
            let mut ft15 = Vec::new();
            let mut et6 = Vec::new();
            let mut et10 = Vec::new();
            let mut eu15 = Vec::new();

            let endpoints = [(0u8, input.starts[idx]), (1u8, input.ends[idx])];
            for (ef, (lon, lat)) in endpoints {
                let sx = scale_x(lat);
                let cx = (lon * ep_inv).floor() as i32;
                let cy = (lat * ep_inv).floor() as i32;
                let mut seen_ep_nb: FxHashMap<usize, f64> = FxHashMap::default();
                for dcx in -1..=1 {
                    for dcy in -1..=1 {
                        if let Some(bucket) = ep_grid.get(&(cx + dcx, cy + dcy)) {
                            for &(px, py, j_idx, _jef) in bucket {
                                if j_idx == idx {
                                    continue;
                                }
                                let d = ((px - lon) * sx).hypot((py - lat) * 110540.0);
                                if d <= 15.0 {
                                    seen_ep_nb
                                        .entry(j_idx)
                                        .and_modify(|prev| {
                                            if d < *prev {
                                                *prev = d;
                                            }
                                        })
                                        .or_insert(d);
                                }
                            }
                        }
                    }
                }
                for (j_idx, d) in seen_ep_nb {
                    let orig_j = input.active_ids[j_idx];
                    if d <= 6.0 {
                        t6.push((orig_i, orig_j));
                        et6.push((orig_i, ef, orig_j, d, false));
                    }
                    if d <= 10.0 {
                        t10.push((orig_i, orig_j));
                        et10.push((orig_i, ef, orig_j, d, false, 0.0, 0.0));
                    }
                    if d <= 15.0 && !slug_i.is_empty() && slug_i == &input.feat_slugs[j_idx] {
                        ft15.push((orig_i, orig_j));
                    }
                }

                // Interior point touches
                let pcx = (lon * pt_inv).floor() as i32;
                let pcy = (lat * pt_inv).floor() as i32;
                let mut best_pt: FxHashMap<usize, (f64, f64, f64)> = FxHashMap::default();
                for dcx in -1..=1 {
                    for dcy in -1..=1 {
                        if let Some(bucket) = pt_grid.get(&(pcx + dcx, pcy + dcy)) {
                            for &(px, py, tx, ty, j_idx) in bucket {
                                if j_idx == idx {
                                    continue;
                                }
                                let d = ((px - lon) * sx).hypot((py - lat) * 110540.0);
                                if d <= 15.5 {
                                    best_pt
                                        .entry(j_idx)
                                        .and_modify(|prev| {
                                            if d < prev.0 {
                                                *prev = (d, tx, ty);
                                            }
                                        })
                                        .or_insert((d, tx, ty));
                                }
                            }
                        }
                    }
                }
                for (j_idx, (d, tx, ty)) in best_pt {
                    let orig_j = input.active_ids[j_idx];
                    if d <= 5.0 {
                        t6.push((orig_i, orig_j));
                        et6.push((orig_i, ef, orig_j, d, true));
                    }
                    if d <= 6.0 {
                        t10.push((orig_i, orig_j));
                        et10.push((orig_i, ef, orig_j, d, true, tx, ty));
                    }
                    if d <= 10.0 && !slug_i.is_empty() && slug_i == &input.feat_slugs[j_idx] {
                        ft15.push((orig_i, orig_j));
                    }
                    if d > 5.0 && d <= 15.0 {
                        eu15.push((orig_i, ef, orig_j, d, tx, ty));
                    }
                }
            }

            (t6, t10, ft15, et6, et10, eu15)
        })
        .collect();

    let mut touch6_edges = Vec::new();
    let mut touch10_edges = Vec::new();
    let mut feat_touch15_edges = Vec::new();
    let mut end_touch6 = Vec::new();
    let mut end_touch10 = Vec::new();
    let mut end_undershoot15 = Vec::new();

    for (t6, t10, ft15, et6, et10, eu15) in touch_per_idx {
        touch6_edges.extend(t6);
        touch10_edges.extend(t10);
        feat_touch15_edges.extend(ft15);
        end_touch6.extend(et6);
        end_touch10.extend(et10);
        end_undershoot15.extend(eu15);
    }

    let z15_comp = build_z15_components(&input.active_ids, &touch6_edges);
    let z15_comp_by_idx: Vec<usize> = input
        .active_ids
        .iter()
        .map(|orig_i| *z15_comp.get(orig_i).unwrap_or(&usize::MAX))
        .collect();

    // ------------------------------------------------------------------
    // 2b. Parallel-Abreast Conflict Graph (5-40 m lateral, |dot| >= 0.85)
    // ------------------------------------------------------------------
    let par_inv = 1.0 / 0.0006;
    let eligible_par: Vec<(usize, Vec<(f64, f64, f64, f64, f64)>)> = (0..n)
        .into_par_iter()
        .filter_map(|idx| {
            if input.lens[idx] < 10.0 || (input.orig_z[idx] >= 15 && input.feat_slugs[idx].is_empty()) {
                return None;
            }
            Some((idx, subdivide_pts(&input.coords[idx], 12.0)))
        })
        .collect();

    let mut par_grid: FxHashMap<(i32, i32), Vec<(f64, f64, f64, f64, usize)>> = FxHashMap::default();
    for &(idx, ref spts) in &eligible_par {
        for &(mlon, mlat, tx, ty, _slen) in spts {
            par_grid
                .entry(((mlon * par_inv).floor() as i32, (mlat * par_inv).floor() as i32))
                .or_default()
                .push((mlon, mlat, tx, ty, idx));
        }
    }

    let parallel_pairs: Vec<(usize, usize, f64, f64)> = eligible_par
        .par_iter()
        .flat_map_iter(|(idx, spts)| {
            let orig_i = input.active_ids[*idx];
            let slug_i = &input.feat_slugs[*idx];
            let mut acc: FxHashMap<usize, (f64, f64)> = FxHashMap::default();
            let mut best_j: FxHashMap<usize, f64> = FxHashMap::default();

            for &(mlon, mlat, tx, ty, slen) in spts {
                let sx = scale_x(mlat);
                let cx = (mlon * par_inv).floor() as i32;
                let cy = (mlat * par_inv).floor() as i32;
                best_j.clear();
                for dcx in -1..=1 {
                    for dcy in -1..=1 {
                        if let Some(bucket) = par_grid.get(&(cx + dcx, cy + dcy)) {
                            for &(plon, plat, ptx, pty, j_idx) in bucket {
                                let orig_j = input.active_ids[j_idx];
                                if orig_j <= orig_i {
                                    continue;
                                }
                                let slug_j = &input.feat_slugs[j_idx];
                                if !slug_i.is_empty() && !slug_j.is_empty() && slug_i != slug_j {
                                    continue;
                                }
                                if (tx * ptx + ty * pty).abs() < 0.85 {
                                    continue;
                                }
                                let dx = (mlon - plon) * sx;
                                let dy = (mlat - plat) * 110540.0;
                                let along = (dx * ptx + dy * pty).abs();
                                if along > 10.0 {
                                    continue;
                                }
                                let perp = (dx * (-pty) + dy * ptx).abs();
                                if (5.0..=40.0).contains(&perp) {
                                    best_j
                                        .entry(j_idx)
                                        .and_modify(|p| {
                                            if perp < *p {
                                                *p = perp;
                                            }
                                        })
                                        .or_insert(perp);
                                }
                            }
                        }
                    }
                }
                for (&j_idx, &perp) in &best_j {
                    acc.entry(j_idx)
                        .and_modify(|e| {
                            e.0 += slen;
                            e.1 += perp * slen;
                        })
                        .or_insert((slen, perp * slen));
                }
            }

            let mut out = Vec::new();
            for (j_idx, (ov_m, perp_sum)) in acc {
                if ov_m >= 14.0 {
                    let avg_p = perp_sum / ov_m.max(1e-6);
                    out.push((orig_i, input.active_ids[j_idx], ov_m, avg_p));
                }
            }
            out
        })
        .collect();

    // ------------------------------------------------------------------
    // 2c. Collinear endpoint pairs + Side-flip facing pairs
    // ------------------------------------------------------------------
    let collinear_pairs: Vec<(usize, u8, usize, u8, f64, f64)> = (0..n)
        .into_par_iter()
        .flat_map_iter(|idx| {
            let mut out = Vec::new();
            if input.lens[idx] < 2.0 {
                return out;
            }
            let orig_i = input.active_ids[idx];
            let eps = [
                (0u8, input.starts[idx], input.t_starts[idx]),
                (1u8, input.ends[idx], input.t_ends[idx]),
            ];
            for (ef, (lon_a, lat_a), (ta_x, ta_y)) in eps {
                if ta_x == 0.0 && ta_y == 0.0 {
                    continue;
                }
                let sx = scale_x(lat_a);
                let cx = (lon_a * ep_inv).floor() as i32;
                let cy = (lat_a * ep_inv).floor() as i32;
                for dcx in -1..=1 {
                    for dcy in -1..=1 {
                        if let Some(bucket) = ep_grid.get(&(cx + dcx, cy + dcy)) {
                            for &(px, py, j_idx, jef) in bucket {
                                let orig_j = input.active_ids[j_idx];
                                if orig_j <= orig_i || input.lens[j_idx] < 2.0 {
                                    continue;
                                }
                                let d = ((px - lon_a) * sx).hypot((py - lat_a) * 110540.0);
                                if d > 6.0 {
                                    continue;
                                }
                                let (tb_x, tb_y) = if jef == 0 {
                                    input.t_starts[j_idx]
                                } else {
                                    input.t_ends[j_idx]
                                };
                                let dot = ta_x * tb_x + ta_y * tb_y;
                                if dot <= -0.70 {
                                    out.push((orig_i, ef, orig_j, jef, dot, d));
                                }
                            }
                        }
                    }
                }
            }
            out
        })
        .collect();

    let sf_inv = 1.0 / 0.0005;
    let mut sf_grid: FxHashMap<(i32, i32), Vec<(f64, f64, f64, f64, usize, u8)>> =
        FxHashMap::default();
    for idx in 0..n {
        for (ef, (lon, lat), (tx, ty)) in [
            (0u8, input.starts[idx], input.t_starts[idx]),
            (1u8, input.ends[idx], input.t_ends[idx]),
        ] {
            if tx == 0.0 && ty == 0.0 {
                continue;
            }
            sf_grid
                .entry(((lon * sf_inv).floor() as i32, (lat * sf_inv).floor() as i32))
                .or_default()
                .push((lon, lat, tx, ty, idx, ef));
        }
    }

    let side_flip_pairs: Vec<(usize, u8, usize, u8, f64, f64)> = (0..n)
        .into_par_iter()
        .flat_map_iter(|idx| {
            let mut out = Vec::new();
            let orig_i = input.active_ids[idx];
            let zi = z15_comp_by_idx[idx];
            for (ef, (lon_a, lat_a), (ta_x, ta_y)) in [
                (0u8, input.starts[idx], input.t_starts[idx]),
                (1u8, input.ends[idx], input.t_ends[idx]),
            ] {
                if ta_x == 0.0 && ta_y == 0.0 {
                    continue;
                }
                let sx = scale_x(lat_a);
                let cx = (lon_a * sf_inv).floor() as i32;
                let cy = (lat_a * sf_inv).floor() as i32;
                for dcx in -1..=1 {
                    for dcy in -1..=1 {
                        if let Some(bucket) = sf_grid.get(&(cx + dcx, cy + dcy)) {
                            for &(lon_b, lat_b, tb_x, tb_y, j_idx, jef) in bucket {
                                let orig_j = input.active_ids[j_idx];
                                if orig_j <= orig_i || z15_comp_by_idx[j_idx] != zi {
                                    continue;
                                }
                                if (ta_x * tb_x + ta_y * tb_y) > -0.78 {
                                    continue;
                                }
                                let dx = (lon_b - lon_a) * sx;
                                let dy = (lat_b - lat_a) * 110540.0;
                                let along = dx * ta_x + dy * ta_y;
                                let lat_shift = (dx * (-ta_y) + dy * ta_x).abs();
                                if (-20.0..=35.0).contains(&along)
                                    && (8.0..=40.0).contains(&lat_shift)
                                {
                                    out.push((orig_i, ef, orig_j, jef, lat_shift, along));
                                }
                            }
                        }
                    }
                }
            }
            out
        })
        .collect();

    let z15_comp_pairs: Vec<(usize, usize)> = z15_comp.into_iter().collect();

    MinzoomSpatialOutput {
        touch6_edges,
        touch10_edges,
        feat_touch15_edges,
        end_touch6,
        end_touch10,
        end_undershoot15,
        parallel_pairs,
        collinear_pairs,
        side_flip_pairs,
        z15_comp_pairs,
    }
}
