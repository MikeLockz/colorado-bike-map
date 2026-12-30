use crate::classify::{
    bike_edge_direction, compute_is_major_from_tags, effective_roadway_speed_mph,
    get_way_class_and_multiplier, infer_osm_roadway_stress, is_busy_highway_str,
    is_grade_separated_way, is_non_roadway_highway, is_safe_crossing_node, is_unpaved_surface_tag,
    normalize_road_corridor_name, parse_lanes_strict, parse_osm_layer, TravelDirection,
    HW_BUSY_BIT,
};
use crate::elevation::{compute_smoothed_edge_grade, ElevationGrid};
use crate::geo::haversine_distance;
use crate::graph::{CrossingRecord, Edge, NodeGridIndex, RoutingGraph};
use crate::osm_source::{load_osm_files, OsmLoadOptions, OsmWay};
use crate::spatial::{OffstreetSpatialIndex, RoadwaySpatialIndex, StressSpatialIndex};
use crate::weights::{
    compute_crossing_quality, BikeRouteCode, FacilityCode, InfraType, OffstreetCode, RouteWeights,
    StressCode, FLAG_ARTERIAL_ADJACENT, FLAG_BICYCLES_PROHIBITED, FLAG_CROSSING_MAJOR,
    FLAG_CROSSING_MAJOR_INTERSECTION, FLAG_DIVIDED_ARTERIAL_CROSSING, FLAG_EBIKE_PROHIBITED,
    FLAG_FOUR_LANE, FLAG_IS_MAJOR,
};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use serde::Deserialize;
use std::collections::HashMap;
use std::fs::File;
use std::io::BufReader;
use std::path::Path;

#[derive(Deserialize)]
struct GeoJsonFile {
    #[serde(default)]
    features: Vec<GeoJsonFeature>,
}

#[derive(Deserialize)]
struct GeoJsonFeature {
    geometry: Option<GeoJsonGeometry>,
    #[serde(default)]
    properties: HashMap<String, serde_json::Value>,
}

#[derive(Deserialize)]
struct GeoJsonGeometry {
    #[serde(rename = "type")]
    geom_type: String,
    coordinates: serde_json::Value,
}

fn prop_str(props: &HashMap<String, serde_json::Value>, key: &str, default: &str) -> String {
    match props.get(key) {
        Some(serde_json::Value::String(s)) if !s.is_empty() => s.clone(),
        Some(serde_json::Value::Number(n)) => n.to_string(),
        Some(serde_json::Value::Bool(b)) => b.to_string(),
        _ => default.to_string(),
    }
}

fn prop_priority(props: &HashMap<String, serde_json::Value>) -> i32 {
    match props.get("SOURCE_PRIORITY") {
        Some(serde_json::Value::Number(n)) => n.as_i64().unwrap_or(10) as i32,
        Some(serde_json::Value::String(s)) => s.parse::<i32>().unwrap_or(10),
        _ => 10,
    }
}

