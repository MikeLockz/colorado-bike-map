use crate::osm_source::{load_osm_files, OsmLoadOptions};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::HashMap;

fn tag_str<'a>(tags: &'a HashMap<String, String>, key: &str) -> Option<&'a str> {
    tags.get(key).and_then(|s| {
        let trimmed = s.trim();
        if trimmed.is_empty() {
            None
        } else {
            Some(trimmed)
        }
    })
}

fn pt_to_seg_m(px: f64, py: f64, x1: f64, y1: f64, x2: f64, y2: f64) -> f64 {
    let cos_lat = py.to_radians().cos();
    let mx = 111_320.0 * cos_lat;
    let my = 110_540.0;
    let ax = (x1 - px) * mx;
    let ay = (y1 - py) * my;
    let bx = (x2 - px) * mx;
    let by = (y2 - py) * my;
    let dx = bx - ax;
    let dy = by - ay;
    let l2 = dx * dx + dy * dy;
    if l2 <= 1e-9 {
        return ax.hypot(ay);
    }
    let t = (-(ax * dx + ay * dy) / l2).clamp(0.0, 1.0);
    (ax + t * dx).hypot(ay + t * dy)
}

#[derive(Clone, Copy)]
struct OrientedSeg {
    x1: f64,
    y1: f64,
    x2: f64,
    y2: f64,
    tx: f64,
    ty: f64,
}

#[derive(Clone, Copy)]
struct BikeRouteSeg {
    lat1: f64,
    lon1: f64,
    lat2: f64,
    lon2: f64,
    meta_idx: u32,
}

struct BikeRouteMeta {
    network: String,
    name: String,
    rank: u8,
}

#[derive(Clone, Copy)]
struct NamedPathSeg {
    lat1: f64,
    lon1: f64,
    lat2: f64,
    lon2: f64,
    tx: f64,
    ty: f64,
    name_idx: u32,
}

fn format_bike_route_label_rust(raw: &str) -> Option<String> {
    let cleaned: String = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    if cleaned.is_empty() {
        return None;
    }
    let low = cleaned.to_ascii_lowercase();
    if matches!(
        low.as_str(),
        "<null>"
            | "null"
            | "none"
            | "nil"
            | "n/a"
            | "na"
            | "not applicable"
            | "unknown"
            | "unnamed"
            | "unnamed path"
            | "unnamed trail"
            | "unnamed street"
            | "unnamed route"
            | "unnamed road"
            | "tbd"
            | "todo"
            | "test"
            | "temp"
            | "do not add"
            | "do not add to sea"
            | "no name"
            | "noname"
            | "other"
            | "misc"
            | "error"
            | "undefined"
            | "nan"
            | "-"
            | "--"
            | "?"
            | "???"
            | "path"
            | "trail"
            | "bike path"
            | "bike trail"
            | "bikeway"
            | "bike lane"
            | "multi-use path"
            | "multi use path"
            | "shared use path"
            | "shared-use path"
            | "sidewalk"
            | "connector"
            | "spur"
            | "access"
            | "local trail"
            | "regional trail"
            | "neighborhood trail"
            | "park trail"
            | "greenway"
            | "boulder multi-use path"
            | "boulder soft surface trail"
            | "boulder bike lane"
            | "broomfield trail"
            | "broomfield multi-use path"
            | "broomfield soft surface trail"
            | "boulder county trail"
            | "boulder county bikeway"
            | "boulder county soft surface trail"
            | "boulder county multi-use path"
            | "boulder county bikelink"
            | "erie soft surface trail"
            | "jeffco soft surface trail"
            | "jeffco bikeway"
            | "jeffco open space trail"
            | "denver bikeway"
            | "denver park trail"
            | "denver unpaved trail"
            | "westminster trail"
            | "westminster bikeway"
            | "arvada trail"
            | "lakewood trail"
            | "lakewood bikeway"
            | "wheat ridge trail"
            | "erie trail"
            | "adams county trail"
            | "englewood trail"
            | "englewood path"
            | "englewood bike route"
            | "englewood bikeway"
            | "englewood street"
            | "sheridan trail"
            | "sheridan bikeway"
            | "littleton trail"
            | "littleton bikeway"
            | "littleton street"
            | "greenwood village trail"
            | "greenwood village bikeway"
            | "centennial trail"
            | "centennial bikeway"
            | "centennial street"
            | "ssprd trail"
            | "south suburban trail"
            | "arapahoe county trail"
            | "arapahoe county street"
            | "douglas county trail"
            | "highlands ranch trail"
            | "aurora trail"
            | "aurora path"
            | "aurora bikeway"
            | "aurora bike lane"
            | "aurora bike route"
            | "aurora street"
            | "thornton trail"
            | "thornton bikeway"
            | "northglenn trail"
            | "commerce city trail"
            | "brighton trail"
            | "brighton bikeway"
            | "brighton street"
            | "longmont trail"
            | "longmont greenway"
            | "longmont bikeway"
            | "longmont street"
            | "lyons trail"
            | "berthoud trail"
            | "berthoud street"
            | "loveland trail"
            | "loveland bikeway"
            | "loveland street"
            | "larimer county trail"
            | "larimer county road"
            | "weld county trail"
            | "weld county road"
            | "drcog bikeway"
            | "cotrex trail"
            | "connecting sidewalk"
            | "rt12"
            | "equestrian"
            | "golf cart path"
            | "field"
    ) {
        return None;
    }
    if cleaned.contains('\u{fffd}')
        || cleaned.contains("??")
        || cleaned
            .chars()
            .any(|c| matches!(c, '<' | '>' | '{' | '}' | '[' | ']' | '|' | '\\'))
        || cleaned
            .chars()
            .all(|c| c.is_ascii_digit() || matches!(c, '_' | '-' | '#' | '.' | '/' | ' '))
    {
        return None;
    }
    if low.starts_with("unnamed ")
        || low.starts_with("not applicable")
        || low.starts_with("do not add")
        || low.starts_with("n/a ")
        || low.starts_with("null ")
        || low.starts_with("none ")
    {
        return None;
    }
    if (low.ends_with(" multi-use path")
        || low.ends_with(" soft surface trail")
        || low.ends_with(" bike lane")
        || low.ends_with(" bike route"))
        && [
            "broomfield ",
            "boulder ",
            "lafayette ",
            "louisville ",
            "westminster ",
            "arvada ",
            "superior ",
            "erie ",
            "jeffco ",
            "denver ",
            "lakewood ",
            "wheat ridge ",
            "adams county ",
            "englewood ",
            "sheridan ",
            "littleton ",
            "greenwood village ",
            "centennial ",
            "highlands ranch ",
            "arapahoe county ",
            "douglas county ",
            "aurora ",
            "thornton ",
            "northglenn ",
            "commerce city ",
            "brighton ",
            "longmont ",
            "lyons ",
            "berthoud ",
            "loveland ",
            "larimer county ",
            "weld county ",
        ]
        .iter()
        .any(|p| low.starts_with(p))
    {
        return None;
    }
    if cleaned == cleaned.to_uppercase() {
        let cap_word = |tok: &str| -> String {
            match tok.to_ascii_lowercase().as_str() {
                "us" => "US".to_string(),
                "sh" => "SH".to_string(),
                "co" => "CO".to_string(),
                "lobo" => "LoBo".to_string(),
                "nw" => "NW".to_string(),
                "ne" => "NE".to_string(),
                "sw" => "SW".to_string(),
                "se" => "SE".to_string(),
                other => {
                    let mut chars = other.chars();
                    match chars.next() {
                        Some(first) => first.to_uppercase().collect::<String>() + chars.as_str(),
                        None => String::new(),
                    }
                }
            }
        };
        let formatted = cleaned
            .split(' ')
            .map(|tok| {
                if tok.contains('-') {
                    tok.split('-').map(cap_word).collect::<Vec<_>>().join("-")
                } else {
                    cap_word(tok)
                }
            })
            .collect::<Vec<_>>()
            .join(" ");
        return Some(formatted);
    }
    Some(cleaned)
}

