//! Full dense-index Rust solver for `backend/minzoom_optimizer.py`.
//!
//! Uses `minzoom_accel::build_minzoom_spatial_graphs` for parallel static spatial graph
//! construction (0.4s) and runs the exact deterministic iterative energy-minimizing
//! convergence loop (Move Families A–F) over dense `0..n` vectors in Rust (~1-2s vs ~90-120s
//! in pure Python).

use crate::minzoom_accel::{build_minzoom_spatial_graphs, MinzoomSpatialInput};
use rustc_hash::{FxHashMap, FxHashSet};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};

const W_FEAT_SPLIT: f64 = 140.0;
const W_COMP_SPLIT: f64 = 36.0;
const W_PARALLEL: f64 = 58.0;
const W_SIDE_FLIP: f64 = 28.0;
const W_TJ_UNDERSHOOT: f64 = 18.0;
const W_ISLAND: f64 = 26.0;
const W_WHISKER: f64 = 15.0;
const W_FLICKER: f64 = 105.0;
const W_COVERAGE_PER_M: f64 = 0.012;
const W_FEAT_COV_PER_M: f64 = 0.08;

const NONE_CID: usize = usize::MAX;

#[inline]
fn scale_x(lat: f64) -> f64 {
    111320.0 * lat.to_radians().cos()
}

fn subdivide_pts_20m(coords: &[(f64, f64)]) -> Vec<(f64, f64)> {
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
        let steps = ((ln / 20.0).ceil() as usize).max(1);
        for k in 0..steps {
            let t = (k as f64 + 0.5) / (steps as f64);
            out.push((lon1 + (lon2 - lon1) * t, lat1 + (lat2 - lat1) * t));
        }
    }
    out
}

struct UnionFind {
    parent: Vec<usize>,
}

impl UnionFind {
    fn new(n: usize) -> Self {
        Self {
            parent: (0..n).collect(),
        }
    }
    fn find(&mut self, mut x: usize) -> usize {
        while self.parent[x] != x {
            self.parent[x] = self.parent[self.parent[x]];
            x = self.parent[x];
        }
        x
    }
    fn union(&mut self, a: usize, b: usize) -> bool {
        let ra = self.find(a);
        let rb = self.find(b);
        if ra == rb {
            return false;
        }
        if ra < rb {
            self.parent[rb] = ra;
        } else {
            self.parent[ra] = rb;
        }
        true
    }
}

#[derive(Clone)]
struct HeapItem {
    cur_ln: f64,
    hops: u8,
    path: Vec<usize>,
}

impl PartialEq for HeapItem {
    fn eq(&self, other: &Self) -> bool {
        self.cur_ln == other.cur_ln && self.hops == other.hops && self.path == other.path
    }
}
impl Eq for HeapItem {}
impl PartialOrd for HeapItem {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for HeapItem {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .cur_ln
            .total_cmp(&self.cur_ln)
            .then_with(|| other.hops.cmp(&self.hops))
            .then_with(|| other.path.cmp(&self.path))
    }
}

pub struct MinzoomOptimizeInput {
    pub active_ids: Vec<usize>,
    pub coords: Vec<Vec<(f64, f64)>>,
    pub lens: Vec<f64>,
    pub starts: Vec<(f64, f64)>,
    pub ends: Vec<(f64, f64)>,
    pub t_starts: Vec<(f64, f64)>,
    pub t_ends: Vec<(f64, f64)>,
    pub feat_slugs: Vec<String>,
    pub style_keys: Vec<u32>,
    pub tiers: Vec<i32>,
    pub fac_ranks: Vec<i32>,
    pub mz: Vec<i32>,
    pub orig_z: Vec<i32>,
    pub floor_z: i32,
    pub ceil_z: i32,
    pub max_rounds: usize,
}

#[derive(Default)]
struct CompState {
    comp_map: Vec<usize>,          // dense 0..n -> cid or NONE_CID
    comp_members: FxHashMap<usize, Vec<usize>>,
    next_cid: usize,
    dirty: bool,
}

struct Solver {
    n: usize,
    active_orig_ids: Vec<usize>,
    coords: Vec<Vec<(f64, f64)>>,
    lens: Vec<f64>,
    starts: Vec<(f64, f64)>,
    ends: Vec<(f64, f64)>,
    t_starts: Vec<(f64, f64)>,
    t_ends: Vec<(f64, f64)>,
    feat_slug_id: Vec<i32>, // -1 if empty, else 0..num_slugs
    feat_by_slug: Vec<Vec<usize>>,
    feat_z15_comp: Vec<FxHashMap<usize, usize>>,
    style_keys: Vec<u32>,
    tiers: Vec<i32>,
    fac_ranks: Vec<i32>,
    mz: Vec<i32>,
    orig_z: Vec<i32>,
    floor_z: i32,
    ceil_z: i32,
    target_zooms: Vec<i32>,

    touch10_list: Vec<Vec<usize>>,
    feat_touch15_list: Vec<Vec<usize>>,
    end_touch6: Vec<[Vec<(usize, f64, bool)>; 2]>,
    end_touch10: Vec<[Vec<(usize, f64, bool, f64, f64)>; 2]>,
    end_undershoot15: Vec<[Vec<(usize, f64, f64, f64)>; 2]>,
    parallel_adj: Vec<Vec<(usize, f64, f64)>>,
    collinear_ep: Vec<[Vec<(f64, f64, usize, u8)>; 2]>,
    side_flip_adj: Vec<[Vec<(usize, u8, f64, f64)>; 2]>,

    z15_comp: Vec<usize>,
    z15_comp_len: Vec<f64>,
    orig_comp_by_z: Vec<Vec<usize>>,     // indexed by z_idx
    orig_comp_len_by_z: Vec<Vec<f64>>,   // indexed by z_idx
    comps_by_z: Vec<CompState>,          // indexed by z_idx

    stats: HashMap<String, i64>,
}

impl Solver {
    #[inline]
    fn clamp(&self, z: i32) -> i32 {
        z.clamp(self.floor_z, self.ceil_z)
    }

    #[inline]
    fn has_feat(&self, i: usize) -> bool {
        self.feat_slug_id[i] >= 0
    }

    #[inline]
    fn priority_cmp(&self, a: usize, b: usize) -> Ordering {
        let fa = if self.feat_slug_id[a] >= 0 { 0u8 } else { 1u8 };
        let fb = if self.feat_slug_id[b] >= 0 { 0u8 } else { 1u8 };
        fa.cmp(&fb)
            .then_with(|| self.tiers[a].cmp(&self.tiers[b]))
            .then_with(|| self.fac_ranks[a].cmp(&self.fac_ranks[b]))
            .then_with(|| self.lens[b].total_cmp(&self.lens[a]))
            .then_with(|| self.active_orig_ids[a].cmp(&self.active_orig_ids[b]))
    }

    fn build_components_subset(
        n: usize,
        active_nodes: &[usize],
        adj: &[Vec<usize>],
    ) -> (Vec<usize>, Vec<Vec<usize>>) {
        let mut in_subset = vec![false; n];
        for &u in active_nodes {
            in_subset[u] = true;
        }
        let mut node_to_cid = vec![NONE_CID; n];
        let mut members_by_cid: Vec<Vec<usize>> = Vec::new();
        let mut stack = Vec::new();
        for &start in active_nodes {
            if node_to_cid[start] != NONE_CID {
                continue;
            }
            let cid = members_by_cid.len();
            let mut comp = Vec::new();
            node_to_cid[start] = cid;
            stack.push(start);
            while let Some(cur) = stack.pop() {
                comp.push(cur);
                for &nb in &adj[cur] {
                    if in_subset[nb] && node_to_cid[nb] == NONE_CID {
                        node_to_cid[nb] = cid;
                        stack.push(nb);
                    }
                }
            }
            members_by_cid.push(comp);
        }
        (node_to_cid, members_by_cid)
    }

    fn build_components_sparse(
        nodes: &[usize],
        adj: &[Vec<usize>],
    ) -> (FxHashMap<usize, usize>, Vec<Vec<usize>>) {
        let active_set: FxHashSet<usize> = nodes.iter().copied().collect();
        let mut node_to_cid: FxHashMap<usize, usize> =
            FxHashMap::with_capacity_and_hasher(nodes.len(), Default::default());
        let mut members_by_cid: Vec<Vec<usize>> = Vec::new();
        let mut stack = Vec::new();
        for &start in nodes {
            if node_to_cid.contains_key(&start) {
                continue;
            }
            let cid = members_by_cid.len();
            let mut comp = Vec::new();
            node_to_cid.insert(start, cid);
            stack.push(start);
            while let Some(cur) = stack.pop() {
                comp.push(cur);
                for &nb in &adj[cur] {
                    if active_set.contains(&nb) && !node_to_cid.contains_key(&nb) {
                        node_to_cid.insert(nb, cid);
                        stack.push(nb);
                    }
                }
            }
            members_by_cid.push(comp);
        }
        (node_to_cid, members_by_cid)
    }