fn extract_line_paths(geom: &GeoJsonGeometry) -> Vec<Vec<[f64; 2]>> {
    let mut paths = Vec::new();
    match geom.geom_type.as_str() {
        "LineString" => {
            if let Some(arr) = geom.coordinates.as_array() {
                let mut line = Vec::with_capacity(arr.len());
                for pt in arr {
                    if let Some(coords) = pt.as_array() {
                        if coords.len() >= 2 {
                            if let (Some(lon), Some(lat)) = (coords[0].as_f64(), coords[1].as_f64())
                            {
                                line.push([lon, lat]);
                            }
                        }
                    }
                }
                if line.len() >= 2 {
                    paths.push(line);
                }
            }
        }
        "MultiLineString" => {
            if let Some(lines) = geom.coordinates.as_array() {
                for line_val in lines {
                    if let Some(arr) = line_val.as_array() {
                        let mut line = Vec::with_capacity(arr.len());
                        for pt in arr {
                            if let Some(coords) = pt.as_array() {
                                if coords.len() >= 2 {
                                    if let (Some(lon), Some(lat)) =
                                        (coords[0].as_f64(), coords[1].as_f64())
                                    {
                                        line.push([lon, lat]);
                                    }
                                }
                            }
                        }
                        if line.len() >= 2 {
                            paths.push(line);
                        }
                    }
                }
            }
        }
        _ => {}
    }
    paths
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Orientation {
    NS,
    EW,
}

#[derive(Clone)]
struct PendingEdge {
    u_key: (i64, u8),
    v_key: (i64, u8),
    u_lat: f64,
    u_lon: f64,
    v_lat: f64,
    v_lon: f64,
    length: f64,
    way_id: i64,
    name: String,
    infra_type: InfraType,
    bikestress: String,
    facility_type: String,
    offstreet_type: String,
    flags: u8,
    speed_mph: u8,
    bike_route_code: BikeRouteCode,
    bike_route_name: String,
    is_grade_separated: bool,
    is_unpaved_surface: bool,
    tags_ref: TagsRef,
    keep_existing: bool,
}

fn extract_way_bike_route(tags: &HashMap<String, String>) -> (BikeRouteCode, String) {
    let mut code = tags
        .get("bike_route_network")
        .map(|s| BikeRouteCode::from_str(s))
        .unwrap_or(BikeRouteCode::None);
    if code == BikeRouteCode::None {
        if tags.get("ncn").map(|s| s.eq_ignore_ascii_case("yes")).unwrap_or(false)
            || tags.contains_key("ncn_ref")
        {
            code = BikeRouteCode::Ncn;
        } else if tags.get("rcn").map(|s| s.eq_ignore_ascii_case("yes")).unwrap_or(false)
            || tags.contains_key("rcn_ref")
        {
            code = BikeRouteCode::Rcn;
        } else if tags.get("lcn").map(|s| s.eq_ignore_ascii_case("yes")).unwrap_or(false)
            || tags.contains_key("lcn_ref")
        {
            code = BikeRouteCode::Lcn;
        }
    }
    let name = tags
        .get("bike_route_name")
        .filter(|s| !s.trim().is_empty())
        .or_else(|| tags.get("bike_route_ref").filter(|s| !s.trim().is_empty()))
        .or_else(|| tags.get("ncn_ref").filter(|s| !s.trim().is_empty()))
        .or_else(|| tags.get("rcn_ref").filter(|s| !s.trim().is_empty()))
        .or_else(|| tags.get("lcn_ref").filter(|s| !s.trim().is_empty()))
        .cloned()
        .unwrap_or_default();
    (code, name)
}

#[derive(Clone, Copy)]
enum TagsRef {
    Way(usize),
    Node(i64),
}

struct StringInterner {
    map: FxHashMap<String, usize>,
    items: Vec<String>,
}

impl StringInterner {
    fn new() -> Self {
        Self {
            map: FxHashMap::default(),
            items: Vec::new(),
        }
    }

    fn intern(&mut self, s: &str) -> usize {
        if let Some(&id) = self.map.get(s) {
            return id;
        }
        let id = self.items.len();
        self.items.push(s.to_string());
        self.map.insert(s.to_string(), id);
        id
    }
}

struct Dsu {
    parent: Vec<u32>,
    size: Vec<u32>,
}

impl Dsu {
    fn new(n: usize) -> Self {
        Self {
            parent: (0..n as u32).collect(),
            size: vec![1; n],
        }
    }

    fn find(&mut self, mut x: u32) -> u32 {
        while self.parent[x as usize] != x {
            let p = self.parent[x as usize];
            self.parent[x as usize] = self.parent[p as usize];
            x = p;
        }
        x
    }

    fn union(&mut self, a: u32, b: u32) {
        let ra = self.find(a);
        let rb = self.find(b);
        if ra == rb {
            return;
        }
        if self.size[ra as usize] < self.size[rb as usize] {
            self.parent[ra as usize] = rb;
            self.size[rb as usize] += self.size[ra as usize];
        } else {
            self.parent[rb as usize] = ra;
            self.size[ra as usize] += self.size[rb as usize];
        }
    }
}

pub fn build_graph_from_files(
    osm_files: &[String],
    stress_files: &[String],
    offstreet_files: &[String],
    weights: &RouteWeights,
    elevation_grid_path: Option<&str>,
) -> Result<RoutingGraph, String> {
    // Load OSM, Elevation Grid, Stress GIS, and Offstreet GIS files in parallel.
    let ((osm_res, elev_res), (stress_idx, offstreet_idx)) = rayon::join(
        || {
            rayon::join(
                || load_osm_files(osm_files, OsmLoadOptions::default()),
                || match elevation_grid_path {
                    Some(p) if !p.is_empty() => ElevationGrid::load(p),
                    _ => Ok(None),
                },
            )
        },
        || {
            rayon::join(
                || load_stress_index(stress_files),
                || load_offstreet_index(offstreet_files),
            )
        },
    );

    let osm_ds = osm_res?;
    let node_coords = osm_ds.node_coords;
    let node_tags = osm_ds.node_tags;
    let osm_ways = osm_ds.ways;
    let elevation_grid = elev_res?;

    // Phase 1: Parse node flags, safe crossings, node_highways, and 4-lane ways.
    let mut safe_crossing_nodes: FxHashSet<i64> = FxHashSet::default();
    for (&nid, tags) in &node_tags {
        if is_safe_crossing_node(tags) {
            safe_crossing_nodes.insert(nid);
        }
    }

    let mut node_busy_flags: FxHashMap<i64, u8> = FxHashMap::default();
    let mut four_lane_ways: FxHashSet<i64> = FxHashSet::default();
    let mut four_lane_nodes: FxHashSet<i64> = FxHashSet::default();
    let mut node_to_four_lane_way: FxHashMap<i64, i64> = FxHashMap::default();
    let mut way_orientations: FxHashMap<i64, Orientation> = FxHashMap::default();
    // Map OSM node -> list of (layer, highway_str, lowercase_name) for major/arterial roadways
    // so grade-separated underpasses/overpasses never falsely snap to overhead arterials.
    let mut node_arterial_layers: FxHashMap<i64, Vec<(i32, String, String)>> = FxHashMap::default();
    let mut roadway_idx = RoadwaySpatialIndex::new(0.001);

    for way in &osm_ways {
        let highway_owned = way
            .tags
            .get("highway")
            .map(|s| s.trim().to_ascii_lowercase())
            .unwrap_or_default();
        let highway = highway_owned.as_str();
        if !highway.is_empty() && is_busy_highway_str(highway) {
            for &nid in &way.nodes {
                *node_busy_flags.entry(nid).or_insert(0) |= HW_BUSY_BIT;
            }
        }

        if highway.is_empty()
            || matches!(
                highway,
                "motorway"
                    | "motorway_link"
                    | "trunk"
                    | "trunk_link"
                    | "steps"
                    | "busway"
                    | "construction"
                    | "proposed"
            )
        {
            continue;
        }

        let (lanes, has_explicit_lanes) = parse_lanes_strict(&way.tags);
        let oneway = way.tags.get("oneway").map(|s| s.as_str()).unwrap_or("");
        let is_divided_arterial = matches!(oneway, "yes" | "1" | "true" | "-1")
            && has_explicit_lanes
            && lanes >= 2
            && matches!(
                highway,
                "primary" | "primary_link" | "secondary" | "secondary_link"
            );
        let is_major_way = compute_is_major_from_tags(&way.tags);
        let is_roadway_way = !is_non_roadway_highway(highway);
        let way_speed_mph = if is_roadway_way {
            effective_roadway_speed_mph(&way.tags)
        } else {
            0
        };
        let is_major_corridor = is_major_way
            || lanes >= 4
            || is_divided_arterial
            || way_speed_mph >= 40
            || matches!(
                highway,
                "primary" | "primary_link" | "secondary" | "secondary_link"
            );
        let is_high_stress_arterial = way_speed_mph >= 40
            || (matches!(highway, "primary" | "primary_link")
                && (lanes >= 4 || is_divided_arterial));

        if is_roadway_way
            && (is_major_corridor || is_busy_highway_str(highway) || way_speed_mph >= 30)
        {
            let rd_layer = parse_osm_layer(&way.tags);
            let display_name = way
                .tags
                .get("name")
                .map(|s| s.trim().to_string())
                .unwrap_or_default();
            let corridor = normalize_road_corridor_name(&display_name);
            for pair in way.nodes.windows(2) {
                if let (Some(&(u_lat, u_lon)), Some(&(v_lat, v_lon))) =
                    (node_coords.get(&pair[0]), node_coords.get(&pair[1]))
                {
                    roadway_idx.add_segment(
                        u_lat,
                        u_lon,
                        v_lat,
                        v_lon,
                        way_speed_mph,
                        is_major_corridor,
                        is_high_stress_arterial,
                        rd_layer,
                        &corridor,
                        &display_name,
                    );
                }
            }
        }

        if is_major_corridor {
            let art_layer = parse_osm_layer(&way.tags);
            let art_name = way
                .tags
                .get("name")
                .map(|s| s.trim().to_ascii_lowercase())
                .unwrap_or_default();
            for &nid in &way.nodes {
                node_arterial_layers.entry(nid).or_default().push((
                    art_layer,
                    highway.to_string(),
                    art_name.clone(),
                ));
            }
        }

        if lanes >= 4 || is_divided_arterial {
            four_lane_ways.insert(way.id);
            for &nid in &way.nodes {
                four_lane_nodes.insert(nid);
                node_to_four_lane_way.entry(nid).or_insert(way.id);
            }

            let mut min_lat = f64::INFINITY;
            let mut max_lat = f64::NEG_INFINITY;
            let mut min_lon = f64::INFINITY;
            let mut max_lon = f64::NEG_INFINITY;
            let mut count = 0usize;
            for &nid in &way.nodes {
                if let Some(&(lat, lon)) = node_coords.get(&nid) {
                    min_lat = min_lat.min(lat);
                    max_lat = max_lat.max(lat);
                    min_lon = min_lon.min(lon);
                    max_lon = max_lon.max(lon);
                    count += 1;
                }
            }
            let orientation = if count > 0 && (max_lat - min_lat) > (max_lon - min_lon) {
                Orientation::NS
            } else if count > 0 {
                Orientation::EW
            } else {
                Orientation::NS
            };
            way_orientations.insert(way.id, orientation);
        }
    }

    // Inherit signalized crossing safety for four_lane_nodes inside a signalized intersection box
    // (<= 25 m from an OSM highway=traffic_signals node, e.g. divided boulevards where OSM tags
    // traffic_signals on approach stop bars rather than on the carriageway crossing nodes).
    let sig_cell = 0.0005_f64;
    let mut signal_grid: FxHashMap<(i32, i32), Vec<(f64, f64)>> = FxHashMap::default();
    for (&nid, tags) in &node_tags {
        if tags.get("highway").map(|s| s.as_str()) == Some("traffic_signals") {
            if let Some(&(lat, lon)) = node_coords.get(&nid) {
                let ci = (lat / sig_cell).floor() as i32;
                let cj = (lon / sig_cell).floor() as i32;
                signal_grid.entry((ci, cj)).or_default().push((lat, lon));
            }
        }
    }
    if !signal_grid.is_empty() {
        let mut inherited: Vec<i64> = Vec::new();
        for &fnid in &four_lane_nodes {
            if safe_crossing_nodes.contains(&fnid) {
                continue;
            }
            let Some(&(flat, flon)) = node_coords.get(&fnid) else {
                continue;
            };
            let ci = (flat / sig_cell).floor() as i32;
            let cj = (flon / sig_cell).floor() as i32;
            let mx = 111_320.0 * flat.to_radians().cos();
            let mut found = false;
            'sig_search: for di in -1..=1 {
                for dj in -1..=1 {
                    if let Some(pts) = signal_grid.get(&(ci + di, cj + dj)) {
                        for &(slat, slon) in pts {
                            let dx = (flon - slon) * mx;
                            let dy = (flat - slat) * 110_540.0;
                            if (dx * dx + dy * dy).sqrt() <= 25.0 {
                                found = true;
                                break 'sig_search;
                            }
                        }
                    }
                }
            }
            if found {
                inherited.push(fnid);
            }
        }
        for fnid in inherited {
            safe_crossing_nodes.insert(fnid);
        }
    }

    // Phase 2: Chunked parallel way processing + sequential deterministic assembly.
    // Processing ways in chunks of 16,384 keeps all CPU cores busy while bounding
    // peak `PendingEdge` memory to ~8 MiB instead of >1 GiB for millions of edges.
    let mut node_key_to_raw: FxHashMap<(i64, u8), u32> = FxHashMap::default();
    let mut raw_lat: Vec<f64> = Vec::new();
    let mut raw_lon: Vec<f64> = Vec::new();
    let mut raw_elev: Vec<f32> = Vec::new();

    let mut edge_map: FxHashMap<(u32, u32), Edge> = FxHashMap::default();
    let mut name_interner = StringInterner::new();
    let mut stress_interner = StringInterner::new();
    let mut facility_interner = StringInterner::new();
    let mut offstreet_interner = StringInterner::new();
    let mut bike_route_name_interner = StringInterner::new();

    // Pre-seed "None" / "" at index 0 for readability
    stress_interner.intern("None");
    facility_interner.intern("None");
    offstreet_interner.intern("None");
    bike_route_name_interner.intern("");

    // Deduplicate tag sets by Way index or Node id
    let mut tag_sets: Vec<Vec<(String, String)>> = vec![Vec::new()]; // 0 = empty tags
    let mut way_tags_id: FxHashMap<usize, u32> = FxHashMap::default();
    let mut node_tags_id: FxHashMap<i64, u32> = FxHashMap::default();

    const WAY_CHUNK_SIZE: usize = 16_384;
    for (chunk_idx, way_chunk) in osm_ways.chunks(WAY_CHUNK_SIZE).enumerate() {
        let base_way_idx = chunk_idx * WAY_CHUNK_SIZE;
        let per_way_edges: Vec<Vec<PendingEdge>> = way_chunk
            .par_iter()
            .enumerate()
            .map(|(local_idx, way)| {
                let way_idx = base_way_idx + local_idx;
                let mut out = Vec::new();
            let (infra_type, multiplier) = get_way_class_and_multiplier(
                &way.tags,
                weights,
                &way.nodes,
                &safe_crossing_nodes,
                &node_busy_flags,
            );
            let is_four_lane = four_lane_ways.contains(&way.id);
            if (infra_type == InfraType::Blocked || multiplier >= 100_000.0) && !is_four_lane {
                return out;
            }

            let way_name = way
                .tags
                .get("name")
                .map(|s| s.as_str())
                .unwrap_or("Unnamed Path");
            let way_name_lower = way
                .tags
                .get("name")
                .map(|s| s.trim().to_ascii_lowercase())
                .unwrap_or_default();
            let is_major_way = compute_is_major_from_tags(&way.tags);
            let highway_owned = way
                .tags
                .get("highway")
                .map(|s| s.trim().to_ascii_lowercase())
                .unwrap_or_default();
            let highway = highway_owned.as_str();
            let is_roadway = !is_non_roadway_highway(highway);
            let way_speed_mph = if is_roadway {
                effective_roadway_speed_mph(&way.tags)
            } else {
                0
            };
            let way_layer = parse_osm_layer(&way.tags);
            let way_grade_sep = is_grade_separated_way(&way.tags);
            let way_surface = way
                .tags
                .get("surface")
                .map(|s| s.trim().to_ascii_lowercase())
                .unwrap_or_default();
            let way_unpaved = is_unpaved_surface_tag(&way_surface);
            let oneway_raw = way.tags.get("oneway").map(|s| s.as_str()).unwrap_or("");
            let (bike_route_code, bike_route_name) = extract_way_bike_route(&way.tags);

            let needs_layer_isolation = |nid: i64, is_endpoint: bool| -> bool {
                if way_layer == 0 {
                    return false;
                }
                let Some(arts) = node_arterial_layers.get(&nid) else {
                    return false;
                };
                if is_roadway && is_endpoint {
                    // Ground-level portal abutment of the same named road (even if a ramp joins here)
                    if !way_name_lower.is_empty()
                        && arts
                            .iter()
                            .any(|(al, _, an)| *al == 0 && an == &way_name_lower)
                    {
                        return false;
                    }
                    // Elevated non-ramp roadway bridge terminating at a ground-level arterial junction
                    if way_layer > 0
                        && !matches!(
                            highway,
                            "service" | "primary_link" | "secondary_link" | "tertiary_link"
                        )
                        && arts.iter().all(|(al, _, _)| *al == 0)
                    {
                        return false;
                    }
                }
                for (art_layer, art_hw, art_name) in arts {
                    if *art_layer == way_layer {
                        continue;
                    }
                    // Same road transitioning onto/off its own bridge or tunnel portal is valid topology;
                    // two differently named roads of the same highway class are NOT a same-road portal.
                    if is_roadway
                        && ((!way_name_lower.is_empty()
                            && !art_name.is_empty()
                            && way_name_lower == *art_name)
                            || (way_name_lower.is_empty()
                                && art_name.is_empty()
                                && highway == art_hw.as_str()))
                    {
                        continue;
                    }
                    return true;
                }
                false
            };
            let isolated_side_code: u8 = (100 + way_layer.clamp(-50, 50)) as u8;

            if is_four_lane {
                if infra_type != InfraType::Blocked && multiplier < 100_000.0 {
                    for pair in way.nodes.windows(2) {
                        let (u, v) = (pair[0], pair[1]);
                        let (Some(&(u_lat, u_lon)), Some(&(v_lat, v_lon))) =
                            (node_coords.get(&u), node_coords.get(&v))
                        else {
                            continue;
                        };
                        let dist = haversine_distance(u_lat, u_lon, v_lat, v_lon);
                        let (
                            edge_infra,
                            stress_str,
                            facility_str,
                            offstreet_str,
                            flags,
                            edge_speed_mph,
                            direction,
                        ) = classify_edge_segment(
                            u_lat,
                            u_lon,
                            v_lat,
                            v_lon,
                            way,
                            infra_type,
                            is_major_way,
                            is_four_lane,
                            is_roadway,
                            way_speed_mph,
                            way_layer,
                            way_grade_sep,
                            oneway_raw,
                            &stress_idx,
                            &offstreet_idx,
                            &roadway_idx,
                        );

                        let push_edge = |out: &mut Vec<PendingEdge>,
                                         u_key: (i64, u8),
                                         v_key: (i64, u8),
                                         u_lat: f64,
                                         u_lon: f64,
                                         v_lat: f64,
                                         v_lon: f64| {
                            out.push(PendingEdge {
                                u_key,
                                v_key,
                                u_lat,
                                u_lon,
                                v_lat,
                                v_lon,
                                length: dist,
                                way_id: way.id,
                                name: way_name.to_string(),
                                infra_type: edge_infra,
                                bikestress: stress_str.clone(),
                                facility_type: facility_str.clone(),
                                offstreet_type: offstreet_str.clone(),
                                flags,
                                speed_mph: edge_speed_mph,
                                bike_route_code,
                                bike_route_name: bike_route_name.clone(),
                                is_grade_separated: way_grade_sep,
                                is_unpaved_surface: way_unpaved,
                                tags_ref: TagsRef::Way(way_idx),
                                keep_existing: false,
                            });
                        };

                        if matches!(direction, TravelDirection::Both | TravelDirection::Forward) {
                            push_edge(&mut out, (u, 1), (v, 1), u_lat, u_lon, v_lat, v_lon);
                            push_edge(&mut out, (u, 2), (v, 2), u_lat, u_lon, v_lat, v_lon);
                        }
                        if matches!(direction, TravelDirection::Both | TravelDirection::Reverse) {
                            push_edge(&mut out, (v, 1), (u, 1), v_lat, v_lon, u_lat, u_lon);
                            push_edge(&mut out, (v, 2), (u, 2), v_lat, v_lon, u_lat, u_lon);
                        }
                    }
                }

                // Synthetic crossing edges between side1 and side2
                let is_divided_carriageway = matches!(
                    oneway_raw.trim().to_ascii_lowercase().as_str(),
                    "yes" | "1" | "true" | "-1"
                );
                let crossing_name = format!("{} Crossing", way_name);
                for &nid in &way.nodes {
                    let Some(&(n_lat, n_lon)) = node_coords.get(&nid) else {
                        continue;
                    };
                    let crossing_infra = if safe_crossing_nodes.contains(&nid) {
                        InfraType::CrossingSafe
                    } else {
                        InfraType::CrossingUnsafe
                    };
                    let ctx = roadway_idx.classify_crossing_context(n_lat, n_lon, way_layer);
                    let mut flags = FLAG_CROSSING_MAJOR;
                    if ctx.major_road_count >= 2 {
                        flags |= FLAG_CROSSING_MAJOR_INTERSECTION;
                    }
                    if is_divided_carriageway {
                        flags |= FLAG_DIVIDED_ARTERIAL_CROSSING;
                    }
                    // Python's compute_is_major_from_tags(node_tags) fallback for crossing edges
                    if let Some(ntags) = node_tags.get(&nid) {
                        if compute_is_major_from_tags(ntags) {
                            flags |= FLAG_IS_MAJOR;
                        }
                    }
                    let crossing_speed_mph = ctx.max_speed_mph.max(way_speed_mph);
                    for &(s1, s2) in &[(1u8, 2u8), (2u8, 1u8)] {
                        out.push(PendingEdge {
                            u_key: (nid, s1),
                            v_key: (nid, s2),
                            u_lat: n_lat,
                            u_lon: n_lon,
                            v_lat: n_lat,
                            v_lon: n_lon,
                            length: 15.0,
                            way_id: -1,
                            name: crossing_name.clone(),
                            infra_type: crossing_infra,
                            bikestress: "None".to_string(),
                            facility_type: "None".to_string(),
                            offstreet_type: "None".to_string(),
                            flags,
                            speed_mph: crossing_speed_mph,
                            bike_route_code: BikeRouteCode::None,
                            bike_route_name: String::new(),
                            is_grade_separated: false,
                            is_unpaved_surface: false,
                            tags_ref: TagsRef::Node(nid),
                            keep_existing: true,
                        });
                    }
                }
            } else {
                let n_way_nodes = way.nodes.len();
                for (seg_idx, pair) in way.nodes.windows(2).enumerate() {
                    let (u, v) = (pair[0], pair[1]);
                    let (Some(&(u_lat, u_lon)), Some(&(v_lat, v_lon))) =
                        (node_coords.get(&u), node_coords.get(&v))
                    else {
                        continue;
                    };
                    let u_is_endpoint = seg_idx == 0;
                    let v_is_endpoint = seg_idx + 1 == n_way_nodes - 1;
                    let u_side = if needs_layer_isolation(u, u_is_endpoint) {
                        isolated_side_code
                    } else if four_lane_nodes.contains(&u) {
                        let parent_way_id = node_to_four_lane_way[&u];
                        match way_orientations[&parent_way_id] {
                            Orientation::NS => {
                                if v_lon > u_lon {
                                    1
                                } else {
                                    2
                                }
                            }
                            Orientation::EW => {
                                if v_lat > u_lat {
                                    1
                                } else {
                                    2
                                }
                            }
                        }
                    } else {
                        0
                    };
                    let v_side = if needs_layer_isolation(v, v_is_endpoint) {
                        isolated_side_code
                    } else if four_lane_nodes.contains(&v) {
                        let parent_way_id = node_to_four_lane_way[&v];
                        match way_orientations[&parent_way_id] {
                            Orientation::NS => {
                                if u_lon > v_lon {
                                    1
                                } else {
                                    2
                                }
                            }
                            Orientation::EW => {
                                if u_lat > v_lat {
                                    1
                                } else {
                                    2
                                }
                            }
                        }
                    } else {
                        0
                    };

                    let dist = haversine_distance(u_lat, u_lon, v_lat, v_lon);
                    let (
                        edge_infra,
                        stress_str,
                        facility_str,
                        offstreet_str,
                        flags,
                        edge_speed_mph,
                        direction,
                    ) = classify_edge_segment(
                        u_lat,
                        u_lon,
                        v_lat,
                        v_lon,
                        way,
                        infra_type,
                        is_major_way,
                        is_four_lane,
                        is_roadway,
                        way_speed_mph,
                        way_layer,
                        way_grade_sep,
                        oneway_raw,
                        &stress_idx,
                        &offstreet_idx,
                        &roadway_idx,
                    );

                    let u_key = (u, u_side);
                    let v_key = (v, v_side);

                    if matches!(direction, TravelDirection::Both | TravelDirection::Forward) {
                        out.push(PendingEdge {
                            u_key,
                            v_key,
                            u_lat,
                            u_lon,
                            v_lat,
                            v_lon,
                            length: dist,
                            way_id: way.id,
                            name: way_name.to_string(),
                            infra_type: edge_infra,
                            bikestress: stress_str.clone(),
                            facility_type: facility_str.clone(),
                            offstreet_type: offstreet_str.clone(),
                            flags,
                            speed_mph: edge_speed_mph,
                            bike_route_code,
                            bike_route_name: bike_route_name.clone(),
                            is_grade_separated: way_grade_sep,
                            is_unpaved_surface: way_unpaved,
                            tags_ref: TagsRef::Way(way_idx),
                            keep_existing: false,
                        });
                    }
                    if matches!(direction, TravelDirection::Both | TravelDirection::Reverse) {
                        out.push(PendingEdge {
                            u_key: v_key,
                            v_key: u_key,
                            u_lat: v_lat,
                            u_lon: v_lon,
                            v_lat: u_lat,
                            v_lon: u_lon,
                            length: dist,
                            way_id: way.id,
                            name: way_name.to_string(),
                            infra_type: edge_infra,
                            bikestress: stress_str,
                            facility_type: facility_str,
                            offstreet_type: offstreet_str,
                            flags,
                            speed_mph: edge_speed_mph,
                            bike_route_code,
                            bike_route_name: bike_route_name.clone(),
                            is_grade_separated: way_grade_sep,
                            is_unpaved_surface: way_unpaved,
                            tags_ref: TagsRef::Way(way_idx),
                            keep_existing: false,
                        });
                    }
                }
            }

                out
            })
            .collect();

        for way_edges in per_way_edges {
            for pe in way_edges {
                let (u, elev_u) = if let Some(&id) = node_key_to_raw.get(&pe.u_key) {
                    (id, raw_elev[id as usize])
                } else {
                    let id = raw_lat.len() as u32;
                    raw_lat.push(pe.u_lat);
                    raw_lon.push(pe.u_lon);
                    let elev = elevation_grid
                        .as_ref()
                        .and_then(|g| g.sample(pe.u_lat, pe.u_lon))
                        .unwrap_or(f32::NAN);
                    raw_elev.push(elev);
                    node_key_to_raw.insert(pe.u_key, id);
                    (id, elev)
                };
                let (v, elev_v) = if let Some(&id) = node_key_to_raw.get(&pe.v_key) {
                    (id, raw_elev[id as usize])
                } else {
                    let id = raw_lat.len() as u32;
                    raw_lat.push(pe.v_lat);
                    raw_lon.push(pe.v_lon);
                    let elev = elevation_grid
                        .as_ref()
                        .and_then(|g| g.sample(pe.v_lat, pe.v_lon))
                        .unwrap_or(f32::NAN);
                    raw_elev.push(elev);
                    node_key_to_raw.insert(pe.v_key, id);
                    (id, elev)
                };

                if pe.keep_existing && edge_map.contains_key(&(u, v)) {
                    continue;
                }

                let tags_id = match pe.tags_ref {
                    TagsRef::Way(w_idx) => *way_tags_id.entry(w_idx).or_insert_with(|| {
                        let t = &osm_ways[w_idx].tags;
                        if t.is_empty() {
                            0
                        } else {
                            let id = tag_sets.len() as u32;
                            let mut pairs: Vec<(String, String)> =
                                t.iter().map(|(k, v)| (k.clone(), v.clone())).collect();
                            pairs.sort_by(|a, b| a.0.cmp(&b.0));
                            tag_sets.push(pairs);
                            id
                        }
                    }),
                    TagsRef::Node(nid) => *node_tags_id.entry(nid).or_insert_with(|| {
                        if let Some(tags) = node_tags.get(&nid) {
                            if tags.is_empty() {
                                0
                            } else {
                                let id = tag_sets.len() as u32;
                                let mut pairs: Vec<(String, String)> =
                                    tags.iter().map(|(k, v)| (k.clone(), v.clone())).collect();
                                pairs.sort_by(|a, b| a.0.cmp(&b.0));
                                tag_sets.push(pairs);
                                id
                            }
                        } else {
                            0
                        }
                    }),
                };

                let name_id = name_interner.intern(&pe.name) as u32;
                let bikestress_id = stress_interner.intern(&pe.bikestress) as u16;
                let facility_type_id = facility_interner.intern(&pe.facility_type) as u16;
                let offstreet_type_id = offstreet_interner.intern(&pe.offstreet_type) as u16;
                let bike_route_name_id = bike_route_name_interner.intern(&pe.bike_route_name) as u32;

                let is_crossing = matches!(
                    pe.infra_type,
                    InfraType::CrossingSafe | InfraType::CrossingUnsafe
                );
                let offstreet_code = OffstreetCode::from_str(&pe.offstreet_type);
                let is_paved_separated_path = (pe.infra_type == InfraType::SeparatedPath
                    || offstreet_code.is_multiuse())
                    && pe.offstreet_type != "Soft Surface Trail"
                    && !pe.is_unpaved_surface;
                let (grade_pct, elevation_gain_m) = compute_smoothed_edge_grade(
                    elev_u,
                    elev_v,
                    pe.length,
                    is_crossing,
                    pe.is_grade_separated,
                    is_paved_separated_path,
                );

                let edge = Edge {
                    source: u,
                    target: v,
                    length: pe.length,
                    way_id: pe.way_id,
                    name_id,
                    tags_id,
                    infra_type: pe.infra_type,
                    facility_code: FacilityCode::from_str(&pe.facility_type),
                    stress_code: StressCode::from_str(&pe.bikestress),
                    offstreet_code,
                    bikestress_id,
                    facility_type_id,
                    offstreet_type_id,
                    flags: pe.flags,
                    speed_mph: pe.speed_mph,
                    grade_pct,
                    elevation_gain_m,
                    bike_route_code: pe.bike_route_code,
                    bike_route_name_id,
                };
                edge_map.insert((u, v), edge);
            }
        }
    }

    // Free large OSM ways and GIS indices as soon as edge assembly completes.
    drop(osm_ways);
    drop(offstreet_idx);
    drop(elevation_grid);
    drop(node_arterial_layers);
    drop(node_busy_flags);
    drop(way_orientations);
    drop(node_to_four_lane_way);
    drop(four_lane_ways);
    drop(way_tags_id);

    // Build crossings list (mirrors get_crossings in backend/app.py)
    let mut crossings = Vec::new();
    for (&nid, tags) in &node_tags {
        let highway = tags.get("highway").map(|s| s.as_str()).unwrap_or("");
        if highway == "crossing" || highway == "traffic_signals" {
            let is_safe = safe_crossing_nodes.contains(&nid);
            if four_lane_nodes.contains(&nid) || is_safe {
                let Some(&(n_lat, n_lon)) = node_coords.get(&nid) else {
                    continue;
                };
                let crossing_val = tags.get("crossing").map(|s| s.as_str()).unwrap_or("");
                let ts_val = tags
                    .get("traffic_signals")
                    .map(|s| s.as_str())
                    .unwrap_or("");
                // Only classify as bike_signal when OSM explicitly tags a bicycle-specific signal
                // OR when a signalized crossing matches an explicitly ground-verified bike signal.
                const VERIFIED_BIKE_SIGNAL_INTERSECTIONS: &[(f64, f64, f64)] = &[
                    (40.019194, -105.279034, 25.0), // 13th St & Spruce St (Boulder)
                    (40.016138, -105.277974, 25.0), // 13th St & Canyon Blvd (Boulder)
                ];
                let has_signal = highway == "traffic_signals"
                    || matches!(
                        crossing_val,
                        "traffic_signals" | "toucan" | "pelican" | "pegasus" | "controlled"
                    )
                    || tags.get("crossing:signals").map(|s| s.as_str()) == Some("yes")
                    || tags.get("crossing:signals:pedestrian").map(|s| s.as_str()) == Some("yes");
                let is_verified_bike_signal = has_signal
                    && VERIFIED_BIKE_SIGNAL_INTERSECTIONS.iter().any(|&(vlat, vlon, vrad)| {
                        let dx = (n_lon - vlon) * 111_320.0 * vlat.to_radians().cos();
                        let dy = (n_lat - vlat) * 110_540.0;
                        (dx * dx + dy * dy).sqrt() <= vrad
                    });
                let has_explicit_bike_signal = crossing_val == "toucan"
                    || matches!(ts_val, "cyclist_crossing" | "bicycle_crossing")
                    || tags.get("crossing:signals:bicycle").map(|s| s.as_str()) == Some("yes")
                    || tags.get("traffic_signals:bicycle").map(|s| s.as_str()) == Some("yes")
                    || tags.get("bicycle:signal").map(|s| s.as_str()) == Some("yes")
                    || tags.get("signal:bicycle").map(|s| s.as_str()) == Some("yes")
                    || is_verified_bike_signal;
                let flash = tags
                    .get("flashing_lights")
                    .map(|s| s.as_str())
                    .unwrap_or("");
                let has_flash = matches!(flash, "yes" | "button");
                let enhanced = stress_idx
                    .as_ref()
                    .and_then(|s| s.match_enhanced_crossing_near(n_lat, n_lon, 18.0));

                let (crossing_type, description): (&str, String) = if is_safe {
                    if has_explicit_bike_signal {
                        ("bike_signal", "Dedicated Bike Signal".to_string())
                    } else if has_signal {
                        let desc = if enhanced == Some("E") {
                            "Signalized Crossing (Enhanced Type E)".to_string()
                        } else {
                            "Signalized Crossing (Stop Light)".to_string()
                        };
                        ("stop_light", desc)
                    } else if has_flash || enhanced == Some("D") || enhanced == Some("E") {
                        let desc = match enhanced {
                            Some("E") => "Hybrid Beacon Crossing (HAWK · Type E)".to_string(),
                            Some("D") => "Flashing Beacon Crossing (RRFB · Type D)".to_string(),
                            Some(t) => format!("Flashing Beacon Crossing (Enhanced Type {})", t),
                            None => "Flashing Beacon Crossing".to_string(),
                        };
                        ("flashing_beacon", desc)
                    } else {
                        let desc = match enhanced {
                            Some("B") => "Enhanced Crosswalk · Refuge Island (Type B)".to_string(),
                            Some(t) => format!("Enhanced Marked Crosswalk (Type {})", t),
                            None => "Marked Crosswalk".to_string(),
                        };
                        ("crosswalk", desc)
                    }
                } else {
                    let desc = match enhanced {
                        Some(t) => format!("Enhanced Crosswalk (Type {})", t),
                        None => "Unsignalized Crosswalk".to_string(),
                    };
                    ("crosswalk", desc)
                };

                let tags_id = *node_tags_id.entry(nid).or_insert_with(|| {
                    if tags.is_empty() {
                        0
                    } else {
                        let id = tag_sets.len() as u32;
                        let mut pairs: Vec<(String, String)> =
                            tags.iter().map(|(k, v)| (k.clone(), v.clone())).collect();
                        pairs.sort_by(|a, b| a.0.cmp(&b.0));
                        tag_sets.push(pairs);
                        id
                    }
                });

                let ctx = roadway_idx.classify_crossing_context(n_lat, n_lon, 0);
                let major_road_count = if ctx.major_road_count == 0 && four_lane_nodes.contains(&nid) {
                    1
                } else {
                    ctx.major_road_count
                };
                let quality = compute_crossing_quality(crossing_type, major_road_count, ctx.max_speed_mph);

                crossings.push(CrossingRecord {
                    id: nid,
                    lat: n_lat,
                    lon: n_lon,
                    crossing_type: crossing_type.to_string(),
                    description: description.to_string(),
                    tags_id,
                    severity: quality.as_str().to_string(),
                    quality_color: quality.color_hex().to_string(),
                    major_road_count,
                    max_speed_mph: ctx.max_speed_mph,
                    road_names: ctx.road_names,
                });
            }
        }
    }
    crossings.sort_by_key(|c| c.id);

    // Drop remaining OSM/spatial structures before WCC/Tarjan SCC and CSR allocation.
    drop(node_coords);
    drop(node_tags);
    drop(safe_crossing_nodes);
    drop(four_lane_nodes);
    drop(stress_idx);
    drop(roadway_idx);
    drop(node_tags_id);

    // Filter to largest weakly connected component, then prune dead-end one-way sink/source
    // traps by keeping the largest strongly connected component (when a dominant SCC exists).
    let raw_n = raw_lat.len();
    let mut dsu = Dsu::new(raw_n);
    for &(u, v) in edge_map.keys() {
        dsu.union(u, v);
    }

    let mut comp_counts: FxHashMap<u32, u32> = FxHashMap::default();
    let mut largest_root = 0u32;
    let mut largest_count = 0u32;
    for i in 0..raw_n as u32 {
        let r = dsu.find(i);
        let c = comp_counts.entry(r).or_insert(0);
        *c += 1;
        if *c > largest_count {
            largest_count = *c;
            largest_root = r;
        }
    }

    let mut in_keep: Vec<bool> = (0..raw_n)
        .map(|i| raw_n == 0 || dsu.find(i as u32) == largest_root)
        .collect();
    drop(dsu);
    drop(comp_counts);

    // Iterative Tarjan SCC over the largest WCC using flat CSR adjacency (zero per-node Vecs).
    if raw_n >= 2 && largest_count >= 2 {
        let mut deg: Vec<u32> = vec![0; raw_n + 1];
        for &(u, v) in edge_map.keys() {
            if in_keep[u as usize] && in_keep[v as usize] {
                deg[u as usize + 1] += 1;
            }
        }
        for i in 0..raw_n {
            deg[i + 1] += deg[i];
        }
        let total_adj = deg[raw_n] as usize;
        let adj_off = deg.clone();
        let mut adj_cur = deg;
        let mut adj_to: Vec<u32> = vec![0; total_adj];
        for &(u, v) in edge_map.keys() {
            if in_keep[u as usize] && in_keep[v as usize] {
                let pos = adj_cur[u as usize] as usize;
                adj_to[pos] = v;
                adj_cur[u as usize] += 1;
            }
        }
        drop(adj_cur);

        let mut index_counter: u32 = 0;
        let mut indices: Vec<u32> = vec![u32::MAX; raw_n];
        let mut lowlink: Vec<u32> = vec![0; raw_n];
        let mut on_stack: Vec<bool> = vec![false; raw_n];
        let mut tarjan_stack: Vec<u32> = Vec::new();
        let mut call_stack: Vec<(u32, u32)> = Vec::new();
        let mut best_scc: Vec<u32> = Vec::new();

        for start in 0..raw_n as u32 {
            if !in_keep[start as usize] || indices[start as usize] != u32::MAX {
                continue;
            }
            indices[start as usize] = index_counter;
            lowlink[start as usize] = index_counter;
            index_counter += 1;
            tarjan_stack.push(start);
            on_stack[start as usize] = true;
            call_stack.push((start, adj_off[start as usize]));

            while let Some((v, next_i)) = call_stack.last_mut() {
                let v_val = *v;
                let end_i = adj_off[v_val as usize + 1];
                if *next_i < end_i {
                    let w = adj_to[*next_i as usize];
                    *next_i += 1;
                    if indices[w as usize] == u32::MAX {
                        indices[w as usize] = index_counter;
                        lowlink[w as usize] = index_counter;
                        index_counter += 1;
                        tarjan_stack.push(w);
                        on_stack[w as usize] = true;
                        call_stack.push((w, adj_off[w as usize]));
                    } else if on_stack[w as usize] {
                        lowlink[v_val as usize] = lowlink[v_val as usize].min(indices[w as usize]);
                    }
                } else {
                    if lowlink[v_val as usize] == indices[v_val as usize] {
                        let mut comp = Vec::new();
                        while let Some(w) = tarjan_stack.pop() {
                            on_stack[w as usize] = false;
                            comp.push(w);
                            if w == v_val {
                                break;
                            }
                        }
                        if comp.len() > best_scc.len() {
                            best_scc = comp;
                        }
                    }
                    let finished = v_val;
                    call_stack.pop();
                    if let Some((parent, _)) = call_stack.last() {
                        lowlink[*parent as usize] =
                            lowlink[*parent as usize].min(lowlink[finished as usize]);
                    }
                }
            }
        }

        if best_scc.len() >= 2 && best_scc.len() * 2 >= largest_count as usize {
            in_keep.fill(false);
            for nid in best_scc {
                in_keep[nid as usize] = true;
            }
        }
    }

    // Keep crossing markers aligned with the pruned routable graph nodes
    let mut kept_osm_ids: FxHashSet<i64> = FxHashSet::default();
    for (&(osm_id, _side), &raw_idx) in &node_key_to_raw {
        if in_keep[raw_idx as usize] {
            kept_osm_ids.insert(osm_id);
        }
    }
    crossings.retain(|c| kept_osm_ids.contains(&c.id));

    let kept_node_count = in_keep.iter().filter(|&&b| b).count();
    let mut old_to_new: Vec<u32> = vec![u32::MAX; raw_n];
    let mut node_lat: Vec<f64> = Vec::with_capacity(kept_node_count);
    let mut node_lon: Vec<f64> = Vec::with_capacity(kept_node_count);
    let mut node_elevation_m: Vec<f32> = Vec::with_capacity(kept_node_count);
    for i in 0..raw_n {
        if in_keep[i] {
            let new_id = node_lat.len() as u32;
            old_to_new[i] = new_id;
            node_lat.push(raw_lat[i]);
            node_lon.push(raw_lon[i]);
            node_elevation_m.push(raw_elev[i]);
        }
    }

    let num_nodes = node_lat.len();
    let mut kept_edges: Vec<Edge> = Vec::with_capacity(edge_map.len());
    for (_, mut edge) in edge_map {
        let nu = old_to_new[edge.source as usize];
        let nv = old_to_new[edge.target as usize];
        if nu != u32::MAX && nv != u32::MAX {
            edge.source = nu;
            edge.target = nv;
            kept_edges.push(edge);
        }
    }

    // Sort edges by (source, target) to construct CSR cleanly and deterministically
    kept_edges.sort_unstable_by(|a, b| a.source.cmp(&b.source).then(a.target.cmp(&b.target)));

    let mut adj_offsets: Vec<u32> = vec![0; num_nodes + 1];
    for e in &kept_edges {
        adj_offsets[e.source as usize + 1] += 1;
    }
    for i in 0..num_nodes {
        adj_offsets[i + 1] += adj_offsets[i];
    }

    // Build incoming edge CSR for O(deg) inspect_edge lookup
    let mut in_counts: Vec<u32> = vec![0; num_nodes + 1];
    for e in &kept_edges {
        in_counts[e.target as usize + 1] += 1;
    }
    for i in 0..num_nodes {
        in_counts[i + 1] += in_counts[i];
    }
    let in_offsets = in_counts.clone();
    let mut in_cursor = in_counts;
    let mut in_edge_ids: Vec<u32> = vec![0; kept_edges.len()];
    for (eid, e) in kept_edges.iter().enumerate() {
        let pos = in_cursor[e.target as usize] as usize;
        in_edge_ids[pos] = eid as u32;
        in_cursor[e.target as usize] += 1;
    }

    let node_grid = NodeGridIndex::build(&node_lat, &node_lon, 0.002);

    Ok(RoutingGraph {
        node_lat,
        node_lon,
        node_elevation_m,
        adj_offsets,
        edges: kept_edges,
        in_offsets,
        in_edge_ids,
        names: name_interner.items,
        bikestress_strings: stress_interner.items,
        facility_strings: facility_interner.items,
        offstreet_strings: offstreet_interner.items,
        bike_route_names: bike_route_name_interner.items,
        tag_sets,
        node_grid,
        crossings,
    })
}

