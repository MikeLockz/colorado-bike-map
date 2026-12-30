//! High-performance surveyed pavement polygon curb index, raycaster, and crosswalk clipper.
//!
//! Direct Rust acceleration for `backend/tile_pipeline/pavement.py` and
//! `backend/tile_pipeline/road_markings.py`:
//! - Parses `drcog_pavement_polygons.json` in a single pass with `serde_json`
//! - Orients exterior rings CCW and hole rings CW (pavement strictly on LEFT)
//! - Strips exact shared internal DRCOG polygon seams without per-edge HashSets
//! - Builds a compact fine-grid spatial index (`0.00025 deg` ~ 25 m)
//! - Performs fast curb raycasts (single + batch) and parallel crosswalk clipping via `rayon`
//! - Streams normalized `road_pavement.geojson` directly to disk without Python dict round-trips

use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use serde::de::{DeserializeSeed, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;
use std::fmt;
use std::fs::File;
use std::io::{BufReader, BufWriter, Write};

const FINE_CELL_DEG: f64 = 0.00025;
const MIN_CURB_HIT_M: f64 = 1.6;
const MAX_CURB_HIT_M: f64 = 12.5;
const PARALLEL_DOT_MIN: f64 = 0.45;

#[derive(Clone, Copy, Debug)]
struct CurbSeg {
    x1: f64,
    y1: f64,
    x2: f64,
    y2: f64,
    poly_idx: i32,
}

pub struct PavementCurbIndex {
    segs: Vec<CurbSeg>,
    grid: FxHashMap<(i32, i32), Vec<u32>>,
    road_y_bands: FxHashMap<i32, Vec<CurbSeg>>,
    road_outer_segs: Vec<(f64, f64, f64, f64)>,
    road_curb_grid: FxHashMap<(i32, i32), Vec<u32>>,
    polygon_count: usize,
}

#[derive(Deserialize)]
struct RawPavementFeature {
    #[serde(default)]
    properties: RawPavementProps,
    geometry: Option<RawPavementGeom>,
}

/// Stream each feature from a GeoJSON FeatureCollection file one-by-one via a `SeqAccess`
/// visitor without materializing a `Vec<RawPavementFeature>` DOM in memory.
fn stream_pavement_features<F>(path: &str, mut on_feature: F) -> Result<(), String>
where
    F: FnMut(RawPavementFeature) -> Result<(), String>,
{
    let file = File::open(path).map_err(|e| format!("Failed to open {}: {}", path, e))?;
    let reader = BufReader::with_capacity(1024 * 1024, file);
    let mut de = serde_json::Deserializer::from_reader(reader);

    struct FeatureSeqSeed<'a, F> {
        on_feature: &'a mut F,
        cb_error: &'a mut Option<String>,
    }

    impl<'de, 'a, F> DeserializeSeed<'de> for FeatureSeqSeed<'a, F>
    where
        F: FnMut(RawPavementFeature) -> Result<(), String>,
    {
        type Value = ();

        fn deserialize<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
        where
            D: serde::Deserializer<'de>,
        {
            struct SeqVisitor<'a, F> {
                on_feature: &'a mut F,
                cb_error: &'a mut Option<String>,
            }

            impl<'de, 'a, F> Visitor<'de> for SeqVisitor<'a, F>
            where
                F: FnMut(RawPavementFeature) -> Result<(), String>,
            {
                type Value = ();

                fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                    f.write_str("a GeoJSON features array")
                }

                fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
                where
                    A: SeqAccess<'de>,
                {
                    while let Some(feat) = seq.next_element::<RawPavementFeature>()? {
                        if self.cb_error.is_none() {
                            if let Err(err) = (self.on_feature)(feat) {
                                *self.cb_error = Some(err);
                            }
                        }
                    }
                    Ok(())
                }
            }

            deserializer.deserialize_seq(SeqVisitor {
                on_feature: self.on_feature,
                cb_error: self.cb_error,
            })
        }
    }

    struct FcRootSeed<'a, F> {
        on_feature: &'a mut F,
        cb_error: &'a mut Option<String>,
    }

    impl<'de, 'a, F> DeserializeSeed<'de> for FcRootSeed<'a, F>
    where
        F: FnMut(RawPavementFeature) -> Result<(), String>,
    {
        type Value = ();

        fn deserialize<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
        where
            D: serde::Deserializer<'de>,
        {
            struct RootVisitor<'a, F> {
                on_feature: &'a mut F,
                cb_error: &'a mut Option<String>,
            }

            impl<'de, 'a, F> Visitor<'de> for RootVisitor<'a, F>
            where
                F: FnMut(RawPavementFeature) -> Result<(), String>,
            {
                type Value = ();

                fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                    f.write_str("a GeoJSON FeatureCollection object")
                }

                fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
                where
                    A: MapAccess<'de>,
                {
                    while let Some(key) = map.next_key::<String>()? {
                        if key == "features" {
                            map.next_value_seed(FeatureSeqSeed {
                                on_feature: self.on_feature,
                                cb_error: self.cb_error,
                            })?;
                        } else {
                            let _ = map.next_value::<IgnoredAny>()?;
                        }
                    }
                    Ok(())
                }
            }

            deserializer.deserialize_map(RootVisitor {
                on_feature: self.on_feature,
                cb_error: self.cb_error,
            })
        }
    }

    let mut cb_error: Option<String> = None;
    FcRootSeed {
        on_feature: &mut on_feature,
        cb_error: &mut cb_error,
    }
    .deserialize(&mut de)
    .map_err(|e| format!("Failed to parse {}: {}", path, e))?;

    if let Some(err) = cb_error {
        return Err(err);
    }
    Ok(())
}