    fn rebuild_zoom_comps(&mut self, z_idx: usize) {
        let z = self.target_zooms[z_idx];
        let mut node_to_cid = vec![NONE_CID; self.n];
        let mut comp_members: FxHashMap<usize, Vec<usize>> = FxHashMap::default();
        let mut cid = 0usize;
        let mut stack = Vec::new();
        for start in 0..self.n {
            if self.mz[start] > z || node_to_cid[start] != NONE_CID {
                continue;
            }
            let mut comp = Vec::new();
            node_to_cid[start] = cid;
            stack.push(start);
            while let Some(cur) = stack.pop() {
                comp.push(cur);
                for &nb in &self.touch10_list[cur] {
                    if self.mz[nb] <= z && node_to_cid[nb] == NONE_CID {
                        node_to_cid[nb] = cid;
                        stack.push(nb);
                    }
                }
            }
            comp_members.insert(cid, comp);
            cid += 1;
        }
        self.comps_by_z[z_idx] = CompState {
            comp_map: node_to_cid,
            comp_members,
            next_cid: cid,
            dirty: false,
        };
    }

    fn ensure_fresh_comps_all(&mut self) {
        for z_idx in 0..self.target_zooms.len() {
            if self.comps_by_z[z_idx].dirty {
                self.rebuild_zoom_comps(z_idx);
            }
        }
    }

    fn ensure_fresh_comps_one(&mut self, z_idx: usize) {
        if self.comps_by_z[z_idx].dirty {
            self.rebuild_zoom_comps(z_idx);
        }
    }

    #[inline]
    fn is_dangling_end(&self, i: usize, ef: usize, z: i32) -> bool {
        for &(nb, _d, _tj, _tx, _ty) in &self.end_touch10[i][ef] {
            if self.mz[nb] <= z {
                return false;
            }
        }
        true
    }

    #[inline]
    fn has_vis_touch_at_end(&self, i: usize, ef: usize, z: i32, max_d: f64) -> bool {
        for &(nb, d, _tj, _tx, _ty) in &self.end_touch10[i][ef] {
            if self.mz[nb] <= z && d <= max_d {
                return true;
            }
        }
        false
    }

    #[inline]
    fn has_deferred_cont_at_end(&self, i: usize, ef: usize, z: i32) -> bool {
        for &(nb, _d, _tj) in &self.end_touch6[i][ef] {
            if self.mz[nb] > z {
                return true;
            }
        }
        false
    }

    #[inline]
    fn has_gen_deferred_cont_at_end(&self, i: usize, ef: usize, z: i32) -> bool {
        for &(nb, _d, _tj) in &self.end_touch6[i][ef] {
            if self.mz[nb] > z && self.orig_z[nb] <= z {
                return true;
            }
        }
        false
    }

    #[inline]
    fn endpoint_is_tj_undershoot(&self, i: usize, ef: usize, z: i32) -> bool {
        if !self.is_dangling_end(i, ef, z) || !self.has_deferred_cont_at_end(i, ef, z) {
            return false;
        }
        let (tx, ty) = if ef == 0 {
            self.t_starts[i]
        } else {
            self.t_ends[i]
        };
        for &(nb, _d, ntx, nty) in &self.end_undershoot15[i][ef] {
            if self.mz[nb] <= z && (tx * ntx + ty * nty).abs() < 0.85 {
                return true;
            }
        }
        false
    }

    #[inline]
    fn is_whisker(&self, i: usize, z: i32) -> bool {
        if self.mz[i] > z || self.has_feat(i) || self.lens[i] >= 35.0 || self.lens[i] < 2.0 {
            return false;
        }
        let vis0 = self.has_vis_touch_at_end(i, 0, z, 10.0);
        let vis1 = self.has_vis_touch_at_end(i, 1, z, 10.0);
        if vis0 == vis1 {
            return false;
        }
        let free_ef = if vis0 { 1 } else { 0 };
        let att_ef = if vis0 { 0 } else { 1 };
        let att_long = self.end_touch10[i][att_ef]
            .iter()
            .any(|&(nb, d, _tj, _tx, _ty)| self.mz[nb] <= z && d <= 6.0 && self.lens[nb] > 50.0);
        att_long && self.has_deferred_cont_at_end(i, free_ef, z)
    }

    fn find_flicker_windows_in(&self, nodes: &FxHashSet<usize>) -> Vec<Vec<usize>> {
        if nodes.len() < 3 {
            return Vec::new();
        }
        let mut links: FxHashMap<(usize, u8), (usize, u8)> = FxHashMap::default();
        for &i in nodes {
            for ef in 0..2u8 {
                for &(_dot, _d, nb, nef) in &self.collinear_ep[i][ef as usize] {
                    if nodes.contains(&nb) {
                        links.insert((i, ef), (nb, nef));
                        break;
                    }
                }
            }
        }
        let mut mutual: FxHashMap<(usize, u8), (usize, u8)> = FxHashMap::default();
        for (&k, &v) in &links {
            if links.get(&v) == Some(&k) {
                mutual.insert(k, v);
            }
        }

        let mut visited: FxHashSet<usize> = FxHashSet::default();
        let mut windows: Vec<Vec<usize>> = Vec::new();
        let mut sorted_nodes: Vec<usize> = nodes.iter().copied().collect();
        sorted_nodes.sort_unstable();

        for start_i in sorted_nodes {
            if visited.contains(&start_i) {
                continue;
            }
            let mut cur = start_i;
            let mut enter_ef = 0u8;
            let mut walk_seen: FxHashSet<usize> = FxHashSet::default();
            walk_seen.insert(cur);
            let mut steps = 0;
            while steps < 120 {
                let Some(&(nxt, nef)) = mutual.get(&(cur, enter_ef)) else {
                    break;
                };
                if !walk_seen.insert(nxt) {
                    break;
                }
                cur = nxt;
                enter_ef = 1 - nef;
                steps += 1;
            }
            let mut chain = vec![cur];
            visited.insert(cur);
            let mut exit_ef = 1 - enter_ef;
            steps = 0;
            while steps < 120 {
                let Some(&(nxt, nef)) = mutual.get(&(cur, exit_ef)) else {
                    break;
                };
                if !visited.insert(nxt) {
                    break;
                }
                chain.push(nxt);
                cur = nxt;
                exit_ef = 1 - nef;
                steps += 1;
            }
            if chain.len() < 3 {
                continue;
            }
            let mut runs: Vec<(u32, f64, Vec<usize>)> = Vec::new();
            for seg_idx in chain {
                let sk = self.style_keys[seg_idx];
                let ln = self.lens[seg_idx];
                if let Some(last) = runs.last_mut() {
                    if last.0 == sk {
                        last.1 += ln;
                        last.2.push(seg_idx);
                        continue;
                    }
                }
                runs.push((sk, ln, vec![seg_idx]));
            }
            if runs.len() < 3 {
                continue;
            }
            let mut ri = 0;
            while ri + 3 <= runs.len() {
                let is_aba = runs[ri].0 == runs[ri + 2].0 && runs[ri + 1].1 < 250.0;
                let is_rapid_4 = if ri + 4 <= runs.len() && (runs[ri + 1].1 + runs[ri + 2].1) < 350.0 {
                    let s0 = runs[ri].0;
                    runs[ri + 1].0 != s0 || runs[ri + 2].0 != s0 || runs[ri + 3].0 != s0
                } else {
                    false
                };
                if is_aba || is_rapid_4 {
                    let mut end_ri = runs.len().min(ri + if is_rapid_4 { 4 } else { 3 });
                    while end_ri < runs.len() && runs[end_ri - 1].1 < 220.0 && end_ri - ri < 8 {
                        end_ri += 1;
                    }
                    let mut segs = Vec::new();
                    for r in &runs[ri..end_ri] {
                        segs.extend_from_slice(&r.2);
                    }
                    windows.push(segs);
                    ri = end_ri;
                } else {
                    ri += 1;
                }
            }
        }
        windows
    }

    fn local_flicker_window_count(&self, seed_nodes: &[usize], z: i32) -> usize {
        let mut chain_nodes: FxHashSet<usize> = FxHashSet::default();
        let mut seen_d: FxHashMap<usize, u8> = FxHashMap::default();
        let mut bfs: Vec<usize> = Vec::new();

        for &i in seed_nodes {
            if self.mz[i] <= z && self.lens[i] >= 2.0 && !seen_d.contains_key(&i) {
                seen_d.insert(i, 0);
                chain_nodes.insert(i);
                bfs.push(i);
            }
            for ef in 0..2usize {
                for &(_dot, _d, j, _jef) in &self.collinear_ep[i][ef] {
                    if self.mz[j] <= z && !seen_d.contains_key(&j) {
                        seen_d.insert(j, 0);
                        chain_nodes.insert(j);
                        bfs.push(j);
                    }
                }
            }
        }
        let mut head = 0;
        while head < bfs.len() {
            let cur = bfs[head];
            head += 1;
            let cd = seen_d[&cur];
            if cd >= 8 {
                continue;
            }
            for ef in 0..2usize {
                for &(_dot, _d, nb, _nef) in &self.collinear_ep[cur][ef] {
                    if self.mz[nb] <= z && !seen_d.contains_key(&nb) {
                        seen_d.insert(nb, cd + 1);
                        chain_nodes.insert(nb);
                        bfs.push(nb);
                    }
                }
            }
        }
        self.find_flicker_windows_in(&chain_nodes).len()
    }