fn cell_of(lat: f64, lon: f64, cell_size: f64) -> (i32, i32) {
    (
        (lat / cell_size).floor() as i32,
        (lon / cell_size).floor() as i32,
    )
}

fn index_oriented(
    segs: &mut Vec<OrientedSeg>,
    grid: &mut FxHashMap<(i32, i32), Vec<u32>>,
    cell_size: f64,
    x1: f64,
    y1: f64,
    x2: f64,
    y2: f64,
    tx: f64,
    ty: f64,
) {
    let idx = segs.len() as u32;
    segs.push(OrientedSeg {
        x1,
        y1,
        x2,
        y2,
        tx,
        ty,
    });
    let c1 = cell_of(y1.min(y2), x1.min(x2), cell_size);
    let c2 = cell_of(y1.max(y2), x1.max(x2), cell_size);
    if (c2.0 - c1.0) > 25 || (c2.1 - c1.1) > 25 {
        return;
    }
    for cx in c1.0..=c2.0 {
        for cy in c1.1..=c2.1 {
            grid.entry((cx, cy)).or_default().push(idx);
        }
    }
}

fn is_forbidden_hw(hw: &str) -> bool {
    matches!(hw, "motorway" | "motorway_link")
}

fn is_trunk_hw(hw: &str) -> bool {
    matches!(hw, "trunk" | "trunk_link")
}

fn is_bikeable_road_hw(hw: &str) -> bool {
    matches!(
        hw,
        "trunk"
            | "trunk_link"
            | "primary"
            | "primary_link"
            | "secondary"
            | "secondary_link"
            | "tertiary"
            | "tertiary_link"
            | "unclassified"
            | "residential"
            | "living_street"
            | "service"
    )
}

fn is_named_path_hw(hw: &str) -> bool {
    matches!(hw, "path" | "cycleway" | "footway" | "bridleway")
}

fn bike_route_rank(net: &str) -> u8 {
    match net {
        "lcn" => 1,
        "rcn" => 2,
        "ncn" => 3,
        _ => 0,
    }
}

pub struct OsmDisplayIndex {
    forb_cell_size: f64,
    forbidden_segs: Vec<OrientedSeg>,
    forbidden_grid: FxHashMap<(i32, i32), Vec<u32>>,
    road_segs: Vec<OrientedSeg>,
    road_grid: FxHashMap<(i32, i32), Vec<u32>>,