#[derive(Deserialize, Default)]
struct RawPavementProps {
    pave_kind: Option<String>,
    #[serde(rename = "Type")]
    raw_type: Option<String>,
    #[serde(rename = "Surface")]
    raw_surface: Option<String>,
}

#[derive(Deserialize)]
#[serde(tag = "type", content = "coordinates")]
enum RawPavementGeom {
    Polygon(Vec<Vec<[f64; 2]>>),
    MultiPolygon(Vec<Vec<Vec<[f64; 2]>>>),
    #[serde(other)]
    Other,
}

fn normalize_pave_kind(props: &RawPavementProps) -> Option<&'static str> {
    if let Some(ref k) = props.pave_kind {
        let low = k.trim().to_ascii_lowercase();
        match low.as_str() {
            "corridor" => return Some("corridor"),
            "corridor_unpaved" => return Some("corridor_unpaved"),
            "median" => return Some("median"),
            "median_green" => return Some("median_green"),
            _ => {}
        }
    }
    let raw_t = props
        .raw_type
        .as_deref()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let raw_s = props
        .raw_surface
        .as_deref()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if raw_t == "median" {
        Some(if raw_s == "paved" {
            "median"
        } else {
            "median_green"
        })
    } else if raw_t == "corridor" {
        Some(if raw_s == "unpaved" {
            "corridor_unpaved"
        } else {
            "corridor"
        })
    } else {
        None
    }
}

#[inline]
fn meters_per_deg(lat_deg: f64) -> (f64, f64) {
    (111320.0 * lat_deg.to_radians().cos(), 110540.0)
}

#[inline]
fn signed_ring_area2(ring: &[[f64; 2]]) -> f64 {
    let mut area2 = 0.0;
    for pair in ring.windows(2) {
        area2 += pair[0][0] * pair[1][1] - pair[1][0] * pair[0][1];
    }
    area2
}

#[inline]
fn quant_pt(x: f64, y: f64) -> (i64, i64) {
    ((x * 1_000_000.0).round() as i64, (y * 1_000_000.0).round() as i64)
}

#[inline]
fn canon_edge_key(x1: f64, y1: f64, x2: f64, y2: f64) -> ((i64, i64), (i64, i64)) {
    let k1 = quant_pt(x1, y1);
    let k2 = quant_pt(x2, y2);
    if k1 <= k2 {
        (k1, k2)
    } else {
        (k2, k1)
    }
}