    fn parallel_overlap_against_vis(&self, i: usize, z: i32, ignore: Option<usize>) -> f64 {
        if z > 13 {
            return 0.0;
        }
        let mut max_ov = 0.0_f64;
        let mut tot_ov = 0.0_f64;
        for &(nb, ov_m, _perp) in &self.parallel_adj[i] {
            if ignore == Some(nb) {
                continue;
            }
            if self.mz[nb] <= z {
                if ov_m > max_ov {
                    max_ov = ov_m;
                }
                tot_ov += ov_m;
            }
        }
        max_ov.max(tot_ov.min(self.lens[i]))
    }

    fn count_parallel_pairs_in(&self, nodes: &FxHashSet<usize>, z: i32) -> usize {
        if z > 13 {
            return 0;
        }
        let mut seen: FxHashSet<(usize, usize)> = FxHashSet::default();
        let mut cnt = 0;
        for &i in nodes {
            if self.mz[i] > z {
                continue;
            }
            for &(nb, ov_m, _perp) in &self.parallel_adj[i] {
                if self.mz[nb] <= z && ov_m >= 40.0 {
                    let key = if i < nb { (i, nb) } else { (nb, i) };
                    if seen.insert(key) {
                        cnt += 1;
                    }
                }
            }
        }
        cnt
    }

    #[inline]
    fn defer_cost(&self, i: usize, cur_z: i32) -> f64 {
        if cur_z <= self.orig_z[i] {
            return 0.0;
        }
        let scale = if self.has_feat(i) {
            W_FEAT_COV_PER_M
        } else {
            W_COVERAGE_PER_M * if self.tiers[i] <= 2 { 1.5 } else { 0.7 }
        };
        let lost_zooms = self
            .target_zooms
            .iter()
            .filter(|&&z| self.orig_z[i] <= z && z < cur_z)
            .count()
            .max(1);
        scale * self.lens[i] * (lost_zooms as f64)
    }

    fn count_feat_splits_for_slug(&self, slug_id: usize, z: i32) -> usize {
        let vis_s: Vec<usize> = self.feat_by_slug[slug_id]
            .iter()
            .copied()
            .filter(|&m| self.mz[m] <= z)
            .collect();
        if vis_s.len() < 2 {
            return 0;
        }
        let (_, s_c2m) = Self::build_components_sparse(&vis_s, &self.feat_touch15_list);
        let fz15 = &self.feat_z15_comp[slug_id];
        let mut z15_s_map: FxHashMap<usize, FxHashSet<usize>> = FxHashMap::default();
        for (scid, ms) in s_c2m.iter().enumerate() {
            for &m in ms {
                if let Some(&fz) = fz15.get(&m) {
                    z15_s_map.entry(fz).or_default().insert(scid);
                }
            }
        }
        z15_s_map
            .values()
            .map(|scids| scids.len().saturating_sub(1))
            .sum()
    }

    fn local_connectivity_metrics(&self, seed_nodes: &[usize], z_idx: usize) -> (usize, usize, usize) {
        let z = self.target_zooms[z_idx];
        let cs = &self.comps_by_z[z_idx];

        let mut affected_z15_cids: FxHashSet<usize> = FxHashSet::default();
        let mut visited_cids: FxHashSet<usize> = FxHashSet::default();
        let mut local_vis: FxHashSet<usize> = FxHashSet::default();

        for &i in seed_nodes {
            affected_z15_cids.insert(self.z15_comp[i]);
            if cs.comp_map[i] != NONE_CID {
                visited_cids.insert(cs.comp_map[i]);
            }
            for &nb in &self.touch10_list[i] {
                if cs.comp_map[nb] != NONE_CID {
                    visited_cids.insert(cs.comp_map[nb]);
                }
            }
            if self.mz[i] <= z {
                local_vis.insert(i);
            }
        }

        let mega = visited_cids
            .iter()
            .any(|c| cs.comp_members.get(c).map(|v| v.len()).unwrap_or(0) > 180);
        if !mega {
            for c in &visited_cids {
                if let Some(ms) = cs.comp_members.get(c) {
                    for &m in ms {
                        if self.mz[m] <= z {
                            local_vis.insert(m);
                        }
                    }
                }
            }
        } else {
            let mut q: Vec<(usize, u8)> = Vec::new();
            let mut seen: FxHashSet<usize> = FxHashSet::default();
            for &i in seed_nodes {
                if self.mz[i] <= z && seen.insert(i) {
                    q.push((i, 0));
                }
                for &nb in &self.touch10_list[i] {
                    if self.mz[nb] <= z && seen.insert(nb) {
                        q.push((nb, 0));
                    }
                }
            }
            let mut head = 0;
            while head < q.len() {
                let (cur, d) = q[head];
                head += 1;
                if d >= 40 {
                    continue;
                }
                for &nb in &self.touch10_list[cur] {
                    if self.mz[nb] <= z && seen.insert(nb) {
                        q.push((nb, d + 1));
                    }
                }
            }
            local_vis = seen;
        }

        if local_vis.is_empty() {
            return (0, 0, 0);
        }

        let local_vec: Vec<usize> = local_vis.into_iter().collect();
        let (_, sub_c2m) = Self::build_components_sparse(&local_vec, &self.touch10_list);

        let mut z15_to_sub_cids: FxHashMap<usize, FxHashSet<usize>> = FxHashMap::default();
        let mut islands = 0usize;
        let orig_comp_z = &self.orig_comp_by_z[z_idx];
        let orig_comp_len_z = &self.orig_comp_len_by_z[z_idx];

        for (scid, members) in sub_c2m.iter().enumerate() {
            let mut tot_ln = 0.0;
            let mut has_feat = false;
            for &m in members {
                tot_ln += self.lens[m];
                if self.has_feat(m) {
                    has_feat = true;
                }
                let zc = self.z15_comp[m];
                if affected_z15_cids.contains(&zc) {
                    z15_to_sub_cids.entry(zc).or_default().insert(scid);
                }
            }
            if z <= 13 && !has_feat && tot_ln < 395.0 {
                let mut p_orig = 0.0_f64;
                let mut p_z15 = 0.0_f64;
                for &m in members {
                    let oc = orig_comp_z[m];
                    if oc != NONE_CID {
                        p_orig = p_orig.max(orig_comp_len_z[oc]);
                    }
                    p_z15 = p_z15.max(self.z15_comp_len[self.z15_comp[m]]);
                }
                let gen_frag = (p_orig >= 420.0 && p_orig > tot_ln * 1.25)
                    || (p_z15 >= 420.0
                        && p_z15 > tot_ln * 1.25
                        && members.iter().any(|&m| {
                            self.has_gen_deferred_cont_at_end(m, 0, z)
                                || self.has_gen_deferred_cont_at_end(m, 1, z)
                        }));
                if gen_frag {
                    islands += 1;
                }
            }
        }

        let split_excess: usize = z15_to_sub_cids
            .values()
            .map(|scids| scids.len().saturating_sub(1))
            .sum();

        let mut affected_slugs: FxHashSet<usize> = FxHashSet::default();
        for &i in seed_nodes {
            if self.feat_slug_id[i] >= 0 {
                affected_slugs.insert(self.feat_slug_id[i] as usize);
            }
        }
        let mut feat_splits = 0usize;
        for slug_id in affected_slugs {
            feat_splits += self.count_feat_splits_for_slug(slug_id, z);
        }

        (split_excess, feat_splits, islands)
    }

    fn local_neighborhood_energy(&self, move_nodes: &[usize], z_idx: usize) -> f64 {
        let z = self.target_zooms[z_idx];
        let mut nbhd: FxHashSet<usize> = FxHashSet::default();
        for &i in move_nodes {
            nbhd.insert(i);
            for &nb in &self.touch10_list[i] {
                nbhd.insert(nb);
            }
            for &(nb, _ov, _p) in &self.parallel_adj[i] {
                nbhd.insert(nb);
            }
            for ef in 0..2usize {
                for &(j, _jef, _ls, _al) in &self.side_flip_adj[i][ef] {
                    nbhd.insert(j);
                }
            }
        }

        let (splits, feat_splits, islands) = self.local_connectivity_metrics(move_nodes, z_idx);
        let par_pairs = self.count_parallel_pairs_in(&nbhd, z);

        let mut tj_cnt = 0usize;
        let mut whisker_cnt = 0usize;
        let mut sf_pairs: FxHashSet<(usize, usize)> = FxHashSet::default();
        for &i in &nbhd {
            if self.mz[i] > z {
                continue;
            }
            if self.is_whisker(i, z) {
                whisker_cnt += 1;
            }
            for ef in 0..2usize {
                if self.endpoint_is_tj_undershoot(i, ef, z) {
                    tj_cnt += 1;
                }
                if self.is_dangling_end(i, ef, z) {
                    for &(j, jef, _ls, _al) in &self.side_flip_adj[i][ef] {
                        if self.mz[j] <= z && self.is_dangling_end(j, jef as usize, z) {
                            let pk = if i < j { (i, j) } else { (j, i) };
                            sf_pairs.insert(pk);
                        }
                    }
                }
            }
        }

        let flicker_cnt = self.local_flicker_window_count(move_nodes, z);

        W_FEAT_SPLIT * (feat_splits as f64)
            + W_COMP_SPLIT * (splits as f64)
            + W_PARALLEL * (par_pairs as f64)
            + W_ISLAND * (islands as f64)
            + W_SIDE_FLIP * (sf_pairs.len() as f64)
            + W_TJ_UNDERSHOOT * (tj_cnt as f64)
            + W_WHISKER * (whisker_cnt as f64)
            + W_FLICKER * (flicker_cnt as f64)
    }