    route_cell_size: f64,
    route_segs: Vec<BikeRouteSeg>,
    route_grid: FxHashMap<(i32, i32), Vec<u32>>,
    route_metas: Vec<BikeRouteMeta>,

    path_cell_size: f64,
    path_segs: Vec<NamedPathSeg>,
    path_grid: FxHashMap<(i32, i32), Vec<u32>>,
    path_names: Vec<String>,
}

impl OsmDisplayIndex {
    pub fn from_files(osm_files: &[String]) -> Result<Self, String> {
        let mut idx = Self {
            forb_cell_size: 0.002,
            forbidden_segs: Vec::new(),
            forbidden_grid: FxHashMap::default(),
            road_segs: Vec::new(),
            road_grid: FxHashMap::default(),
            route_cell_size: 0.002,
            route_segs: Vec::new(),
            route_grid: FxHashMap::default(),
            route_metas: Vec::new(),
            path_cell_size: 0.001,
            path_segs: Vec::new(),
            path_grid: FxHashMap::default(),
            path_names: Vec::new(),
        };

        let mut seen_forb_ways: FxHashSet<i64> = FxHashSet::default();
        let mut route_meta_intern: FxHashMap<(String, String), u32> = FxHashMap::default();
        let mut path_name_intern: FxHashMap<String, u32> = FxHashMap::default();

        let ds = load_osm_files(
            osm_files,
            OsmLoadOptions {
                include_node_tags: false,
                include_standalone_tagged_nodes: false,
                require_all_files: false,
            },
        )?;

        for el in &ds.ways {
            if el.nodes.len() < 2 {
                continue;
            }

            // 1. Forbidden highway / bikeable road spatial index
            let hw_raw = tag_str(&el.tags, "highway").map(|s| s.to_ascii_lowercase());
            if let Some(ref hw) = hw_raw {
                if seen_forb_ways.insert(el.id) {
                    let toll = tag_str(&el.tags, "toll")
                        .map(|s| s.to_ascii_lowercase())
                        .unwrap_or_default();
                    let bike = tag_str(&el.tags, "bicycle")
                        .map(|s| s.to_ascii_lowercase())
                        .unwrap_or_default();
                    let is_forb = is_forbidden_hw(hw)
                        || matches!(toll.as_str(), "yes" | "lane")
                        || (is_trunk_hw(hw) && bike == "no");
                    let is_road = !is_forb && is_bikeable_road_hw(hw) && bike != "no";
                    if is_forb || is_road {
                        let coords: Vec<(f64, f64)> = el
                            .nodes
                            .iter()
                            .filter_map(|nid| ds.node_coords.get(nid).map(|&(lat, lon)| (lon, lat)))
                            .collect();
                        if coords.len() >= 2 {
                            for pair in coords.windows(2) {
                                let (x1, y1) = pair[0];
                                let (x2, y2) = pair[1];
                                let cos_lat = ((y1 + y2) * 0.5).to_radians().cos();
                                let dx = (x2 - x1) * 111_320.0 * cos_lat;
                                let dy = (y2 - y1) * 110_540.0;
                                let dist = dx.hypot(dy);
                                if dist < 1e-3 {
                                    continue;
                                }
                                if is_forb {
                                    index_oriented(
                                        &mut idx.forbidden_segs,
                                        &mut idx.forbidden_grid,
                                        idx.forb_cell_size,
                                        x1,
                                        y1,
                                        x2,
                                        y2,
                                        dx / dist,
                                        dy / dist,
                                    );
                                } else {
                                    index_oriented(
                                        &mut idx.road_segs,
                                        &mut idx.road_grid,
                                        idx.forb_cell_size,
                                        x1,
                                        y1,
                                        x2,
                                        y2,
                                        dx / dist,
                                        dy / dist,
                                    );
                                }
                            }
                        }
                    }
                }
            }

            // 2. Signed OSM bike route relation index
            if let Some(net_raw) = tag_str(&el.tags, "bike_route_network") {
                let net = net_raw.to_ascii_lowercase();
                let rank = bike_route_rank(&net);
                if rank > 0 {
                    let name = tag_str(&el.tags, "bike_route_name")
                        .unwrap_or("")
                        .to_string();
                    let meta_idx = *route_meta_intern
                        .entry((net.clone(), name.clone()))
                        .or_insert_with(|| {
                            let id = idx.route_metas.len() as u32;
                            idx.route_metas.push(BikeRouteMeta {
                                network: net,
                                name,
                                rank,
                            });
                            id
                        });
                    let coords: Vec<(f64, f64)> = el
                        .nodes
                        .iter()
                        .filter_map(|nid| ds.node_coords.get(nid).map(|&(lat, lon)| (lon, lat)))
                        .collect();
                    for pair in coords.windows(2) {
                        let (lon1, lat1) = pair[0];
                        let (lon2, lat2) = pair[1];
                        let seg_idx = idx.route_segs.len() as u32;
                        idx.route_segs.push(BikeRouteSeg {
                            lat1,
                            lon1,
                            lat2,
                            lon2,
                            meta_idx,
                        });
                        let c1 = cell_of(lat1.min(lat2), lon1.min(lon2), idx.route_cell_size);
                        let c2 = cell_of(lat1.max(lat2), lon1.max(lon2), idx.route_cell_size);
                        if (c2.0 - c1.0) > 25 || (c2.1 - c1.1) > 25 {
                            continue;
                        }
                        for cx in c1.0..=c2.0 {
                            for cy in c1.1..=c2.1 {
                                idx.route_grid.entry((cx, cy)).or_default().push(seg_idx);
                            }
                        }
                    }
                }
            }

            // 3. Named OSM multi-use path index
            if let Some(ref hw) = hw_raw {
                if is_named_path_hw(hw) {
                    let footway = tag_str(&el.tags, "footway")
                        .map(|s| s.to_ascii_lowercase())
                        .unwrap_or_default();
                    let has_crossing = tag_str(&el.tags, "crossing").is_some();
                    if !matches!(footway.as_str(), "crossing" | "sidewalk") && !has_crossing {
                        if let Some(raw_name) = tag_str(&el.tags, "name") {
                            if let Some(norm_name) = format_bike_route_label_rust(raw_name) {
                                let name_idx = *path_name_intern
                                    .entry(norm_name.clone())
                                    .or_insert_with(|| {
                                        let id = idx.path_names.len() as u32;
                                        idx.path_names.push(norm_name);
                                        id
                                    });
                                let coords: Vec<(f64, f64)> = el
                                    .nodes
                                    .iter()
                                    .filter_map(|nid| {
                                        ds.node_coords.get(nid).map(|&(lat, lon)| (lon, lat))
                                    })
                                    .collect();
                                for pair in coords.windows(2) {
                                    let (lon1, lat1) = pair[0];
                                    let (lon2, lat2) = pair[1];
                                    let cos_lat = ((lat1 + lat2) * 0.5).to_radians().cos();
                                    let dx = (lon2 - lon1) * 111_320.0 * cos_lat;
                                    let dy = (lat2 - lat1) * 110_540.0;
                                    let dist = dx.hypot(dy);
                                    if dist < 1e-3 {
                                        continue;
                                    }
                                    let seg_idx = idx.path_segs.len() as u32;
                                    idx.path_segs.push(NamedPathSeg {
                                        lat1,
                                        lon1,
                                        lat2,
                                        lon2,
                                        tx: dx / dist,
                                        ty: dy / dist,
                                        name_idx,
                                    });
                                    let c1 = cell_of(
                                        lat1.min(lat2),
                                        lon1.min(lon2),
                                        idx.path_cell_size,
                                    );
                                    let c2 = cell_of(
                                        lat1.max(lat2),
                                        lon1.max(lon2),
                                        idx.path_cell_size,
                                    );
                                    if (c2.0 - c1.0) > 25 || (c2.1 - c1.1) > 25 {
                                        continue;
                                    }
                                    for cx in c1.0..=c2.0 {
                                        for cy in c1.1..=c2.1 {
                                            idx.path_grid
                                                .entry((cx, cy))
                                                .or_default()
                                                .push(seg_idx);
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        Ok(idx)
    }

    pub fn has_forbidden_segs(&self) -> bool {
        !self.forbidden_segs.is_empty()
    }

    pub fn has_bike_routes(&self) -> bool {
        !self.route_segs.is_empty()
    }

    pub fn has_named_paths(&self) -> bool {
        !self.path_segs.is_empty()
    }

    fn min_aligned_dist(
        &self,
        px: f64,
        py: f64,
        tx: f64,
        ty: f64,
        segs: &[OrientedSeg],
        grid: &FxHashMap<(i32, i32), Vec<u32>>,
        max_dist_m: f64,
        min_alignment: f64,
    ) -> f64 {
        if segs.is_empty() {
            return f64::INFINITY;
        }
        let (cx, cy) = cell_of(py, px, self.forb_cell_size);
        let mut best_d = max_dist_m + 1.0;
        let mut seen: FxHashSet<u32> = FxHashSet::default();
        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = grid.get(&(cx + dx, cy + dy)) {
                    for &idx in bucket {
                        if !seen.insert(idx) {
                            continue;
                        }
                        let s = segs[idx as usize];
                        if (tx * s.tx + ty * s.ty).abs() < min_alignment {
                            continue;
                        }
                        let d = pt_to_seg_m(px, py, s.x1, s.y1, s.x2, s.y2);
                        if d < best_d {
                            best_d = d;
                        }
                    }
                }
            }
        }
        if best_d <= max_dist_m {
            best_d
        } else {
            f64::INFINITY
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn is_line_on_forbidden_highway(
        &self,
        coords: &[[f64; 2]],
        forbidden_dist_m: f64,
        bikeable_road_dist_m: f64,
        on_road_dist_m: f64,
        road_margin_m: f64,
        min_alignment: f64,
        step_m: f64,
        min_forbidden_m: f64,
        min_forbidden_ratio: f64,
        max_on_road_ratio: f64,
    ) -> bool {
        if self.forbidden_segs.is_empty() || coords.len() < 2 {
            return false;
        }
        let mut total_len = 0.0;
        let mut forbidden_len = 0.0;
        let mut on_road_len = 0.0;
        let road_search_m = forbidden_dist_m.max(on_road_dist_m);

        for pair in coords.windows(2) {
            let (x1, y1) = (pair[0][0], pair[0][1]);
            let (x2, y2) = (pair[1][0], pair[1][1]);
            let cos_lat = ((y1 + y2) * 0.5).to_radians().cos();
            let dx = (x2 - x1) * 111_320.0 * cos_lat;
            let dy = (y2 - y1) * 110_540.0;
            let seg_len = dx.hypot(dy);
            if seg_len < 1e-3 {
                continue;
            }
            let tx = dx / seg_len;
            let ty = dy / seg_len;
            let n_steps = ((seg_len / step_m).ceil() as usize).max(1);
            let step_len = seg_len / (n_steps as f64);
            for k in 0..n_steps {
                let tm = (k as f64 + 0.5) / (n_steps as f64);
                let px = x1 + (x2 - x1) * tm;
                let py = y1 + (y2 - y1) * tm;
                let d_forb = self.min_aligned_dist(
                    px,
                    py,
                    tx,
                    ty,
                    &self.forbidden_segs,
                    &self.forbidden_grid,
                    forbidden_dist_m,
                    min_alignment,
                );
                let d_road = self.min_aligned_dist(
                    px,
                    py,
                    tx,
                    ty,
                    &self.road_segs,
                    &self.road_grid,
                    road_search_m,
                    min_alignment,
                );
                let is_forb = d_forb <= forbidden_dist_m
                    && (d_road > bikeable_road_dist_m || (d_forb + road_margin_m) < d_road);
                total_len += step_len;
                if is_forb {
                    forbidden_len += step_len;
                } else if d_road <= on_road_dist_m {
                    on_road_len += step_len;
                }
            }
        }
        if total_len <= 0.0 || forbidden_len <= 0.0 {
            return false;
        }
        let on_road_ratio = on_road_len / total_len;
        let forbidden_ratio = forbidden_len / total_len;
        on_road_ratio < max_on_road_ratio
            && (forbidden_len >= min_forbidden_m || forbidden_ratio >= min_forbidden_ratio)
    }

    pub fn filter_forbidden_lines(&self, lines: &[Vec<[f64; 2]>]) -> Vec<bool> {
        if self.forbidden_segs.is_empty() {
            return vec![false; lines.len()];
        }
        lines
            .par_iter()
            .map(|coords| {
                self.is_line_on_forbidden_highway(
                    coords, 22.0, 14.0, 16.0, 3.0, 0.819, 25.0, 20.0, 0.5, 0.25,
                )
            })
            .collect()
    }

    pub fn match_bike_route(&self, lat: f64, lon: f64, max_dist_m: f64) -> Option<(&str, &str, u8)> {
        if self.route_segs.is_empty() {
            return None;
        }
        let (cx, cy) = cell_of(lat, lon, self.route_cell_size);
        let mut best_meta: Option<&BikeRouteMeta> = None;
        let mut best_rank: i32 = -1;
        let mut best_dist: f64 = f64::INFINITY;
        let mut seen: FxHashSet<u32> = FxHashSet::default();

        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = self.route_grid.get(&(cx + dx, cy + dy)) {
                    for &idx in bucket {
                        if !seen.insert(idx) {
                            continue;
                        }
                        let s = self.route_segs[idx as usize];
                        let d = pt_to_seg_m(lon, lat, s.lon1, s.lat1, s.lon2, s.lat2);
                        if d <= max_dist_m {
                            let meta = &self.route_metas[s.meta_idx as usize];
                            let r = meta.rank as i32;
                            if best_meta.is_none()
                                || r > best_rank
                                || (r == best_rank && d < best_dist)
                            {
                                best_rank = r;
                                best_dist = d;
                                best_meta = Some(meta);
                            }
                        }
                    }
                }
            }
        }
        best_meta.map(|m| (m.network.as_str(), m.name.as_str(), m.rank))
    }

    pub fn match_named_path(
        &self,
        coords: &[[f64; 2]],
        max_dist_m: f64,
        min_alignment: f64,
    ) -> Option<String> {
        if self.path_segs.is_empty() || coords.len() < 2 {
            return None;
        }
        let n = coords.len();
        let mut step_idxs = [0usize, n / 4, n / 2, (3 * n) / 4, n.saturating_sub(2)];
        step_idxs.sort_unstable();
        let mut counts: FxHashMap<u32, (u32, usize)> = FxHashMap::default();
        let mut prev_idx: Option<usize> = None;
        let mut sample_ord: usize = 0;

        for i in step_idxs {
            if prev_idx == Some(i) || i + 1 >= n {
                continue;
            }
            prev_idx = Some(i);
            let (lon1, lat1) = (coords[i][0], coords[i][1]);
            let (lon2, lat2) = (coords[i + 1][0], coords[i + 1][1]);
            let mlon = 0.5 * (lon1 + lon2);
            let mlat = 0.5 * (lat1 + lat2);
            let cos_lat = mlat.to_radians().cos();
            let dx = (lon2 - lon1) * 111_320.0 * cos_lat;
            let dy = (lat2 - lat1) * 110_540.0;
            let mag = dx.hypot(dy);
            if mag < 1e-3 {
                continue;
            }
            let tx = dx / mag;
            let ty = dy / mag;
            let (cx, cy) = cell_of(mlat, mlon, self.path_cell_size);
            let mut seen: FxHashSet<u32> = FxHashSet::default();
            let mut best_name_idx: Option<u32> = None;
            let mut best_d = max_dist_m;
            for dcx in -1..=1 {
                for dcy in -1..=1 {
                    if let Some(bucket) = self.path_grid.get(&(cx + dcx, cy + dcy)) {
                        for &idx in bucket {
                            if !seen.insert(idx) {
                                continue;
                            }
                            let s = self.path_segs[idx as usize];
                            if (tx * s.tx + ty * s.ty).abs() < min_alignment {
                                continue;
                            }
                            let d = pt_to_seg_m(mlon, mlat, s.lon1, s.lat1, s.lon2, s.lat2);
                            if d <= best_d {
                                best_d = d;
                                best_name_idx = Some(s.name_idx);
                            }
                        }
                    }
                }
            }
            if let Some(ni) = best_name_idx {
                let ord = sample_ord;
                sample_ord += 1;
                counts
                    .entry(ni)
                    .and_modify(|e| e.0 += 1)
                    .or_insert((1, ord));
            }
        }

        counts
            .into_iter()
            .max_by(|a, b| a.1 .0.cmp(&b.1 .0).then_with(|| b.1 .1.cmp(&a.1 .1)))
            .map(|(ni, _)| self.path_names[ni as usize].clone())
    }
}

#[derive(Clone, Copy)]
struct GridSeg {
    x0: f64,
    y0: f64,
    tx: f64,
    ty: f64,
    seg_len: f64,
}

pub struct BikeRouteSpatialGrid {
    inv_cell: f64,
    cells: FxHashMap<(i32, i32), Vec<GridSeg>>,
    max_seg_len_m: f64,
}

impl BikeRouteSpatialGrid {
    pub fn new(cell_deg: f64) -> Self {
        Self {
            inv_cell: 1.0 / cell_deg,
            cells: FxHashMap::default(),
            max_seg_len_m: 0.0,
        }
    }

    pub fn is_empty(&self) -> bool {
        self.cells.is_empty()
    }

    pub fn add_line(&mut self, line: &[[f64; 2]], step_m: f64) {
        if line.len() < 2 {
            return;
        }
        let cos_lat = line[0][1].to_radians().cos();
        let scale_x = 111_320.0 * cos_lat;
        let inv_cell = self.inv_cell;

        for pair in line.windows(2) {
            let (ax, ay) = (pair[0][0], pair[0][1]);
            let (bx, by) = (pair[1][0], pair[1][1]);
            let dx_m = (bx - ax) * scale_x;
            let dy_m = (by - ay) * 111_320.0;
            let dist = dx_m.hypot(dy_m);
            if dist <= 1e-6 {
                continue;
            }
            let tx = dx_m / dist;
            let ty = dy_m / dist;
            let steps = ((dist / step_m).ceil() as usize).max(1);
            let sub_len = dist / (steps as f64);
            if sub_len > self.max_seg_len_m {
                self.max_seg_len_m = sub_len;
            }
            for k in 0..steps {
                let t0 = (k as f64) / (steps as f64);
                let t1 = ((k + 1) as f64) / (steps as f64);
                let x0 = ax + (bx - ax) * t0;
                let y0 = ay + (by - ay) * t0;
                let x1 = ax + (bx - ax) * t1;
                let y1 = ay + (by - ay) * t1;
                let mx = 0.5 * (x0 + x1);
                let my = 0.5 * (y0 + y1);
                let key = ((mx * inv_cell).floor() as i32, (my * inv_cell).floor() as i32);
                self.cells.entry(key).or_default().push(GridSeg {
                    x0,
                    y0,
                    tx,
                    ty,
                    seg_len: sub_len,
                });
            }
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn has_point_within(
        &self,
        lon: f64,
        lat: f64,
        radius_m: f64,
        cos_lat: f64,
        tx: Option<f64>,
        ty: Option<f64>,
        min_alignment: f64,
        end_slack_m: Option<f64>,
    ) -> bool {
        if self.cells.is_empty() {
            return false;
        }
        let scale_x = 111_320.0 * cos_lat;
        let slack = end_slack_m.unwrap_or(radius_m);
        let search_r = radius_m + 0.5 * self.max_seg_len_m.max(15.0) + slack.max(2.0);
        let r_lat = search_r / 111_320.0;
        let r_lon = if scale_x > 0.0 {
            search_r / scale_x
        } else {
            r_lat
        };
        let inv_cell = self.inv_cell;
        let cx0 = ((lon - r_lon) * inv_cell).floor() as i32;
        let cx1 = ((lon + r_lon) * inv_cell).floor() as i32;
        let cy0 = ((lat - r_lat) * inv_cell).floor() as i32;
        let cy1 = ((lat + r_lat) * inv_cell).floor() as i32;
        let check_align = min_alignment > 0.0 && tx.is_some() && ty.is_some();
        let (txv, tyv) = (tx.unwrap_or(0.0), ty.unwrap_or(0.0));

        for cx in cx0..=cx1 {
            for cy in cy0..=cy1 {
                if let Some(segs) = self.cells.get(&(cx, cy)) {
                    for s in segs {
                        if check_align && (txv * s.tx + tyv * s.ty).abs() < min_alignment {
                            continue;
                        }
                        let vx = (lon - s.x0) * scale_x;
                        let vy = (lat - s.y0) * 111_320.0;
                        let perp = (vx * (-s.ty) + vy * s.tx).abs();
                        if perp > radius_m {
                            continue;
                        }
                        let along = vx * s.tx + vy * s.ty;
                        if -slack <= along && along <= s.seg_len + slack {
                            return true;
                        }
                    }
                }
            }
        }
        false
    }

    #[allow(clippy::too_many_arguments)]
    pub fn clip_line(
        &self,
        line: &[[f64; 2]],
        radius_m: f64,
        sample_step_m: f64,
        min_suppress_m: f64,
        min_keep_m: f64,
        min_alignment: f64,
        end_slack_m: f64,
    ) -> Vec<Vec<[f64; 2]>> {
        if line.len() < 2 {
            return Vec::new();
        }
        if self.cells.is_empty() {
            return vec![line.to_vec()];
        }

        let cos_lat = line[0][1].to_radians().cos();
        let scale_x = 111_320.0 * cos_lat;

        let mut sub_pts: Vec<[f64; 2]> = Vec::with_capacity(line.len() * 2);
        sub_pts.push(line[0]);
        let mut seg_lens: Vec<f64> = Vec::with_capacity(line.len() * 2);
        let mut seg_dirs: Vec<(f64, f64)> = Vec::with_capacity(line.len() * 2);

        for pair in line.windows(2) {
            let (ax, ay) = (pair[0][0], pair[0][1]);
            let (bx, by) = (pair[1][0], pair[1][1]);
            let dx_m = (bx - ax) * scale_x;
            let dy_m = (by - ay) * 111_320.0;
            let dist = dx_m.hypot(dy_m);
            let (tx, ty) = if dist > 1e-6 {
                (dx_m / dist, dy_m / dist)
            } else {
                (0.0, 0.0)
            };
            let n = ((dist / sample_step_m).ceil() as usize).max(1);
            let step_len = dist / (n as f64);
            for k in 1..=n {
                let t = (k as f64) / (n as f64);
                sub_pts.push([ax + (bx - ax) * t, ay + (by - ay) * t]);
                seg_lens.push(step_len);
                seg_dirs.push((tx, ty));
            }
        }

        let n_seg = seg_lens.len();
        let mut covered: Vec<bool> = Vec::with_capacity(n_seg);
        let mut any_covered = false;
        let mut all_covered = true;

        for i in 0..n_seg {
            let a = sub_pts[i];
            let b = sub_pts[i + 1];
            let (dx, dy) = seg_dirs[i];
            let c = self.has_point_within(
                0.5 * (a[0] + b[0]),
                0.5 * (a[1] + b[1]),
                radius_m,
                cos_lat,
                Some(dx),
                Some(dy),
                min_alignment,
                Some(end_slack_m),
            );
            if c {
                any_covered = true;
            } else {
                all_covered = false;
            }
            covered.push(c);
        }

        if all_covered {
            return Vec::new();
        }
        if !any_covered {
            return vec![line.to_vec()];
        }

        let mut keep: Vec<bool> = covered.iter().map(|&c| !c).collect();
        let mut idx = 0usize;
        while idx < n_seg {
            if covered[idx] {
                let mut end_idx = idx;
                let mut run_len = 0.0;
                while end_idx < n_seg && covered[end_idx] {
                    run_len += seg_lens[end_idx];
                    end_idx += 1;
                }
                if run_len < min_suppress_m {
                    for k in idx..end_idx {
                        keep[k] = true;
                    }
                }
                idx = end_idx;
            } else {
                idx += 1;
            }
        }

        let mut runs: Vec<Vec<[f64; 2]>> = Vec::new();
        let mut cur: Vec<[f64; 2]> = Vec::new();
        let mut cur_len = 0.0;

        for (seg_i, &is_kept) in keep.iter().enumerate() {
            let a = sub_pts[seg_i];
            let b = sub_pts[seg_i + 1];
            if is_kept {
                if cur.is_empty() {
                    cur.push(a);
                    cur.push(b);
                    cur_len = seg_lens[seg_i];
                } else {
                    cur.push(b);
                    cur_len += seg_lens[seg_i];
                }
            } else if !cur.is_empty() {
                if cur_len >= min_keep_m {
                    runs.push(std::mem::take(&mut cur));
                } else {
                    cur.clear();
                }
                cur_len = 0.0;
            }
        }
        if !cur.is_empty() && cur_len >= min_keep_m {
            runs.push(cur);
        }
        runs
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::File;
    use std::io::Write;

    #[test]
    fn test_osm_display_index_single_pass_all_three_layers() {
        let tmp = std::env::temp_dir().join("test_osm_display_index.json");
        let sample = serde_json::json!({
            "elements": [
                {"type": "node", "id": 1, "lat": 39.7500, "lon": -105.0000},
                {"type": "node", "id": 2, "lat": 39.7510, "lon": -105.0000},
                {"type": "node", "id": 3, "lat": 39.7500, "lon": -104.9900},
                {"type": "node", "id": 4, "lat": 39.7510, "lon": -104.9900},
                {"type": "way", "id": 100, "nodes": [1, 2], "tags": {"highway": "motorway"}},
                {"type": "way", "id": 101, "nodes": [3, 4], "tags": {
                    "highway": "path",
                    "name": "Cherry Creek Trail",
                    "bike_route_network": "rcn",
                    "bike_route_name": "Cherry Creek Greenway"
                }}
            ]
        });
        let mut f = File::create(&tmp).unwrap();
        write!(f, "{}", sample).unwrap();

        let idx = OsmDisplayIndex::from_files(&[tmp.to_string_lossy().to_string()]).unwrap();
        let _ = std::fs::remove_file(&tmp);

        assert!(idx.has_forbidden_segs());
        assert!(idx.has_bike_routes());
        assert!(idx.has_named_paths());

        let motorway_line = [[-105.0000, 39.7500], [-105.0000, 39.7510]];
        assert!(idx.is_line_on_forbidden_highway(
            &motorway_line, 22.0, 14.0, 16.0, 3.0, 0.819, 25.0, 20.0, 0.5, 0.25
        ));

        let trail_line = [[-104.9900, 39.7500], [-104.9900, 39.7510]];
        assert!(!idx.is_line_on_forbidden_highway(
            &trail_line, 22.0, 14.0, 16.0, 3.0, 0.819, 25.0, 20.0, 0.5, 0.25
        ));

        let br = idx.match_bike_route(39.7505, -104.9900, 30.0).unwrap();
        assert_eq!(br.0, "rcn");
        assert_eq!(br.1, "Cherry Creek Greenway");
        assert_eq!(br.2, 2);

        let np = idx.match_named_path(&trail_line, 12.0, 0.7).unwrap();
        assert_eq!(np, "Cherry Creek Trail");
    }

    #[test]
    fn test_generic_south_denver_path_does_not_mask_named_trail() {
        let tmp = std::env::temp_dir().join("test_osm_display_index_generic_mask.json");
        let sample = serde_json::json!({
            "elements": [
                {"type": "node", "id": 1, "lat": 39.6200, "lon": -105.0100},
                {"type": "node", "id": 2, "lat": 39.6210, "lon": -105.0100},
                {"type": "node", "id": 3, "lat": 39.6200, "lon": -105.01005},
                {"type": "node", "id": 4, "lat": 39.6210, "lon": -105.01005},
                {"type": "way", "id": 200, "nodes": [1, 2], "tags": {
                    "highway": "path",
                    "name": "Englewood Trail"
                }},
                {"type": "way", "id": 201, "nodes": [3, 4], "tags": {
                    "highway": "path",
                    "name": "Mary Carter Greenway"
                }}
            ]
        });
        let mut f = File::create(&tmp).unwrap();
        write!(f, "{}", sample).unwrap();

        let idx = OsmDisplayIndex::from_files(&[tmp.to_string_lossy().to_string()]).unwrap();
        let _ = std::fs::remove_file(&tmp);

        assert!(format_bike_route_label_rust("Englewood Trail").is_none());
        assert!(format_bike_route_label_rust("South Suburban Trail").is_none());
        assert!(format_bike_route_label_rust("Englewood Bike Route").is_none());
        assert!(format_bike_route_label_rust("Aurora Trail").is_none());
        assert!(format_bike_route_label_rust("Thornton Bike Route").is_none());
        assert!(format_bike_route_label_rust("Longmont Trail").is_none());
        assert!(format_bike_route_label_rust("Longmont Greenway").is_none());
        assert!(format_bike_route_label_rust("Loveland Trail").is_none());
        assert!(format_bike_route_label_rust("Larimer County Trail").is_none());
        assert_eq!(
            format_bike_route_label_rust("Mary Carter Greenway").as_deref(),
            Some("Mary Carter Greenway")
        );
        assert_eq!(
            format_bike_route_label_rust("St. Vrain Greenway").as_deref(),
            Some("St. Vrain Greenway")
        );

        let query_line = [[-105.0100, 39.6200], [-105.0100, 39.6210]];
        let np = idx.match_named_path(&query_line, 12.0, 0.7).unwrap();
        assert_eq!(np, "Mary Carter Greenway");
    }

    #[test]
    fn test_bike_route_spatial_grid_clip_parity() {
        let mut grid = BikeRouteSpatialGrid::new(0.00025);
        // Higher-priority segment covering the middle 100m of a 300m line
        grid.add_line(&[[-105.0000, 39.7510], [-105.0000, 39.7520]], 15.0);
        assert!(!grid.is_empty());

        let line = [[-105.0000, 39.7500], [-105.0000, 39.7530]];
        let runs = grid.clip_line(&line, 16.0, 8.0, 20.0, 25.0, 0.65, 2.5);
        assert_eq!(runs.len(), 2, "expected north and south uncovered runs");
    }
}