#[inline]
fn cell_range(min_v: f64, max_v: f64, cell_deg: f64) -> (i32, i32) {
    (
        (min_v / cell_deg).floor() as i32,
        (max_v / cell_deg).floor() as i32,
    )
}

impl PavementCurbIndex {
    pub fn from_rings(rings: Vec<(i32, bool, Vec<(f64, f64)>)>, polygon_count: usize) -> Self {
        let mut raw_segs: Vec<(CurbSeg, ((i64, i64), (i64, i64)))> = Vec::new();
        // Map canonical quantized edge -> first poly_idx, or i32::MIN when shared by >= 2 distinct polys
        let mut edge_poly_state: FxHashMap<((i64, i64), (i64, i64)), i32> = FxHashMap::default();

        for (poly_idx, is_hole, pts) in rings {
            if pts.len() < 3 {
                continue;
            }
            let arr: Vec<[f64; 2]> = pts.into_iter().map(|(x, y)| [x, y]).collect();
            let area2 = signed_ring_area2(&arr);
            let reverse = (!is_hole && area2 < 0.0) || (is_hole && area2 > 0.0);
            let oriented: Vec<[f64; 2]> = if reverse {
                arr.into_iter().rev().collect()
            } else {
                arr
            };
            for pair in oriented.windows(2) {
                let (x1, y1) = (pair[0][0], pair[0][1]);
                let (x2, y2) = (pair[1][0], pair[1][1]);
                if x1 == x2 && y1 == y2 {
                    continue;
                }
                let canon = canon_edge_key(x1, y1, x2, y2);
                edge_poly_state
                    .entry(canon)
                    .and_modify(|state| {
                        if *state != poly_idx {
                            *state = i32::MIN;
                        }
                    })
                    .or_insert(poly_idx);
                raw_segs.push((
                    CurbSeg {
                        x1,
                        y1,
                        x2,
                        y2,
                        poly_idx,
                    },
                    canon,
                ));
            }
        }

        let mut road_raw: Vec<(CurbSeg, ((i64, i64), (i64, i64)))> = Vec::with_capacity(raw_segs.len());
        for &(seg, canon) in &raw_segs {
            road_raw.push((seg, canon));
        }
        Self::finalize(raw_segs, edge_poly_state.clone(), road_raw, edge_poly_state, polygon_count)
    }

    pub fn from_pavement_file(path: &str) -> Result<Self, String> {
        let mut raw_segs: Vec<(CurbSeg, ((i64, i64), (i64, i64)))> = Vec::new();
        let mut edge_poly_state: FxHashMap<((i64, i64), (i64, i64)), i32> = FxHashMap::default();
        let mut road_raw: Vec<(CurbSeg, ((i64, i64), (i64, i64)))> = Vec::new();
        let mut road_edge_poly_state: FxHashMap<((i64, i64), (i64, i64)), i32> = FxHashMap::default();
        let mut polygon_count: usize = 0;

        stream_pavement_features(path, |feat| {
            let Some(pave_kind) = normalize_pave_kind(&feat.properties) else {
                return Ok(());
            };
            let Some(ref geom) = feat.geometry else {
                return Ok(());
            };
            if matches!(geom, RawPavementGeom::Other) {
                return Ok(());
            }
            let poly_idx = polygon_count as i32;
            polygon_count += 1;

            let is_corridor = pave_kind == "corridor" || pave_kind == "corridor_unpaved";

            let mut process_ring = |ring: &[[f64; 2]], is_hole: bool| {
                if ring.len() < 3 {
                    return;
                }
                let area2 = signed_ring_area2(ring);
                let reverse = (!is_hole && area2 < 0.0) || (is_hole && area2 > 0.0);
                let n = ring.len();
                for i in 0..(n - 1) {
                    let (p1, p2) = if reverse {
                        (ring[n - 1 - i], ring[n - 2 - i])
                    } else {
                        (ring[i], ring[i + 1])
                    };
                    let (x1, y1) = (p1[0], p1[1]);
                    let (x2, y2) = (p2[0], p2[1]);
                    if x1 == x2 && y1 == y2 {
                        continue;
                    }
                    let canon = canon_edge_key(x1, y1, x2, y2);
                    let seg = CurbSeg {
                        x1,
                        y1,
                        x2,
                        y2,
                        poly_idx,
                    };
                    road_edge_poly_state
                        .entry(canon)
                        .and_modify(|state| {
                            if *state != poly_idx {
                                *state = i32::MIN;
                            }
                        })
                        .or_insert(poly_idx);
                    road_raw.push((seg, canon));

                    if is_corridor {
                        edge_poly_state
                            .entry(canon)
                            .and_modify(|state| {
                                if *state != poly_idx {
                                    *state = i32::MIN;
                                }
                            })
                            .or_insert(poly_idx);
                        raw_segs.push((seg, canon));
                    }
                }
            };

            match geom {
                RawPavementGeom::Polygon(rings) => {
                    for (r_idx, ring) in rings.iter().enumerate() {
                        process_ring(ring, r_idx > 0);
                    }
                }
                RawPavementGeom::MultiPolygon(polys) => {
                    for poly in polys {
                        for (r_idx, ring) in poly.iter().enumerate() {
                            process_ring(ring, r_idx > 0);
                        }
                    }
                }
                RawPavementGeom::Other => {}
            }
            Ok(())
        })?;

        Ok(Self::finalize(
            raw_segs,
            edge_poly_state,
            road_raw,
            road_edge_poly_state,
            polygon_count,
        ))
    }