    fn eval_fresh(&mut self, proposal: &[(usize, i32)]) -> f64 {
        self.ensure_fresh_comps_all();
        let old_vals: Vec<(usize, i32)> = proposal.iter().map(|&(i, _)| (i, self.mz[i])).collect();

        let mut affected_z_idxs: Vec<usize> = Vec::new();
        for (z_idx, &z) in self.target_zooms.iter().enumerate() {
            if proposal
                .iter()
                .zip(old_vals.iter())
                .any(|(&(_, nz), &(_, oz))| (oz <= z) != (nz <= z))
            {
                affected_z_idxs.push(z_idx);
            }
        }
        if affected_z_idxs.is_empty() {
            return 0.0;
        }

        let move_nodes: Vec<usize> = proposal.iter().map(|&(i, _)| i).collect();
        let mut e_before: f64 = old_vals.iter().map(|&(i, oz)| self.defer_cost(i, oz)).sum();
        for &z_idx in &affected_z_idxs {
            e_before += self.local_neighborhood_energy(&move_nodes, z_idx);
        }

        for &(i, nz) in proposal {
            self.mz[i] = nz;
        }

        let mut e_after: f64 = proposal.iter().map(|&(i, nz)| self.defer_cost(i, nz)).sum();
        for &z_idx in &affected_z_idxs {
            e_after += self.local_neighborhood_energy(&move_nodes, z_idx);
        }

        for &(i, oz) in &old_vals {
            self.mz[i] = oz;
        }

        e_after - e_before
    }

    fn patch_comps_after_commit(&mut self, proposal: &[(usize, i32)], old_vals: &[(usize, i32)]) {
        for z_idx in 0..self.target_zooms.len() {
            if self.comps_by_z[z_idx].dirty {
                continue;
            }
            let cz = self.target_zooms[z_idx];
            let mut promoted_cz = Vec::new();
            let mut deferred_cz = Vec::new();
            for (&(k, nz), &(_, oz)) in proposal.iter().zip(old_vals.iter()) {
                if oz > cz && cz >= nz {
                    promoted_cz.push(k);
                } else if oz <= cz && cz < nz {
                    deferred_cz.push(k);
                }
            }
            if promoted_cz.is_empty() && deferred_cz.is_empty() {
                continue;
            }

            if !promoted_cz.is_empty() && deferred_cz.is_empty() {
                let cs = &mut self.comps_by_z[z_idx];
                for &p in &promoted_cz {
                    let mut touched_cids: FxHashSet<usize> = FxHashSet::default();
                    for &nb in &self.touch10_list[p] {
                        let c = cs.comp_map[nb];
                        if c != NONE_CID {
                            touched_cids.insert(c);
                        }
                    }
                    if touched_cids.is_empty() {
                        let ncid = cs.next_cid;
                        cs.next_cid += 1;
                        cs.comp_map[p] = ncid;
                        cs.comp_members.insert(ncid, vec![p]);
                    } else {
                        let base_c = *touched_cids
                            .iter()
                            .max_by_key(|&&c| cs.comp_members.get(&c).map(|v| v.len()).unwrap_or(0))
                            .unwrap();
                        cs.comp_map[p] = base_c;
                        cs.comp_members.entry(base_c).or_default().push(p);
                        for oc in touched_cids {
                            if oc != base_c {
                                if let Some(oms) = cs.comp_members.remove(&oc) {
                                    for &m in &oms {
                                        cs.comp_map[m] = base_c;
                                    }
                                    cs.comp_members.entry(base_c).or_default().extend(oms);
                                }
                            }
                        }
                    }
                }
            } else {
                let cs = &mut self.comps_by_z[z_idx];
                let mut touched_cids: FxHashSet<usize> = FxHashSet::default();
                for &k in promoted_cz.iter().chain(deferred_cz.iter()) {
                    if cs.comp_map[k] != NONE_CID {
                        touched_cids.insert(cs.comp_map[k]);
                    }
                    for &nb in &self.touch10_list[k] {
                        if cs.comp_map[nb] != NONE_CID {
                            touched_cids.insert(cs.comp_map[nb]);
                        }
                    }
                }
                let tot_sz: usize = touched_cids
                    .iter()
                    .map(|c| cs.comp_members.get(c).map(|v| v.len()).unwrap_or(0))
                    .sum();
                if tot_sz > 250 {
                    cs.dirty = true;
                } else {
                    let mut local_nodes: FxHashSet<usize> = FxHashSet::default();
                    for c in touched_cids {
                        if let Some(ms) = cs.comp_members.remove(&c) {
                            for m in ms {
                                cs.comp_map[m] = NONE_CID;
                                if self.mz[m] <= cz {
                                    local_nodes.insert(m);
                                }
                            }
                        }
                    }
                    for &p in &promoted_cz {
                        if cs.comp_map[p] == NONE_CID && self.mz[p] <= cz {
                            local_nodes.insert(p);
                        }
                    }
                    if !local_nodes.is_empty() {
                        let lv: Vec<usize> = local_nodes.into_iter().collect();
                        let (_, sub_cmem) = Self::build_components_sparse(&lv, &self.touch10_list);
                        for ms in sub_cmem {
                            let ncid = cs.next_cid;
                            cs.next_cid += 1;
                            for &m in &ms {
                                cs.comp_map[m] = ncid;
                            }
                            cs.comp_members.insert(ncid, ms);
                        }
                    }
                }
            }
        }
    }

    fn commit(&mut self, proposal: &[(usize, i32)], stat_key: &str, round_moves: &mut usize) {
        let old_vals: Vec<(usize, i32)> = proposal.iter().map(|&(k, _)| (k, self.mz[k])).collect();
        let applied: Vec<(usize, i32)> = proposal
            .iter()
            .map(|&(k, nz)| {
                let v = self.orig_z[k].max(nz);
                self.mz[k] = v;
                (k, v)
            })
            .collect();
        self.patch_comps_after_commit(&applied, &old_vals);
        *self.stats.entry(stat_key.to_string()).or_insert(0) += 1;
        *round_moves += 1;
    }

    fn creates_barber_pole_flicker(&mut self, d_idx: usize, z: i32) -> bool {
        if self.has_feat(d_idx) || self.lens[d_idx] >= 360.0 {
            return false;
        }
        let before_fw = self.local_flicker_window_count(&[d_idx], z);
        let old_z = self.mz[d_idx];
        self.mz[d_idx] = old_z.min(z);
        let after_fw = self.local_flicker_window_count(&[d_idx], z);
        self.mz[d_idx] = old_z;
        after_fw > before_fw
    }

    fn build_large_spine_grid(&self, z_idx: usize) -> (f64, FxHashMap<(i32, i32), Vec<(f64, f64)>>) {
        let inv = 1.0 / 0.0004;
        let mut grid: FxHashMap<(i32, i32), Vec<(f64, f64)>> = FxHashMap::default();
        for members in self.comps_by_z[z_idx].comp_members.values() {
            let tot: f64 = members.iter().map(|&m| self.lens[m]).sum();
            if tot >= 400.0 {
                for &m in members {
                    for (mlon, mlat) in subdivide_pts_20m(&self.coords[m]) {
                        grid.entry(((mlon * inv).floor() as i32, (mlat * inv).floor() as i32))
                            .or_default()
                            .push((mlon, mlat));
                    }
                }
            }
        }
        (inv, grid)
    }

    fn near_large_spine(
        &self,
        i: usize,
        inv: f64,
        grid: &FxHashMap<(i32, i32), Vec<(f64, f64)>>,
        snap_m: f64,
    ) -> bool {
        if grid.is_empty() {
            return false;
        }
        let r2 = snap_m * snap_m;
        for (lon, lat) in [self.starts[i], self.ends[i]] {
            let sx = scale_x(lat);
            let cx = (lon * inv).floor() as i32;
            let cy = (lat * inv).floor() as i32;
            for dcx in -1..=1 {
                for dcy in -1..=1 {
                    if let Some(bucket) = grid.get(&(cx + dcx, cy + dcy)) {
                        for &(px, py) in bucket {
                            let dx = (px - lon) * sx;
                            let dy = (py - lat) * 110540.0;
                            if dx * dx + dy * dy <= r2 {
                                return true;
                            }
                        }
                    }
                }
            }
        }
        false
    }