#[allow(clippy::too_many_arguments)]
fn classify_edge_segment(
    u_lat: f64,
    u_lon: f64,
    v_lat: f64,
    v_lon: f64,
    way: &OsmWay,
    base_infra: InfraType,
    is_major_way: bool,
    is_four_lane: bool,
    is_roadway: bool,
    way_speed_mph: u8,
    way_layer: i32,
    way_grade_sep: bool,
    oneway_raw: &str,
    stress_idx: &Option<StressSpatialIndex>,
    offstreet_idx: &Option<OffstreetSpatialIndex>,
    roadway_idx: &RoadwaySpatialIndex,
) -> (InfraType, String, String, String, u8, u8, TravelDirection) {
    let mut edge_infra = base_infra;
    let is_crossing = matches!(
        edge_infra,
        InfraType::CrossingSafe | InfraType::CrossingUnsafe
    );
    let is_osm_sidewalk = edge_infra == InfraType::Sidewalk
        || way
            .tags
            .get("footway")
            .map(|s| s.eq_ignore_ascii_case("sidewalk"))
            .unwrap_or(false);

    let has_separate_cycleway = ["cycleway", "cycleway:left", "cycleway:right", "cycleway:both"]
        .iter()
        .any(|k| {
            way.tags
                .get(*k)
                .map(|s| s.trim().eq_ignore_ascii_case("separate"))
                .unwrap_or(false)
        });
    let is_dedicated_cycleway = way
        .tags
        .get("highway")
        .map(|s| s.trim().eq_ignore_ascii_case("cycleway"))
        .unwrap_or(false);

    let (mut stress_str, mut facility_str) = if is_roadway {
        if let Some(ref idx) = stress_idx {
            let (s, f) = idx.match_stress_for_edge(u_lat, u_lon, v_lat, v_lon);
            let mut fac = f.to_string();
            if has_separate_cycleway && fac == "Contra Flow Bike Lane" {
                // When OSM maps the contraflow bikeway as a separate highway=cycleway way,
                // keep the one-way car roadway strictly one-way so southbound routing takes
                // the real separated cycleway instead of riding wrong-way down the car lane.
                fac = "None".to_string();
            } else if !has_separate_cycleway
                && fac != "Contra Flow Bike Lane"
                && matches!(oneway_raw, "yes" | "1" | "true")
                && idx.has_nearby_facility(
                    u_lat,
                    u_lon,
                    v_lat,
                    v_lon,
                    "Contra Flow Bike Lane",
                    15.0,
                    30.0,
                )
            {
                fac = "Contra Flow Bike Lane".to_string();
            }
            (s.to_string(), fac)
        } else {
            ("None".to_string(), "None".to_string())
        }
    } else {
        ("None".to_string(), "None".to_string())
    };

    let (mut offstreet_str, mut bicycles_allowed, mut ebike_allowed) = if let Some(ref idx) = offstreet_idx {
        let (o, b, e) = idx.match_offstreet_for_edge(u_lat, u_lon, v_lat, v_lon);
        (o.to_string(), b.to_string(), e.to_string())
    } else {
        ("None".to_string(), "Yes".to_string(), "Yes".to_string())
    };

    // Dedicated OSM highway=cycleway ways and car roadways must never inherit a downtown
    // "no bikes on sidewalks" prohibition from an adjacent pedestrian Sidewalk GIS segment.
    if (is_dedicated_cycleway || is_roadway)
        && crate::spatial::PEDESTRIAN_ONLY_TYPES.contains(&offstreet_str.as_str())
    {
        offstreet_str = "None".to_string();
        bicycles_allowed = "Yes".to_string();
        ebike_allowed = "Yes".to_string();
    }

    let offstreet_code = OffstreetCode::from_str(&offstreet_str);
    if is_roadway && offstreet_code.is_trail() {
        offstreet_str = "None".to_string();
    }
    if is_roadway && facility_str == "None" && offstreet_str == "On-Street Bike Lane" {
        facility_str = "On-Street Bike Lane".to_string();
    }
    // When OSM omits cycleway tags on a 4-lane roadway (classifying it as SidewalkForced)
    // but authoritative GIS confirms a protected/on-street bike lane, promote to BusyWithLane.
    if is_roadway
        && edge_infra == InfraType::SidewalkForced
        && matches!(
            FacilityCode::from_str(&facility_str),
            FacilityCode::ProtectedBikeLane
                | FacilityCode::SeparatedBikeLane
                | FacilityCode::OnStreetBikeLane
                | FacilityCode::ContraFlowBikeLane
        )
    {
        edge_infra = InfraType::BusyWithLane;
    }
    if is_roadway && stress_str == "None" {
        stress_str = infer_osm_roadway_stress(&way.tags, is_major_way).to_string();
    }

    let mut flags = 0u8;
    if is_major_way {
        flags |= FLAG_IS_MAJOR;
    }
    if is_four_lane {
        flags |= FLAG_FOUR_LANE;
    }
    if bicycles_allowed == "No" {
        flags |= FLAG_BICYCLES_PROHIBITED;
    }
    if ebike_allowed == "No" {
        flags |= FLAG_EBIKE_PROHIBITED;
    }

    let mut edge_speed_mph = way_speed_mph;
    if !is_roadway && is_crossing && !way_grade_sep {
        let mid_lat = (u_lat + v_lat) * 0.5;
        let mid_lon = (u_lon + v_lon) * 0.5;
        let ctx = roadway_idx.classify_crossing_context(mid_lat, mid_lon, way_layer);
        edge_speed_mph = ctx.max_speed_mph;
        if ctx.major_road_count >= 2 {
            flags |= FLAG_CROSSING_MAJOR | FLAG_CROSSING_MAJOR_INTERSECTION;
        } else if ctx.major_road_count == 1 {
            flags |= FLAG_CROSSING_MAJOR;
        }
    } else if !is_roadway && !is_crossing && is_osm_sidewalk && !way_grade_sep {
        let (adj_speed, adj_arterial) =
            roadway_idx.match_parallel_roadway(u_lat, u_lon, v_lat, v_lon, way_layer);
        edge_speed_mph = adj_speed;
        if adj_arterial {
            flags |= FLAG_ARTERIAL_ADJACENT;
        }
    }

    let suppress_sidewalk_trail_promotion =
        is_osm_sidewalk && (flags & FLAG_ARTERIAL_ADJACENT) != 0;
    if suppress_sidewalk_trail_promotion && OffstreetCode::from_str(&offstreet_str).is_trail() {
        // Never promote a sidewalk right next to a major high-speed arterial (e.g. Sheridan / 120th)
        // into a low-stress Multi-Use Path greenway.
        offstreet_str = "None".to_string();
    }

    if !is_roadway
        && !is_crossing
        && !suppress_sidewalk_trail_promotion
        && bicycles_allowed != "No"
        && OffstreetCode::from_str(&offstreet_str).is_trail()
    {
        edge_infra = InfraType::SeparatedPath;
        stress_str = "Low".to_string();
    }

    let direction = bike_edge_direction(&way.tags, &facility_str);
    (
        edge_infra,
        stress_str,
        facility_str,
        offstreet_str,
        flags,
        edge_speed_mph,
        direction,
    )
}