    fn finalize(
        raw_segs: Vec<(CurbSeg, ((i64, i64), (i64, i64)))>,
        edge_poly_state: FxHashMap<((i64, i64), (i64, i64)), i32>,
        road_raw: Vec<(CurbSeg, ((i64, i64), (i64, i64)))>,
        road_edge_poly_state: FxHashMap<((i64, i64), (i64, i64)), i32>,
        polygon_count: usize,
    ) -> Self {
        let mut segs: Vec<CurbSeg> = Vec::with_capacity(raw_segs.len());
        let mut grid: FxHashMap<(i32, i32), Vec<u32>> = FxHashMap::default();

        for (seg, canon) in raw_segs {
            if edge_poly_state.get(&canon).copied() == Some(i32::MIN) {
                continue;
            }
            let seg_idx = segs.len() as u32;
            segs.push(seg);
            let min_x = seg.x1.min(seg.x2);
            let max_x = seg.x1.max(seg.x2);
            let min_y = seg.y1.min(seg.y2);
            let max_y = seg.y1.max(seg.y2);
            let (gx0, gx1) = cell_range(min_x, max_x, FINE_CELL_DEG);
            let (gy0, gy1) = cell_range(min_y, max_y, FINE_CELL_DEG);
            for gx in gx0..=gx1 {
                for gy in gy0..=gy1 {
                    grid.entry((gx, gy)).or_default().push(seg_idx);
                }
            }
        }

        let mut road_y_bands: FxHashMap<i32, Vec<CurbSeg>> = FxHashMap::default();
        let mut road_outer_segs: Vec<(f64, f64, f64, f64)> = Vec::new();
        let mut road_curb_grid: FxHashMap<(i32, i32), Vec<u32>> = FxHashMap::default();

        for (seg, canon) in road_raw {
            if seg.y1 != seg.y2 {
                let (yb0, yb1) = cell_range(seg.y1.min(seg.y2), seg.y1.max(seg.y2), FINE_CELL_DEG);
                for yb in yb0..=yb1 {
                    road_y_bands.entry(yb).or_default().push(seg);
                }
            }
            if road_edge_poly_state.get(&canon).copied() == Some(i32::MIN) {
                continue;
            }
            let r_idx = road_outer_segs.len() as u32;
            road_outer_segs.push((seg.x1, seg.y1, seg.x2, seg.y2));
            let (gx0, gx1) = cell_range(seg.x1.min(seg.x2), seg.x1.max(seg.x2), FINE_CELL_DEG);
            let (gy0, gy1) = cell_range(seg.y1.min(seg.y2), seg.y1.max(seg.y2), FINE_CELL_DEG);
            for gx in gx0..=gx1 {
                for gy in gy0..=gy1 {
                    road_curb_grid.entry((gx, gy)).or_default().push(r_idx);
                }
            }
        }

        Self {
            segs,
            grid,
            road_y_bands,
            road_outer_segs,
            road_curb_grid,
            polygon_count,
        }
    }