    fn run(&mut self, max_rounds: usize) {
        let target_zooms = self.target_zooms.clone();

        for round_idx in 1..=max_rounds {
            let mut round_moves = 0usize;

            for z_idx in 0..target_zooms.len() {
                self.rebuild_zoom_comps(z_idx);
            }

            // ==============================================================
            // MOVE FAMILY A: Featured-Route Continuity Repair (z12, z13, z14)
            // ==============================================================
            for &z in &target_zooms {
                let num_slugs = self.feat_by_slug.len();
                for slug_id in 0..num_slugs {
                    let all_slug_ids = self.feat_by_slug[slug_id].clone();
                    let vis_slug: Vec<usize> = all_slug_ids
                        .iter()
                        .copied()
                        .filter(|&i| self.mz[i] <= z)
                        .collect();
                    if vis_slug.len() < 2 {
                        continue;
                    }
                    let (mut s_c2id, s_c2m) =
                        Self::build_components_sparse(&vis_slug, &self.feat_touch15_list);
                    if s_c2m.len() < 2 {
                        continue;
                    }
                    let fz15 = &self.feat_z15_comp[slug_id];
                    let mut z15_groups: FxHashMap<usize, FxHashSet<usize>> = FxHashMap::default();
                    for (scid, ms) in s_c2m.iter().enumerate() {
                        for &m in ms {
                            if let Some(&fz) = fz15.get(&m) {
                                z15_groups.entry(fz).or_default().insert(scid);
                            }
                        }
                    }
                    let has_broken = z15_groups.values().any(|s| s.len() >= 2);
                    if !has_broken {
                        continue;
                    }

                    let def_slug_set: FxHashSet<usize> = all_slug_ids
                        .iter()
                        .copied()
                        .filter(|&i| self.mz[i] > z && self.orig_z[i] <= z)
                        .collect();
                    let mut def_pool = def_slug_set.clone();
                    for &vi in &vis_slug {
                        for &nb in &self.touch10_list[vi] {
                            if self.mz[nb] > z
                                && self.orig_z[nb] <= z
                                && !self.has_feat(nb)
                                && self.lens[nb] <= 60.0
                            {
                                def_pool.insert(nb);
                            }
                        }
                    }
                    if def_pool.is_empty() {
                        continue;
                    }

                    let mut def_touch_sc: Vec<(usize, Vec<usize>)> = Vec::new();
                    let mut def_touch_map: FxHashMap<usize, Vec<usize>> = FxHashMap::default();
                    let mut def_pool_sorted: Vec<usize> = def_pool.iter().copied().collect();
                    def_pool_sorted.sort_unstable();
                    for d_idx in def_pool_sorted {
                        let adj_src = if def_slug_set.contains(&d_idx) {
                            &self.feat_touch15_list[d_idx]
                        } else {
                            &self.touch10_list[d_idx]
                        };
                        let mut touched: FxHashSet<usize> = FxHashSet::default();
                        for &nb in adj_src {
                            if let Some(&sc) = s_c2id.get(&nb) {
                                touched.insert(sc);
                            }
                        }
                        if !touched.is_empty() {
                            let mut tv: Vec<usize> = touched.into_iter().collect();
                            tv.sort_unstable();
                            def_touch_map.insert(d_idx, tv.clone());
                            def_touch_sc.push((d_idx, tv));
                        }
                    }

                    let mut uf_s = UnionFind::new(s_c2m.len());
                    let mut rejected_feat_paths: FxHashSet<Vec<usize>> = FxHashSet::default();
                    let max_attempts = 30.min(def_pool.len());

                    for _attempt in 0..max_attempts {
                        let mut best_cand: Option<(f64, Vec<usize>, (usize, usize))> = None;

                        for (start_d, scs) in &def_touch_sc {
                            let start_d = *start_d;
                            if self.mz[start_d] <= z {
                                continue;
                            }
                            let mut roots: Vec<usize> =
                                scs.iter().map(|&c| uf_s.find(c)).collect();
                            roots.sort_unstable();
                            roots.dedup();
                            if roots.len() >= 2 {
                                let pkey = vec![start_d];
                                if !rejected_feat_paths.contains(&pkey)
                                    && self.lens[start_d] <= 800.0
                                    && best_cand
                                        .as_ref()
                                        .map(|b| self.lens[start_d] < b.0)
                                        .unwrap_or(true)
                                {
                                    best_cand = Some((
                                        self.lens[start_d],
                                        vec![start_d],
                                        (roots[0], roots[1]),
                                    ));
                                }
                                continue;
                            }
                            if roots.is_empty() {
                                continue;
                            }
                            let src_r = roots[0];
                            let mut pq = BinaryHeap::new();
                            pq.push(HeapItem {
                                cur_ln: self.lens[start_d],
                                hops: 1,
                                path: vec![start_d],
                            });
                            let mut best_d: FxHashMap<usize, f64> = FxHashMap::default();
                            best_d.insert(start_d, self.lens[start_d]);

                            while let Some(item) = pq.pop() {
                                if let Some(ref bc) = best_cand {
                                    if item.cur_ln >= bc.0 {
                                        break;
                                    }
                                }
                                let last_d = *item.path.last().unwrap();
                                if item.cur_ln > best_d.get(&last_d).copied().unwrap_or(f64::INFINITY) + 1e-6
                                    || item.hops >= 6
                                {
                                    continue;
                                }
                                let adj_step = if def_slug_set.contains(&last_d) {
                                    &self.feat_touch15_list[last_d]
                                } else {
                                    &self.touch10_list[last_d]
                                };
                                for &nb in adj_step {
                                    if !def_pool.contains(&nb)
                                        || self.mz[nb] <= z
                                        || item.path.contains(&nb)
                                    {
                                        continue;
                                    }
                                    let n_ln = item.cur_ln + self.lens[nb];
                                    if n_ln > 800.0 {
                                        continue;
                                    }
                                    let mut n_path = item.path.clone();
                                    n_path.push(nb);
                                    let other_root = def_touch_map.get(&nb).and_then(|scs_nb| {
                                        scs_nb
                                            .iter()
                                            .map(|&c| uf_s.find(c))
                                            .find(|&r| r != src_r)
                                    });
                                    if let Some(oroot) = other_root {
                                        let mut pkey = n_path.clone();
                                        pkey.sort_unstable();
                                        if !rejected_feat_paths.contains(&pkey)
                                            && best_cand
                                                .as_ref()
                                                .map(|b| n_ln < b.0)
                                                .unwrap_or(true)
                                        {
                                            best_cand = Some((n_ln, n_path, (src_r, oroot)));
                                        }
                                    } else if n_ln < best_d.get(&nb).copied().unwrap_or(f64::INFINITY) {
                                        best_d.insert(nb, n_ln);
                                        pq.push(HeapItem {
                                            cur_ln: n_ln,
                                            hops: item.hops + 1,
                                            path: n_path,
                                        });
                                    }
                                }
                            }
                        }

                        let Some((_tot_ln, path, (r1, r2))) = best_cand else {
                            break;
                        };
                        let proposal: Vec<(usize, i32)> = path
                            .iter()
                            .map(|&p| (p, self.orig_z[p].max(self.mz[p].min(z))))
                            .collect();

                        let mut best_prop = proposal.clone();
                        let mut best_de = self.eval_fresh(&proposal);

                        if z <= 13 {
                            let path_set: FxHashSet<usize> = path.iter().copied().collect();
                            let mut par_blockers_nonfeat: FxHashSet<usize> = FxHashSet::default();
                            let mut par_blockers_all: FxHashSet<usize> = FxHashSet::default();
                            for &p in &path {
                                for &(nb, ov_m, _perp) in &self.parallel_adj[p] {
                                    if !path_set.contains(&nb) && self.mz[nb] <= z && ov_m >= 14.0 {
                                        if !self.has_feat(nb) {
                                            par_blockers_nonfeat.insert(nb);
                                            par_blockers_all.insert(nb);
                                        } else if self.feat_slug_id[nb] == slug_id as i32 {
                                            par_blockers_all.insert(nb);
                                        }
                                    }
                                }
                            }
                            let c14 = self.clamp(14);
                            for bset in [&par_blockers_nonfeat, &par_blockers_all] {
                                if !bset.is_empty() && bset.len() <= 6 {
                                    let mut joint_prop = proposal.clone();
                                    for &b in bset {
                                        joint_prop.push((b, self.mz[b].max(c14)));
                                    }
                                    let de_joint = self.eval_fresh(&joint_prop);
                                    if de_joint < best_de {
                                        best_prop = joint_prop;
                                        best_de = de_joint;
                                    }
                                }
                            }
                        }

                        if best_de < -0.5 {
                            let before_fs = self.count_feat_splits_for_slug(slug_id, z);
                            let old_m: Vec<(usize, i32)> =
                                best_prop.iter().map(|&(k, _)| (k, self.mz[k])).collect();
                            for &(k, nv) in &best_prop {
                                self.mz[k] = nv;
                            }
                            let after_fs = self.count_feat_splits_for_slug(slug_id, z);
                            let creates_par = z <= 13
                                && path
                                    .iter()
                                    .any(|&p| self.parallel_overlap_against_vis(p, z, None) >= 40.0);
                            for &(k, ov) in &old_m {
                                self.mz[k] = ov;
                            }
                            if after_fs >= before_fs || creates_par {
                                let mut pkey = path;
                                pkey.sort_unstable();
                                rejected_feat_paths.insert(pkey);
                                continue;
                            }
                            self.commit(&best_prop, &format!("opt_featured_bridge_z{}", z), &mut round_moves);
                            uf_s.union(r1, r2);
                            let nr = uf_s.find(r1);
                            for &p in &path {
                                s_c2id.insert(p, nr);
                            }
                        } else {
                            let mut pkey = path;
                            pkey.sort_unstable();
                            rejected_feat_paths.insert(pkey);
                        }
                    }
                }
            }

            // ==============================================================
            // MOVE FAMILY B: General Bridge & T-Junction Undershoot Repair
            // ==============================================================
            for (z_idx, &z) in target_zooms.iter().enumerate() {
                self.ensure_fresh_comps_all();
                let mut def_cands: Vec<usize> = (0..self.n)
                    .filter(|&i| self.mz[i] > z && self.orig_z[i] <= z && self.lens[i] <= 220.0)
                    .collect();
                def_cands.sort_by(|&a, &b| {
                    let fa = if self.has_feat(a) { 0u8 } else { 1u8 };
                    let fb = if self.has_feat(b) { 0u8 } else { 1u8 };
                    fa.cmp(&fb)
                        .then_with(|| self.lens[a].total_cmp(&self.lens[b]))
                        .then_with(|| self.active_orig_ids[a].cmp(&self.active_orig_ids[b]))
                });

                let mut single_end_stubs: Vec<(usize, usize, Vec<usize>)> = Vec::new();
                for &d_idx in &def_cands {
                    if self.mz[d_idx] <= z {
                        continue;
                    }
                    self.ensure_fresh_comps_one(z_idx);
                    let cm = &self.comps_by_z[z_idx].comp_map;
                    let vis_nbs0: Vec<usize> = self.end_touch10[d_idx][0]
                        .iter()
                        .filter(|&&(nb, d, _, _, _)| self.mz[nb] <= z && d <= 8.0 && cm[nb] != NONE_CID)
                        .map(|&(nb, _, _, _, _)| nb)
                        .collect();
                    let vis_nbs1: Vec<usize> = self.end_touch10[d_idx][1]
                        .iter()
                        .filter(|&&(nb, d, _, _, _)| self.mz[nb] <= z && d <= 8.0 && cm[nb] != NONE_CID)
                        .map(|&(nb, _, _, _, _)| nb)
                        .collect();
                    let c0: FxHashSet<usize> = vis_nbs0.iter().map(|&nb| cm[nb]).collect();
                    let c1: FxHashSet<usize> = vis_nbs1.iter().map(|&nb| cm[nb]).collect();

                    if c0.is_empty() != c1.is_empty() && self.lens[d_idx] <= 90.0 {
                        if !c0.is_empty() {
                            single_end_stubs.push((d_idx, 1, vis_nbs0));
                        } else {
                            single_end_stubs.push((d_idx, 0, vis_nbs1));
                        }
                        continue;
                    }
                    if c0.is_empty() || c1.is_empty() {
                        continue;
                    }

                    let bridges_comp = c0.is_disjoint(&c1);
                    let mut bridges_tj = false;
                    if !bridges_comp && self.lens[d_idx] <= 42.0 {
                        let (tx1, ty1) = self.t_ends[d_idx];
                        let (tx0, ty0) = self.t_starts[d_idx];
                        'tj0: for &(nb0, _, _, _, _) in &self.end_touch10[d_idx][0] {
                            if self.mz[nb0] > z {
                                continue;
                            }
                            for &(nb1, _, tj1, ntx1, nty1) in &self.end_touch10[d_idx][1] {
                                if self.mz[nb1] <= z
                                    && nb1 != nb0
                                    && tj1
                                    && (tx1 * ntx1 + ty1 * nty1).abs() < 0.85
                                {
                                    bridges_tj = true;
                                    break 'tj0;
                                }
                            }
                        }
                        if !bridges_tj {
                            'tj1: for &(nb1, _, _, _, _) in &self.end_touch10[d_idx][1] {
                                if self.mz[nb1] > z {
                                    continue;
                                }
                                for &(nb0, _, tj0, ntx0, nty0) in &self.end_touch10[d_idx][0] {
                                    if self.mz[nb0] <= z
                                        && nb0 != nb1
                                        && tj0
                                        && (tx0 * ntx0 + ty0 * nty0).abs() < 0.85
                                    {
                                        bridges_tj = true;
                                        break 'tj1;
                                    }
                                }
                            }
                        }
                    }

                    if !bridges_comp && !bridges_tj {
                        continue;
                    }
                    if self.creates_barber_pole_flicker(d_idx, z) {
                        continue;
                    }
                    if z <= 13 && self.parallel_overlap_against_vis(d_idx, z, None) >= 38.0 {
                        continue;
                    }

                    let prop = [(d_idx, self.orig_z[d_idx].max(self.mz[d_idx].min(z)))];
                    let de = self.eval_fresh(&prop);
                    if de < -0.5 {
                        let key = if bridges_comp {
                            format!("opt_bridge_1hop_z{}", z)
                        } else {
                            format!("opt_tj_reconnect_z{}", z)
                        };
                        self.commit(&prop, &key, &mut round_moves);
                    }
                }

                // B2: 2-hop deferred bridges
                if !single_end_stubs.is_empty() {
                    let mut stub_map: FxHashMap<usize, (usize, Vec<usize>)> = FxHashMap::default();
                    let mut stub_order: Vec<usize> = Vec::new();
                    for (d_idx, free_ef, vis_nbs) in single_end_stubs {
                        if self.mz[d_idx] > z {
                            stub_order.push(d_idx);
                            stub_map.insert(d_idx, (free_ef, vis_nbs));
                        }
                    }
                    let mut used_b2: FxHashSet<usize> = FxHashSet::default();
                    for ea in stub_order {
                        if used_b2.contains(&ea) || self.mz[ea] <= z {
                            continue;
                        }
                        let (free_ef_a, vis_nbs_a) = stub_map[&ea].clone();
                        let nbs_a: Vec<usize> = self.end_touch6[ea][free_ef_a]
                            .iter()
                            .map(|&(nb, _, _)| nb)
                            .collect();
                        for nb in nbs_a {
                            if nb <= ea || used_b2.contains(&nb) || self.mz[nb] <= z {
                                continue;
                            }
                            let Some((_, vis_nbs_b)) = stub_map.get(&nb) else {
                                continue;
                            };
                            if self.lens[ea] + self.lens[nb] > 150.0 {
                                continue;
                            }
                            self.ensure_fresh_comps_one(z_idx);
                            let cm = &self.comps_by_z[z_idx].comp_map;
                            let ra: FxHashSet<usize> = vis_nbs_a
                                .iter()
                                .filter_map(|&m| (cm[m] != NONE_CID).then_some(cm[m]))
                                .collect();
                            let rb: FxHashSet<usize> = vis_nbs_b
                                .iter()
                                .filter_map(|&m| (cm[m] != NONE_CID).then_some(cm[m]))
                                .collect();
                            if ra.is_empty() || rb.is_empty() || !ra.is_disjoint(&rb) {
                                continue;
                            }
                            let before_fw = self.local_flicker_window_count(&[ea, nb], z);
                            let (old_ea, old_nb) = (self.mz[ea], self.mz[nb]);
                            self.mz[ea] = self.orig_z[ea].max(old_ea.min(z));
                            self.mz[nb] = self.orig_z[nb].max(old_nb.min(z));
                            let after_fw = self.local_flicker_window_count(&[ea, nb], z);
                            self.mz[ea] = old_ea;
                            self.mz[nb] = old_nb;
                            if after_fw > before_fw {
                                continue;
                            }
                            if z <= 13
                                && self.parallel_overlap_against_vis(ea, z, None)
                                    + self.parallel_overlap_against_vis(nb, z, None)
                                    >= 38.0
                            {
                                continue;
                            }
                            let prop = [
                                (ea, self.orig_z[ea].max(self.mz[ea].min(z))),
                                (nb, self.orig_z[nb].max(self.mz[nb].min(z))),
                            ];
                            let de = self.eval_fresh(&prop);
                            if de < -0.5 {
                                self.commit(&prop, &format!("opt_bridge_2hop_z{}", z), &mut round_moves);
                                used_b2.insert(ea);
                                used_b2.insert(nb);
                                break;
                            }
                        }
                    }
                }
            }