fn load_stress_index(stress_files: &[String]) -> Option<StressSpatialIndex> {
    if stress_files.is_empty() {
        return None;
    }
    let mut idx = StressSpatialIndex::new(0.001);
    let mut loaded_any = false;

    for path in stress_files {
        if path.is_empty() || !Path::new(path).exists() {
            continue;
        }
        let Ok(file) = File::open(path) else {
            continue;
        };
        let Ok(parsed) = serde_json::from_reader::<_, GeoJsonFile>(BufReader::new(file)) else {
            continue;
        };
        loaded_any = true;
        for feat in parsed.features {
            let Some(geom) = feat.geometry else {
                continue;
            };
            let priority = prop_priority(&feat.properties);
            let stress = prop_str(&feat.properties, "BIKESTRESS", "None");
            let facility = prop_str(&feat.properties, "FACILITYTYPE", "None");
            for line in extract_line_paths(&geom) {
                for pair in line.windows(2) {
                    idx.add_segment(
                        pair[0][1],
                        pair[0][0],
                        pair[1][1],
                        pair[1][0],
                        priority,
                        &stress,
                        &facility,
                    );
                }
            }
        }
    }

    if loaded_any {
        Some(idx)
    } else {
        None
    }
}

fn load_offstreet_index(offstreet_files: &[String]) -> Option<OffstreetSpatialIndex> {
    if offstreet_files.is_empty() {
        return None;
    }
    let mut idx = OffstreetSpatialIndex::new(0.001);
    let mut loaded_any = false;

    for path in offstreet_files {
        if path.is_empty() || !Path::new(path).exists() {
            continue;
        }
        let Ok(file) = File::open(path) else {
            continue;
        };
        let Ok(parsed) = serde_json::from_reader::<_, GeoJsonFile>(BufReader::new(file)) else {
            continue;
        };
        loaded_any = true;
        for feat in parsed.features {
            let Some(geom) = feat.geometry else {
                continue;
            };
            let priority = prop_priority(&feat.properties);
            let mut facility = prop_str(&feat.properties, "FACILITYTYPE", "None");
            let bicycles = prop_str(&feat.properties, "BICYCLES", "Yes");
            let ebike = prop_str(&feat.properties, "EBIKE", "Yes");
            let source_trail_type = prop_str(&feat.properties, "SOURCE_TRAIL_TYPE", "")
                .trim()
                .to_ascii_lowercase();
            let source_bat_type = prop_str(&feat.properties, "SOURCE_BAT_TRAILTYPE", "")
                .trim()
                .to_ascii_lowercase();
            // Promote official detached trail sidepaths (e.g. Broomfield Trail, SE Community Loop)
            // so the routing engine conflates them to low-stress separated paths just like the display layer.
            if facility == "Sidewalk"
                && (source_trail_type == "detached sidewalk" || source_bat_type == "trail")
                && !bicycles.eq_ignore_ascii_case("no")
            {
                facility = "Multi-Use Path".to_string();
            }
            for line in extract_line_paths(&geom) {
                for pair in line.windows(2) {
                    idx.add_segment(
                        pair[0][1],
                        pair[0][0],
                        pair[1][1],
                        pair[1][0],
                        priority,
                        &facility,
                        &bicycles,
                        &ebike,
                    );
                }
            }
        }
    }

    if loaded_any {
        Some(idx)
    } else {
        None
    }
}