    pub fn points_inside_road_pavement(&self, pts: &[(f64, f64)]) -> Vec<bool> {
        pts.par_iter()
            .map(|&(px, py)| {
                let yb = (py / FINE_CELL_DEG).floor() as i32;
                let Some(edges) = self.road_y_bands.get(&yb) else {
                    return false;
                };
                let mut inside_polys: FxHashSet<i32> = FxHashSet::default();
                for s in edges {
                    let max_x = s.x1.max(s.x2);
                    if px <= max_x && ((s.y1 > py) != (s.y2 > py)) {
                        let ix = (s.x2 - s.x1) * (py - s.y1) / (s.y2 - s.y1) + s.x1;
                        if px < ix {
                            if !inside_polys.remove(&s.poly_idx) {
                                inside_polys.insert(s.poly_idx);
                            }
                        }
                    }
                }
                !inside_polys.is_empty()
            })
            .collect()
    }

    pub fn road_outer_curbs_in_bbox(
        &self,
        min_x: f64,
        min_y: f64,
        max_x: f64,
        max_y: f64,
    ) -> Vec<(f64, f64, f64, f64)> {
        let (gx0, gx1) = cell_range(min_x, max_x, FINE_CELL_DEG);
        let (gy0, gy1) = cell_range(min_y, max_y, FINE_CELL_DEG);
        let mut seen: FxHashSet<u32> = FxHashSet::default();
        let mut out: Vec<(f64, f64, f64, f64)> = Vec::new();
        for gx in gx0..=gx1 {
            for gy in gy0..=gy1 {
                if let Some(bucket) = self.road_curb_grid.get(&(gx, gy)) {
                    for &idx in bucket {
                        if seen.insert(idx) {
                            out.push(self.road_outer_segs[idx as usize]);
                        }
                    }
                }
            }
        }
        out
    }

    pub fn polygon_count(&self) -> usize {
        self.polygon_count
    }

    pub fn segment_count(&self) -> usize {
        self.segs.len()
    }

    pub fn cell_count(&self) -> usize {
        self.grid.len()
    }

    #[allow(clippy::too_many_arguments)]
    pub fn raycast_curb_distance(
        &self,
        px: f64,
        py: f64,
        tx: f64,
        ty: f64,
        nx: f64,
        ny: f64,
        lon0: f64,
        lat0: f64,
        mx: f64,
        my: f64,
    ) -> Option<f64> {
        if self.grid.is_empty() {
            return None;
        }
        let p_lon = lon0 + px / mx;
        let p_lat = lat0 + py / my;
        let e_lon = lon0 + (px + nx * MAX_CURB_HIT_M) / mx;
        let e_lat = lat0 + (py + ny * MAX_CURB_HIT_M) / my;
        let (gx0, gx1) = cell_range(p_lon.min(e_lon), p_lon.max(e_lon), FINE_CELL_DEG);
        let (gy0, gy1) = cell_range(p_lat.min(e_lat), p_lat.max(e_lat), FINE_CELL_DEG);

        let mut hits: Vec<(f64, i32)> = Vec::new();
        let mut seen: FxHashSet<u32> = FxHashSet::default();

        for gx in gx0..=gx1 {
            for gy in gy0..=gy1 {
                let Some(bucket) = self.grid.get(&(gx, gy)) else {
                    continue;
                };
                for &seg_idx in bucket {
                    if !seen.insert(seg_idx) {
                        continue;
                    }
                    let seg = self.segs[seg_idx as usize];
                    let ax = (seg.x1 - lon0) * mx;
                    let ay = (seg.y1 - lat0) * my;
                    let bx = (seg.x2 - lon0) * mx;
                    let by = (seg.y2 - lat0) * my;
                    let sx = bx - ax;
                    let sy = by - ay;
                    let slen = sx.hypot(sy);
                    if slen < 1e-4 {
                        continue;
                    }
                    if ((sx * tx + sy * ty) / slen).abs() < PARALLEL_DOT_MIN {
                        continue;
                    }
                    let denom = nx * sy - ny * sx;
                    if denom.abs() < 1e-6 {
                        continue;
                    }
                    let rx = ax - px;
                    let ry = ay - py;
                    let t = (rx * sy - ry * sx) / denom;
                    if !(MIN_CURB_HIT_M..=MAX_CURB_HIT_M).contains(&t) {
                        continue;
                    }
                    let u = (rx * ny - ry * nx) / denom;
                    if (-0.02..=1.02).contains(&u) {
                        hits.push((t, seg.poly_idx));
                    }
                }
            }
        }

        if hits.is_empty() {
            return None;
        }
        hits.sort_by(|a, b| a.0.total_cmp(&b.0));

        let mut i = 0;
        let n_h = hits.len();
        while i < n_h {
            let (t0, pid0) = hits[i];
            let mut has_neg = pid0 < 0;
            let mut distinct_second = false;
            let mut j = i + 1;
            while j < n_h && (hits[j].0 - t0) <= 0.35 {
                let pj = hits[j].1;
                if pj < 0 {
                    has_neg = true;
                } else if pj != pid0 {
                    distinct_second = true;
                }
                j += 1;
            }
            if distinct_second && !has_neg {
                i = j;
                continue;
            }
            return Some(t0);
        }
        None
    }