            // ==============================================================
            // MOVE FAMILY C: Cross-Street Side-Flip Atomic Swap (z12, z13, z14)
            // ==============================================================
            let c15 = self.clamp(15);
            for (z_idx, &z) in target_zooms.iter().enumerate() {
                self.rebuild_zoom_comps(z_idx);
                let mut swapped_this_z: FxHashSet<usize> = FxHashSet::default();

                for ia in 0..self.n {
                    if self.mz[ia] > z || swapped_this_z.contains(&ia) {
                        continue;
                    }
                    for efa in 0..2usize {
                        if self.side_flip_adj[ia][efa].is_empty()
                            || self.mz[ia] > z
                            || swapped_this_z.contains(&ia)
                            || !self.is_dangling_end(ia, efa, z)
                        {
                            continue;
                        }
                        let sf_list = self.side_flip_adj[ia][efa].clone();
                        for (ib, efb_u8, _lat_s, _along_s) in sf_list {
                            let efb = efb_u8 as usize;
                            if self.mz[ib] > z
                                || swapped_this_z.contains(&ib)
                                || !self.is_dangling_end(ib, efb, z)
                            {
                                continue;
                            }
                            let mut best_swap: Option<(f64, [(usize, i32); 2])> = None;
                            for (keep_i, keep_ef, victim_i) in [(ia, efa, ib), (ib, efb, ia)] {
                                if self.has_feat(victim_i)
                                    && self.feat_slug_id[victim_i] != self.feat_slug_id[keep_i]
                                {
                                    continue;
                                }
                                let par_cands = self.parallel_adj[victim_i].clone();
                                for (d_cand, ov_m, _perp) in par_cands {
                                    if self.mz[d_cand] <= z
                                        || self.orig_z[d_cand] > z
                                        || swapped_this_z.contains(&d_cand)
                                    {
                                        continue;
                                    }
                                    if self.style_keys[d_cand] != self.style_keys[keep_i]
                                        && self.style_keys[d_cand] != self.style_keys[victim_i]
                                    {
                                        continue;
                                    }
                                    if ov_m < 0.55 * self.lens[victim_i].min(self.lens[d_cand]) {
                                        continue;
                                    }
                                    if self.lens[d_cand] < 0.70 * self.lens[victim_i]
                                        || self.lens[d_cand] > 1.45 * self.lens[victim_i]
                                    {
                                        continue;
                                    }
                                    let touches_keep = self.end_touch10[keep_i][keep_ef]
                                        .iter()
                                        .any(|&(nb, _, _, _, _)| nb == d_cand);
                                    if !touches_keep {
                                        continue;
                                    }
                                    if z <= 13
                                        && self.parallel_overlap_against_vis(d_cand, z, Some(victim_i)) >= 38.0
                                    {
                                        continue;
                                    }
                                    let prop = [
                                        (d_cand, self.orig_z[d_cand].max(self.mz[d_cand].min(z))),
                                        (victim_i, self.mz[victim_i].max(c15)),
                                    ];
                                    let de = self.eval_fresh(&prop);
                                    if de < -1.0
                                        && best_swap.as_ref().map(|b| de < b.0).unwrap_or(true)
                                    {
                                        best_swap = Some((de, prop));
                                    }
                                }
                            }
                            if let Some((_, prop)) = best_swap {
                                self.commit(&prop, &format!("opt_side_flip_swap_z{}", z), &mut round_moves);
                                swapped_this_z.insert(prop[0].0);
                                swapped_this_z.insert(prop[1].0);
                                break;
                            }
                        }
                    }
                }
            }

