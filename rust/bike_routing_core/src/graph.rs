use crate::geo::{haversine_distance, point_to_segment_distance};
use crate::weights::{
    compute_edge_cost, compute_edge_quality, BikeRouteCode, FacilityCode, InfraType, OffstreetCode,
    RouteWeights, StressCode, FLAG_ARTERIAL_ADJACENT, FLAG_BICYCLES_PROHIBITED,
    FLAG_CROSSING_MAJOR, FLAG_CROSSING_MAJOR_INTERSECTION, FLAG_EBIKE_PROHIBITED,
};
use rustc_hash::FxHashMap;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Edge {
    pub source: u32,
    pub target: u32,
    pub length: f64,
    pub way_id: i64, // -1 means None (synthetic crossing edge)
    pub name_id: u32,
    pub tags_id: u32,
    pub infra_type: InfraType,
    pub facility_code: FacilityCode,
    pub stress_code: StressCode,
    pub offstreet_code: OffstreetCode,
    pub bikestress_id: u16,
    pub facility_type_id: u16,
    pub offstreet_type_id: u16,
    pub flags: u8,
    pub speed_mph: u8,
    pub grade_pct: f32,
    pub elevation_gain_m: f32,
    pub bike_route_code: BikeRouteCode,
    pub bike_route_name_id: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CrossingRecord {
    pub id: i64,
    pub lat: f64,
    pub lon: f64,
    pub crossing_type: String,
    pub description: String,
    pub tags_id: u32,
    pub severity: String,
    pub quality_color: String,
    pub major_road_count: u8,
    pub max_speed_mph: u8,
    pub road_names: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NodeGridIndex {
    pub cell_size: f64,
    pub grid: FxHashMap<(i32, i32), Vec<u32>>,
}

impl NodeGridIndex {
    pub fn build(node_lat: &[f64], node_lon: &[f64], cell_size: f64) -> Self {
        let mut grid: FxHashMap<(i32, i32), Vec<u32>> = FxHashMap::default();
        for i in 0..node_lat.len() {
            let cx = (node_lat[i] / cell_size).floor() as i32;
            let cy = (node_lon[i] / cell_size).floor() as i32;
            grid.entry((cx, cy)).or_default().push(i as u32);
        }
        Self { cell_size, grid }
    }

    pub fn find_nearest(
        &self,
        node_lat: &[f64],
        node_lon: &[f64],
        lat: f64,
        lon: f64,
        max_rings: i32,
    ) -> Option<(u32, f64)> {
        if self.grid.is_empty() {
            return None;
        }
        let cx = (lat / self.cell_size).floor() as i32;
        let cy = (lon / self.cell_size).floor() as i32;
        let lat_step_m = self.cell_size * 111_000.0;
        let lon_step_m = self.cell_size * 111_000.0 * lat.to_radians().cos().max(0.1);
        let min_cell_m = lat_step_m.min(lon_step_m) * 0.99;

        let mut best_node: Option<u32> = None;
        let mut best_dist = f64::INFINITY;

        for ring in 0..=max_rings {
            if best_node.is_some() && ring >= 1 && ((ring - 1) as f64 * min_cell_m) > best_dist {
                return best_node.map(|n| (n, best_dist));
            }
            if ring == 0 {
                if let Some(bucket) = self.grid.get(&(cx, cy)) {
                    for &nid in bucket {
                        let d = haversine_distance(
                            lat,
                            lon,
                            node_lat[nid as usize],
                            node_lon[nid as usize],
                        );
                        if d < best_dist {
                            best_dist = d;
                            best_node = Some(nid);
                        }
                    }
                }
            } else {
                for dx in -ring..=ring {
                    for &cell in &[(cx + dx, cy - ring), (cx + dx, cy + ring)] {
                        if let Some(bucket) = self.grid.get(&cell) {
                            for &nid in bucket {
                                let d = haversine_distance(
                                    lat,
                                    lon,
                                    node_lat[nid as usize],
                                    node_lon[nid as usize],
                                );
                                if d < best_dist {
                                    best_dist = d;
                                    best_node = Some(nid);
                                }
                            }
                        }
                    }
                }
                for dy in (-ring + 1)..ring {
                    for &cell in &[(cx - ring, cy + dy), (cx + ring, cy + dy)] {
                        if let Some(bucket) = self.grid.get(&cell) {
                            for &nid in bucket {
                                let d = haversine_distance(
                                    lat,
                                    lon,
                                    node_lat[nid as usize],
                                    node_lon[nid as usize],
                                );
                                if d < best_dist {
                                    best_dist = d;
                                    best_node = Some(nid);
                                }
                            }
                        }
                    }
                }
            }
        }

        if let Some(n) = best_node {
            if (max_rings as f64 * min_cell_m) > best_dist {
                return Some((n, best_dist));
            }
        }

        // Exact full scan fallback
        let mut exact_best: Option<u32> = None;
        let mut exact_dist = f64::INFINITY;
        for i in 0..node_lat.len() {
            let d = haversine_distance(lat, lon, node_lat[i], node_lon[i]);
            if d < exact_dist {
                exact_dist = d;
                exact_best = Some(i as u32);
            }
        }
        exact_best.map(|n| (n, exact_dist))
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RoutingGraph {
    pub node_lat: Vec<f64>,
    pub node_lon: Vec<f64>,
    pub node_elevation_m: Vec<f32>,
    pub adj_offsets: Vec<u32>,
    pub edges: Vec<Edge>,
    pub in_offsets: Vec<u32>,
    pub in_edge_ids: Vec<u32>,
    pub names: Vec<String>,
    pub bikestress_strings: Vec<String>,
    pub facility_strings: Vec<String>,
    pub offstreet_strings: Vec<String>,
    pub bike_route_names: Vec<String>,
    pub tag_sets: Vec<Vec<(String, String)>>,
    pub node_grid: NodeGridIndex,
    pub crossings: Vec<CrossingRecord>,
}

#[derive(Debug, Clone)]
pub struct InspectedEdge {
    pub name: String,
    pub infra_type: String,
    pub multiplier: f64,
    pub bikestress: String,
    pub facility_type: String,
    pub offstreet_type: String,
    pub bicycles_allowed: String,
    pub ebike_allowed: String,
    pub length: f64,
    pub way_id: Option<i64>,
    pub tags: Vec<(String, String)>,
    pub coords: [[f64; 2]; 2],
    pub distance_to_click_meters: f64,
    pub grade_pct: f32,
    pub elevation_gain_m: f32,
    pub elevation_meters: Option<f32>,
    pub start_elevation_m: Option<f32>,
    pub end_elevation_m: Option<f32>,
    pub bike_route_network: String,
    pub bike_route_name: String,
    pub quality: String,
    pub quality_color: String,
    pub speed_mph: u8,
    pub arterial_adjacent: bool,
    pub crossing_major_roads: u8,
}

impl RoutingGraph {
    #[inline]
    pub fn num_nodes(&self) -> usize {
        self.node_lat.len()
    }

    #[inline]
    pub fn num_edges(&self) -> usize {
        self.edges.len()
    }

    #[inline]
    pub fn out_edges(&self, u: u32) -> &[Edge] {
        let start = self.adj_offsets[u as usize] as usize;
        let end = self.adj_offsets[u as usize + 1] as usize;
        &self.edges[start..end]
    }

    pub fn find_nearest_node(&self, lat: f64, lon: f64) -> Option<(u32, f64)> {
        self.node_grid
            .find_nearest(&self.node_lat, &self.node_lon, lat, lon, 25)
    }

    pub fn inspect_nearest_edge(
        &self,
        lat: f64,
        lon: f64,
        default_weights: &RouteWeights,
    ) -> Option<InspectedEdge> {
        let (nearest_node, _) = self.find_nearest_node(lat, lon)?;

        let mut best_edge_idx: Option<usize> = None;
        let mut min_dist = f64::INFINITY;

        // Outgoing edges
        let out_start = self.adj_offsets[nearest_node as usize] as usize;
        let out_end = self.adj_offsets[nearest_node as usize + 1] as usize;
        for idx in out_start..out_end {
            let e = &self.edges[idx];
            let d = point_to_segment_distance(
                lat,
                lon,
                self.node_lat[e.source as usize],
                self.node_lon[e.source as usize],
                self.node_lat[e.target as usize],
                self.node_lon[e.target as usize],
            );
            if d < min_dist {
                min_dist = d;
                best_edge_idx = Some(idx);
            }
        }

        // Incoming edges
        let in_start = self.in_offsets[nearest_node as usize] as usize;
        let in_end = self.in_offsets[nearest_node as usize + 1] as usize;
        for &eid in &self.in_edge_ids[in_start..in_end] {
            let idx = eid as usize;
            let e = &self.edges[idx];
            let d = point_to_segment_distance(
                lat,
                lon,
                self.node_lat[e.source as usize],
                self.node_lon[e.source as usize],
                self.node_lat[e.target as usize],
                self.node_lon[e.target as usize],
            );
            if d < min_dist {
                min_dist = d;
                best_edge_idx = Some(idx);
            }
        }

        let e = &self.edges[best_edge_idx?];
        let (multiplier, _) = compute_edge_cost(
            e.infra_type,
            e.facility_code,
            e.stress_code,
            e.offstreet_code,
            e.flags,
            e.way_id,
            e.length,
            e.grade_pct as f64,
            e.bike_route_code,
            e.speed_mph,
            default_weights,
        );
        let quality_tier = compute_edge_quality(
            e.infra_type,
            e.facility_code,
            e.stress_code,
            e.offstreet_code,
            e.flags,
            e.speed_mph,
        );
        let crossing_major_roads = if (e.flags & FLAG_CROSSING_MAJOR_INTERSECTION) != 0 {
            2
        } else if (e.flags & FLAG_CROSSING_MAJOR) != 0 {
            1
        } else {
            0
        };

        let raw_start_e = self
            .node_elevation_m
            .get(e.source as usize)
            .copied()
            .unwrap_or(f32::NAN);
        let raw_end_e = self
            .node_elevation_m
            .get(e.target as usize)
            .copied()
            .unwrap_or(f32::NAN);
        let start_elevation_m = if raw_start_e.is_finite() {
            Some(raw_start_e)
        } else {
            None
        };
        let end_elevation_m = if raw_end_e.is_finite() {
            Some(raw_end_e)
        } else {
            None
        };
        let elevation_meters = match (start_elevation_m, end_elevation_m) {
            (Some(a), Some(b)) => Some((a + b) * 0.5),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        };
        let bike_route_name = self
            .bike_route_names
            .get(e.bike_route_name_id as usize)
            .cloned()
            .unwrap_or_default();

        Some(InspectedEdge {
            name: self.names[e.name_id as usize].clone(),
            infra_type: e.infra_type.as_str().to_string(),
            multiplier,
            bikestress: self.bikestress_strings[e.bikestress_id as usize].clone(),
            facility_type: self.facility_strings[e.facility_type_id as usize].clone(),
            offstreet_type: self.offstreet_strings[e.offstreet_type_id as usize].clone(),
            bicycles_allowed: if (e.flags & FLAG_BICYCLES_PROHIBITED) != 0 {
                "No".to_string()
            } else {
                "Yes".to_string()
            },
            ebike_allowed: if (e.flags & FLAG_EBIKE_PROHIBITED) != 0 {
                "No".to_string()
            } else {
                "Yes".to_string()
            },
            length: e.length,
            way_id: if e.way_id >= 0 { Some(e.way_id) } else { None },
            tags: self.tag_sets[e.tags_id as usize].clone(),
            coords: [
                [
                    self.node_lat[e.source as usize],
                    self.node_lon[e.source as usize],
                ],
                [
                    self.node_lat[e.target as usize],
                    self.node_lon[e.target as usize],
                ],
            ],
            distance_to_click_meters: min_dist,
            grade_pct: e.grade_pct,
            elevation_gain_m: e.elevation_gain_m,
            elevation_meters,
            start_elevation_m,
            end_elevation_m,
            bike_route_network: e.bike_route_code.as_str().to_string(),
            bike_route_name,
            quality: quality_tier.as_str().to_string(),
            quality_color: quality_tier.color_hex().to_string(),
            speed_mph: e.speed_mph,
            arterial_adjacent: (e.flags & FLAG_ARTERIAL_ADJACENT) != 0,
            crossing_major_roads,
        })
    }
}