    pub fn measure_curb_half_widths(
        &self,
        pts: &[(f64, f64)],
        tangents: &[(f64, f64)],
        lon0: f64,
        lat0: f64,
        mx: f64,
        my: f64,
    ) -> (Vec<Option<f64>>, Vec<Option<f64>>) {
        let n = pts.len().min(tangents.len());
        let mut raw_r = Vec::with_capacity(n);
        let mut raw_l = Vec::with_capacity(n);
        for i in 0..n {
            let (px, py) = pts[i];
            let (tx, ty) = tangents[i];
            raw_r.push(self.raycast_curb_distance(px, py, tx, ty, ty, -tx, lon0, lat0, mx, my));
            raw_l.push(self.raycast_curb_distance(px, py, tx, ty, -ty, tx, lon0, lat0, mx, my));
        }
        (raw_r, raw_l)
    }

    pub fn raycast_side_batch(
        &self,
        pts: &[(f64, f64)],
        tangents: &[(f64, f64)],
        side_sign: f64,
        lon0: f64,
        lat0: f64,
        mx: f64,
        my: f64,
    ) -> Vec<Option<f64>> {
        let n = pts.len().min(tangents.len());
        let mut out = Vec::with_capacity(n);
        for i in 0..n {
            let (px, py) = pts[i];
            let (tx, ty) = tangents[i];
            let nx = side_sign * ty;
            let ny = -side_sign * tx;
            out.push(self.raycast_curb_distance(px, py, tx, ty, nx, ny, lon0, lat0, mx, my));
        }
        out
    }