            // ==============================================================
            // MOVE FAMILY D: Stranded Floating Island Resolution (z12, z13)
            // ==============================================================
            for &z in &[12i32, 13i32] {
                let Some(z_idx) = target_zooms.iter().position(|&tz| tz == z) else {
                    continue;
                };
                self.ensure_fresh_comps_all();
                let (spine_inv, spine_grid) = self.build_large_spine_grid(z_idx);
                let mut cids: Vec<usize> = self.comps_by_z[z_idx].comp_members.keys().copied().collect();
                cids.sort_unstable();
                let defer_target = c15;
                if defer_target <= z {
                    continue;
                }

                for cid in cids {
                    let Some(raw_members) = self.comps_by_z[z_idx].comp_members.get(&cid) else {
                        continue;
                    };
                    let members: Vec<usize> = raw_members
                        .iter()
                        .copied()
                        .filter(|&m| self.mz[m] <= z)
                        .collect();
                    if members.is_empty() {
                        continue;
                    }
                    let tot_ln: f64 = members.iter().map(|&m| self.lens[m]).sum();
                    if tot_ln >= 390.0 || members.iter().any(|&m| self.has_feat(m)) {
                        continue;
                    }
                    if tot_ln >= 120.0
                        && members
                            .iter()
                            .any(|&m| self.near_large_spine(m, spine_inv, &spine_grid, 32.0))
                    {
                        continue;
                    }
                    let orig_comp_z = &self.orig_comp_by_z[z_idx];
                    let orig_comp_len_z = &self.orig_comp_len_by_z[z_idx];
                    let mut p_orig = 0.0_f64;
                    let mut p_z15 = 0.0_f64;
                    for &m in &members {
                        let oc = orig_comp_z[m];
                        if oc != NONE_CID {
                            p_orig = p_orig.max(orig_comp_len_z[oc]);
                        }
                        p_z15 = p_z15.max(self.z15_comp_len[self.z15_comp[m]]);
                    }
                    let touches_gen_def = members.iter().any(|&m| {
                        self.has_gen_deferred_cont_at_end(m, 0, z)
                            || self.has_gen_deferred_cont_at_end(m, 1, z)
                    });
                    let gen_frag = (p_orig >= 420.0 && p_orig > tot_ln * 1.25)
                        || (p_z15 >= 420.0 && p_z15 > tot_ln * 1.25 && touches_gen_def);
                    if !gen_frag {
                        continue;
                    }

                    let prop: Vec<(usize, i32)> = members
                        .iter()
                        .map(|&m| (m, self.mz[m].max(defer_target)))
                        .collect();
                    let de = self.eval_fresh(&prop);
                    if de < -0.5 {
                        self.commit(&prop, &format!("opt_island_deferred_z{}", z), &mut round_moves);
                    }
                }
            }

            // ==============================================================
            // MOVE FAMILY E: Overview Parallel Double Resolution (z12, z13)
            // ==============================================================
            let defer_z = self.clamp(14);
            for &z in &[12i32, 13i32] {
                if !target_zooms.contains(&z) {
                    continue;
                }
                self.ensure_fresh_comps_all();
                let mut par_pairs_z: Vec<(f64, usize, usize)> = Vec::new();
                let mut seen_pp: FxHashSet<(usize, usize)> = FxHashSet::default();
                for i in 0..self.n {
                    if self.mz[i] > z {
                        continue;
                    }
                    for &(j, ov_m, _perp) in &self.parallel_adj[i] {
                        if j <= i || self.mz[j] > z || ov_m < 40.0 {
                            continue;
                        }
                        if seen_pp.insert((i, j)) {
                            par_pairs_z.push((ov_m, i, j));
                        }
                    }
                }
                par_pairs_z.sort_by(|a, b| {
                    b.0.total_cmp(&a.0)
                        .then_with(|| self.active_orig_ids[a.1].cmp(&self.active_orig_ids[b.1]))
                        .then_with(|| self.active_orig_ids[a.2].cmp(&self.active_orig_ids[b.2]))
                });

                for (_ov_m, i, j) in par_pairs_z {
                    if self.mz[i] > z || self.mz[j] > z {
                        continue;
                    }
                    let (lo, hi) = if self.priority_cmp(i, j) != Ordering::Greater {
                        (j, i)
                    } else {
                        (i, j)
                    };
                    let mut cands = vec![lo];
                    if !self.has_feat(hi) {
                        cands.push(hi);
                    }
                    let mut best_prop: Option<(usize, i32)> = None;
                    let mut best_de = -0.5;
                    for victim in cands {
                        if self.mz[victim] >= defer_z {
                            continue;
                        }
                        if self.feat_slug_id[victim] >= 0 {
                            let slug_id = self.feat_slug_id[victim] as usize;
                            let before_fs = self.count_feat_splits_for_slug(slug_id, z);
                            let old_v = self.mz[victim];
                            self.mz[victim] = defer_z;
                            let after_fs = self.count_feat_splits_for_slug(slug_id, z);
                            self.mz[victim] = old_v;
                            if after_fs > before_fs {
                                continue;
                            }
                        }
                        let prop = [(victim, defer_z)];
                        let de = self.eval_fresh(&prop);
                        if de < best_de {
                            best_de = de;
                            best_prop = Some((victim, defer_z));
                        }
                    }
                    if let Some(bp) = best_prop {
                        self.commit(&[bp], &format!("opt_parallel_deferred_z{}", z), &mut round_moves);
                    }
                }
            }

            // ==============================================================
            // MOVE FAMILY F: Whisker & Barber-Pole Flicker Cleanup (z12..z14)
            // ==============================================================
            for &z in &target_zooms {
                self.ensure_fresh_comps_all();
                // F1: whiskers
                for i in 0..self.n {
                    if self.mz[i] > z || !self.is_whisker(i, z) {
                        continue;
                    }
                    let prop = [(i, self.mz[i].max(c15))];
                    let de = self.eval_fresh(&prop);
                    if de < -0.5 {
                        self.commit(&prop, &format!("opt_whisker_deferred_z{}", z), &mut round_moves);
                    }
                }

                // F2: flicker windows
                let vis_z_set: FxHashSet<usize> = (0..self.n)
                    .filter(|&i| self.mz[i] <= z && self.lens[i] >= 2.0)
                    .collect();
                let flicker_wins = self.find_flicker_windows_in(&vis_z_set);
                for win_segs in flicker_wins {
                    let mut counts: FxHashMap<u32, (usize, usize)> = FxHashMap::default();
                    for (pos, &s) in win_segs.iter().enumerate() {
                        counts
                            .entry(self.style_keys[s])
                            .and_modify(|e| e.0 += 1)
                            .or_insert((1, pos));
                    }
                    let dom_style = counts
                        .into_iter()
                        .max_by(|a, b| a.1 .0.cmp(&b.1 .0).then_with(|| b.1 .1.cmp(&a.1 .1)))
                        .map(|(sk, _)| sk)
                        .unwrap();

                    for i in win_segs {
                        if self.mz[i] > z || self.has_feat(i) || self.style_keys[i] == dom_style {
                            continue;
                        }
                        let mut swapped_fl = false;
                        let par_alts = self.parallel_adj[i].clone();
                        for (alt, ov_m, _perp) in par_alts {
                            if self.mz[alt] <= z
                                || self.orig_z[alt] > z
                                || self.style_keys[alt] != dom_style
                            {
                                continue;
                            }
                            if ov_m < 0.35 * self.lens[i].min(self.lens[alt]) {
                                continue;
                            }
                            if z <= 13
                                && self.parallel_overlap_against_vis(alt, z, Some(i)) >= 38.0
                            {
                                continue;
                            }
                            let prop = [
                                (alt, self.orig_z[alt].max(self.mz[alt].min(z))),
                                (i, self.mz[i].max(c15)),
                            ];
                            let de = self.eval_fresh(&prop);
                            if de < -0.5 {
                                self.commit(&prop, &format!("opt_flicker_swap_z{}", z), &mut round_moves);
                                swapped_fl = true;
                                break;
                            }
                        }
                        if !swapped_fl && self.lens[i] < 140.0 {
                            let prop = [(i, self.mz[i].max(c15))];
                            let de = self.eval_fresh(&prop);
                            if de < -25.0 {
                                self.commit(&prop, &format!("opt_flicker_defer_z{}", z), &mut round_moves);
                            }
                        }
                    }
                }
            }

            self.stats.insert("opt_rounds".to_string(), round_idx as i64);
            if round_moves == 0 {
                break;
            }
        }
    }
}

pub fn optimize_minzoom_assignments_rust(
    input: MinzoomOptimizeInput,
) -> (Vec<i32>, HashMap<String, i64>) {
    let n = input.active_ids.len();
    let target_zooms: Vec<i32> = [12, 13, 14]
        .into_iter()
        .filter(|&z| input.floor_z <= z && z < input.ceil_z)
        .collect();
    if n < 2 || target_zooms.is_empty() {
        return (input.mz, HashMap::new());
    }

    // Map dense 0..n indices via MinzoomSpatialInput (pass 0..n as active_ids so edges come back dense!)
    let dense_ids: Vec<usize> = (0..n).collect();
    let spatial_in = MinzoomSpatialInput {
        active_ids: dense_ids.clone(),
        coords: input.coords,
        lens: input.lens,
        starts: input.starts,
        ends: input.ends,
        t_starts: input.t_starts,
        t_ends: input.t_ends,
        feat_slugs: input.feat_slugs,
        orig_z: input.orig_z,
    };
    let spatial = build_minzoom_spatial_graphs(&spatial_in);

    // Build deduplicated sorted adjacency lists over 0..n
    let mut t6_sets: Vec<FxHashSet<usize>> = vec![FxHashSet::default(); n];
    for (u, v) in spatial.touch6_edges {
        t6_sets[u].insert(v);
        t6_sets[v].insert(u);
    }
    let touch6_list: Vec<Vec<usize>> = t6_sets
        .into_iter()
        .map(|s| {
            let mut v: Vec<usize> = s.into_iter().collect();
            v.sort_unstable();
            v
        })
        .collect();

    let mut t10_sets: Vec<FxHashSet<usize>> = vec![FxHashSet::default(); n];
    for (u, v) in spatial.touch10_edges {
        t10_sets[u].insert(v);
        t10_sets[v].insert(u);
    }
    let touch10_list: Vec<Vec<usize>> = t10_sets
        .into_iter()
        .map(|s| {
            let mut v: Vec<usize> = s.into_iter().collect();
            v.sort_unstable();
            v
        })
        .collect();

    let mut ft15_sets: Vec<FxHashSet<usize>> = vec![FxHashSet::default(); n];
    for (u, v) in spatial.feat_touch15_edges {
        ft15_sets[u].insert(v);
        ft15_sets[v].insert(u);
    }
    let feat_touch15_list: Vec<Vec<usize>> = ft15_sets
        .into_iter()
        .map(|s| {
            let mut v: Vec<usize> = s.into_iter().collect();
            v.sort_unstable();
            v
        })
        .collect();

    let mut end_touch6: Vec<[Vec<(usize, f64, bool)>; 2]> = vec![[Vec::new(), Vec::new()]; n];
    for (i, ef, j, d, is_tj) in spatial.end_touch6 {
        end_touch6[i][ef as usize].push((j, d, is_tj));
    }
    let mut end_touch10: Vec<[Vec<(usize, f64, bool, f64, f64)>; 2]> =
        vec![[Vec::new(), Vec::new()]; n];
    for (i, ef, j, d, is_tj, tx, ty) in spatial.end_touch10 {
        end_touch10[i][ef as usize].push((j, d, is_tj, tx, ty));
    }
    let mut end_undershoot15: Vec<[Vec<(usize, f64, f64, f64)>; 2]> =
        vec![[Vec::new(), Vec::new()]; n];
    for (i, ef, j, d, tx, ty) in spatial.end_undershoot15 {
        end_undershoot15[i][ef as usize].push((j, d, tx, ty));
    }

    let mut parallel_adj: Vec<Vec<(usize, f64, f64)>> = vec![Vec::new(); n];
    let mut par_sorted = spatial.parallel_pairs;
    par_sorted.sort_unstable_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    for (i, j, ov_m, avg_p) in par_sorted {
        parallel_adj[i].push((j, ov_m, avg_p));
        parallel_adj[j].push((i, ov_m, avg_p));
    }

    let mut collinear_ep: Vec<[Vec<(f64, f64, usize, u8)>; 2]> = vec![[Vec::new(), Vec::new()]; n];
    for (i, ef, j, jef, dot, d) in spatial.collinear_pairs {
        collinear_ep[i][ef as usize].push((dot, d, j, jef));
        collinear_ep[j][jef as usize].push((dot, d, i, ef));
    }
    for slot in &mut collinear_ep {
        for v in slot.iter_mut() {
            v.sort_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.total_cmp(&b.1)));
        }
    }

    let mut side_flip_adj: Vec<[Vec<(usize, u8, f64, f64)>; 2]> = vec![[Vec::new(), Vec::new()]; n];
    let mut sf_sorted = spatial.side_flip_pairs;
    sf_sorted.sort_unstable_by(|a, b| {
        a.0.cmp(&b.0)
            .then_with(|| a.1.cmp(&b.1))
            .then_with(|| a.2.cmp(&b.2))
            .then_with(|| a.3.cmp(&b.3))
    });
    for (i, ef, j, jef, lat_shift, along) in sf_sorted {
        side_flip_adj[i][ef as usize].push((j, jef, lat_shift, along));
        side_flip_adj[j][jef as usize].push((i, ef, lat_shift, along));
    }

    // Build z15 components & per-zoom orig components
    let (z15_comp, z15_members) = Solver::build_components_subset(n, &dense_ids, &touch6_list);
    let z15_comp_len: Vec<f64> = z15_members
        .iter()
        .map(|ms| ms.iter().map(|&m| spatial_in.lens[m]).sum())
        .collect();

    let mut orig_comp_by_z = Vec::with_capacity(target_zooms.len());
    let mut orig_comp_len_by_z = Vec::with_capacity(target_zooms.len());
    for &z in &target_zooms {
        let elig: Vec<usize> = (0..n).filter(|&i| spatial_in.orig_z[i] <= z).collect();
        let (oc, om) = Solver::build_components_subset(n, &elig, &touch6_list);
        let olen: Vec<f64> = om
            .iter()
            .map(|ms| ms.iter().map(|&m| spatial_in.lens[m]).sum())
            .collect();
        orig_comp_by_z.push(oc);
        orig_comp_len_by_z.push(olen);
    }

    // Intern featured slugs in sorted lexicographical order (matches Python sorted(feat_by_slug.items()))
    let mut unique_slugs: Vec<String> = spatial_in
        .feat_slugs
        .iter()
        .filter(|s| !s.is_empty())
        .cloned()
        .collect();
    unique_slugs.sort();
    unique_slugs.dedup();
    let slug_to_id: FxHashMap<String, i32> = unique_slugs
        .iter()
        .enumerate()
        .map(|(idx, s)| (s.clone(), idx as i32))
        .collect();
    let mut feat_slug_id = vec![-1i32; n];
    let mut feat_by_slug: Vec<Vec<usize>> = vec![Vec::new(); unique_slugs.len()];
    for i in 0..n {
        if let Some(&sid) = slug_to_id.get(&spatial_in.feat_slugs[i]) {
            feat_slug_id[i] = sid;
            feat_by_slug[sid as usize].push(i);
        }
    }
    let feat_z15_comp: Vec<FxHashMap<usize, usize>> = feat_by_slug
        .iter()
        .map(|members| Solver::build_components_sparse(members, &feat_touch15_list).0)
        .collect();

    let comps_by_z: Vec<CompState> = (0..target_zooms.len())
        .map(|_| CompState::default())
        .collect();

    let mut solver = Solver {
        n,
        active_orig_ids: input.active_ids,
        coords: spatial_in.coords,
        lens: spatial_in.lens,
        starts: spatial_in.starts,
        ends: spatial_in.ends,
        t_starts: spatial_in.t_starts,
        t_ends: spatial_in.t_ends,
        feat_slug_id,
        feat_by_slug,
        feat_z15_comp,
        style_keys: input.style_keys,
        tiers: input.tiers,
        fac_ranks: input.fac_ranks,
        mz: input.mz,
        orig_z: spatial_in.orig_z,
        floor_z: input.floor_z,
        ceil_z: input.ceil_z,
        target_zooms,
        touch10_list,
        feat_touch15_list,
        end_touch6,
        end_touch10,
        end_undershoot15,
        parallel_adj,
        collinear_ep,
        side_flip_adj,
        z15_comp,
        z15_comp_len,
        orig_comp_by_z,
        orig_comp_len_by_z,
        comps_by_z,
        stats: HashMap::new(),
    };

    solver.run(input.max_rounds);
    (solver.mz, solver.stats)
}