    pub fn clip_crosswalk(
        &self,
        coords: &[(f64, f64)],
        curb_inset_m: f64,
        min_span_m: f64,
    ) -> Vec<Vec<(f64, f64)>> {
        if self.grid.is_empty() || coords.len() < 2 {
            return vec![coords.to_vec()];
        }
        let (lon0, lat0) = coords[0];
        let (mx, my) = meters_per_deg(lat0);
        let local_pts: Vec<(f64, f64)> = coords
            .iter()
            .map(|&(lon, lat)| ((lon - lon0) * mx, (lat - lat0) * my))
            .collect();
        let mut cum = Vec::with_capacity(local_pts.len());
        cum.push(0.0_f64);
        for pair in local_pts.windows(2) {
            let prev = *cum.last().unwrap();
            cum.push(prev + (pair[1].0 - pair[0].0).hypot(pair[1].1 - pair[0].1));
        }
        let total_len = *cum.last().unwrap();
        if total_len < min_span_m {
            return vec![coords.to_vec()];
        }

        let mut raw_events: Vec<(f64, i8)> = Vec::new();
        for k in 0..(local_pts.len() - 1) {
            let (px, py) = local_pts[k];
            let (qx, qy) = local_pts[k + 1];
            let (dx, dy) = (qx - px, qy - py);
            let seg_len = dx.hypot(dy);
            if seg_len < 1e-4 {
                continue;
            }
            let (c0, c1) = (coords[k], coords[k + 1]);
            let (gx0, gx1) = cell_range(c0.0.min(c1.0), c0.0.max(c1.0), FINE_CELL_DEG);
            let (gy0, gy1) = cell_range(c0.1.min(c1.1), c0.1.max(c1.1), FINE_CELL_DEG);
            let mut seen: FxHashSet<u32> = FxHashSet::default();
            for gx in gx0..=gx1 {
                for gy in gy0..=gy1 {
                    let Some(bucket) = self.grid.get(&(gx, gy)) else {
                        continue;
                    };
                    for &seg_idx in bucket {
                        if !seen.insert(seg_idx) {
                            continue;
                        }
                        let seg = self.segs[seg_idx as usize];
                        let ax = (seg.x1 - lon0) * mx;
                        let ay = (seg.y1 - lat0) * my;
                        let bx = (seg.x2 - lon0) * mx;
                        let by = (seg.y2 - lat0) * my;
                        let sx = bx - ax;
                        let sy = by - ay;
                        let denom = dx * sy - dy * sx;
                        if denom.abs() < 1e-6 {
                            continue;
                        }
                        let rx = ax - px;
                        let ry = ay - py;
                        let t = (rx * sy - ry * sx) / denom;
                        let u = (rx * dy - ry * dx) / denom;
                        if (0.0..=1.0).contains(&t) && (-1e-4..=1.0 + 1e-4).contains(&u) {
                            let enter_sign = if (sx * dy - sy * dx) > 0.0 { 1 } else { -1 };
                            raw_events.push((cum[k] + t * seg_len, enter_sign));
                        }
                    }
                }
            }
        }

        if raw_events.is_empty() {
            return vec![coords.to_vec()];
        }
        raw_events.sort_by(|a, b| a.0.total_cmp(&b.0));

        let mut events: Vec<(f64, i8)> = Vec::with_capacity(raw_events.len());
        for (d_hit, sign) in raw_events {
            if let Some(&(prev_d, prev_s)) = events.last() {
                if (d_hit - prev_d).abs() < 0.15 && prev_s == sign {
                    continue;
                }
            }
            events.push((d_hit, sign));
        }

        let mut in_pave = events[0].1 < 0;
        let mut intervals: Vec<(f64, f64, bool, bool)> = Vec::new();
        let mut cur_start = 0.0;
        let mut start_clipped = false;
        for &(d_hit, sign) in &events {
            if sign > 0 && !in_pave {
                cur_start = d_hit;
                start_clipped = true;
                in_pave = true;
            } else if sign < 0 && in_pave {
                intervals.push((cur_start, d_hit, start_clipped, true));
                in_pave = false;
            }
        }
        if in_pave {
            intervals.push((cur_start, total_len, start_clipped, false));
        }

        let mut pieces: Vec<Vec<(f64, f64)>> = Vec::new();
        for (s0, s1, clip0, clip1) in intervals {
            let a = s0 + if clip0 { curb_inset_m } else { 0.0 };
            let b = s1 - if clip1 { curb_inset_m } else { 0.0 };
            if b - a < min_span_m {
                continue;
            }
            let sub = slice_local_polyline(&local_pts, &cum, a, b);
            if sub.len() >= 2 {
                let ll: Vec<(f64, f64)> = sub
                    .into_iter()
                    .map(|(x, y)| {
                        (
                            ((lon0 + x / mx) * 1e6).round() / 1e6,
                            ((lat0 + y / my) * 1e6).round() / 1e6,
                        )
                    })
                    .collect();
                pieces.push(ll);
            }
        }

        if pieces.is_empty() {
            vec![coords.to_vec()]
        } else {
            pieces
        }
    }

    pub fn clip_crosswalks_batch(
        &self,
        coords_list: &[Vec<(f64, f64)>],
        curb_inset_m: f64,
        min_span_m: f64,
    ) -> Vec<Vec<Vec<(f64, f64)>>> {
        coords_list
            .par_iter()
            .map(|c| self.clip_crosswalk(c, curb_inset_m, min_span_m))
            .collect()
    }
}

fn interp_local(pts: &[(f64, f64)], cum: &[f64], s_target: f64) -> (f64, f64) {
    if s_target <= cum[0] {
        return pts[0];
    }
    let last = cum.len() - 1;
    if s_target >= cum[last] {
        return pts[last];
    }
    for i in 0..last {
        if cum[i] <= s_target && s_target <= cum[i + 1] {
            let span = cum[i + 1] - cum[i];
            if span <= 1e-9 {
                return pts[i];
            }
            let frac = (s_target - cum[i]) / span;
            return (
                pts[i].0 + (pts[i + 1].0 - pts[i].0) * frac,
                pts[i].1 + (pts[i + 1].1 - pts[i].1) * frac,
            );
        }
    }
    pts[last]
}

fn slice_local_polyline(
    pts: &[(f64, f64)],
    cum: &[f64],
    s0: f64,
    s1: f64,
) -> Vec<(f64, f64)> {
    if s1 <= s0 + 0.05 || pts.len() < 2 {
        return Vec::new();
    }
    let mut out = vec![interp_local(pts, cum, s0)];
    for i in 1..(pts.len() - 1) {
        if s0 + 0.05 < cum[i] && cum[i] < s1 - 0.05 {
            out.push(pts[i]);
        }
    }
    out.push(interp_local(pts, cum, s1));
    out
}

/// Stream normalized `road_pavement` GeoJSON directly from `drcog_pavement_polygons.json`
/// to `out_path` for `tippecanoe`, avoiding 327 MiB Python dict allocation & `json.dump`.
pub fn write_pavement_geojson_from_file(
    pavement_path: &str,
    out_path: &str,
    layer_name: &str,
    min_zoom: u8,
    max_zoom: u8,
) -> Result<usize, String> {
    let out_file =
        File::create(out_path).map_err(|e| format!("Failed to create {}: {}", out_path, e))?;
    let mut w = BufWriter::with_capacity(1024 * 1024, out_file);

    w.write_all(b"{\"type\":\"FeatureCollection\",\"features\":[")
        .map_err(|e| e.to_string())?;

    let mut count = 0usize;
    stream_pavement_features(pavement_path, |feat| {
        let Some(pave_kind) = normalize_pave_kind(&feat.properties) else {
            return Ok(());
        };
        let Some(ref geom) = feat.geometry else {
            return Ok(());
        };
        if matches!(geom, RawPavementGeom::Other) {
            return Ok(());
        }
        if count > 0 {
            w.write_all(b",").map_err(|e| e.to_string())?;
        }
        write!(
            w,
            "{{\"type\":\"Feature\",\"properties\":{{\"pave_kind\":\"{}\"}},\"tippecanoe\":{{\"layer\":\"{}\",\"minzoom\":{},\"maxzoom\":{}}},\"geometry\":",
            pave_kind, layer_name, min_zoom, max_zoom
        )
        .map_err(|e| e.to_string())?;

        match geom {
            RawPavementGeom::Polygon(rings) => {
                w.write_all(b"{\"type\":\"Polygon\",\"coordinates\":")
                    .map_err(|e| e.to_string())?;
                serde_json::to_writer(&mut w, rings).map_err(|e| e.to_string())?;
                w.write_all(b"}}").map_err(|e| e.to_string())?;
            }
            RawPavementGeom::MultiPolygon(polys) => {
                w.write_all(b"{\"type\":\"MultiPolygon\",\"coordinates\":")
                    .map_err(|e| e.to_string())?;
                serde_json::to_writer(&mut w, polys).map_err(|e| e.to_string())?;
                w.write_all(b"}}").map_err(|e| e.to_string())?;
            }
            RawPavementGeom::Other => unreachable!(),
        }
        count += 1;
        Ok(())
    })?;

    w.write_all(b"]}").map_err(|e| e.to_string())?;
    w.flush().map_err(|e| e.to_string())?;
    Ok(count)
}
