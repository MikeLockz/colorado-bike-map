use crate::geo::EARTH_RADIUS_METERS;
use crate::graph::RoutingGraph;
use crate::weights::{
    compute_edge_cost, compute_edge_quality, RouteWeights, FLAG_ARTERIAL_ADJACENT,
    FLAG_BICYCLES_PROHIBITED, FLAG_CROSSING_MAJOR, FLAG_CROSSING_MAJOR_INTERSECTION,
    FLAG_EBIKE_PROHIBITED,
};
use rustc_hash::FxHashMap;
use std::cmp::Ordering;
use std::collections::BinaryHeap;
use std::f64::consts::PI;

#[derive(Debug, Clone)]
pub struct RouteSegment {
    pub leg_index: usize,
    pub coords: [[f64; 2]; 2],
    pub infra_type: String,
    pub name: String,
    pub length: f64,
    pub multiplier: f64,
    pub bikestress: String,
    pub offstreet_type: String,
    pub bicycles_allowed: String,
    pub ebike_allowed: String,
    pub grade_pct: f32,
    pub elevation_gain_m: f32,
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

#[derive(Debug, Clone)]
pub struct RouteLeg {
    pub leg_index: usize,
    pub segment_start: usize,
    pub segment_end: usize,
    pub distance_meters: f64,
    pub total_weight: f64,
    pub start_snap_dist_meters: f64,
    pub end_snap_dist_meters: f64,
}

#[derive(Debug, Clone)]
pub struct RouteResult {
    pub segments: Vec<RouteSegment>,
    pub legs: Vec<RouteLeg>,
    pub total_length_meters: f64,
    pub total_weight: f64,
    pub start_node_dist_meters: f64,
    pub end_node_dist_meters: f64,
}

#[derive(Debug, Clone)]
pub enum RouteError {
    NoNode { point_index: usize },
    SnapTooFar {
        point_index: usize,
        snap_distance_meters: f64,
    },
    NoPath,
}

#[derive(Copy, Clone)]
struct HeapItem {
    f_score: f64,
    g_score: f64,
    node: u32,
}

impl PartialEq for HeapItem {
    fn eq(&self, other: &Self) -> bool {
        self.f_score.to_bits() == other.f_score.to_bits() && self.node == other.node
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
        // Min-heap by f_score, tie-break by node id
        other
            .f_score
            .total_cmp(&self.f_score)
            .then_with(|| other.node.cmp(&self.node))
    }
}

#[inline]
fn heuristic_meters(
    u_lat: f64,
    u_lon: f64,
    t_lat: f64,
    t_lon: f64,
    cos_t_phi: f64,
    scale: f64,
) -> f64 {
    let d_phi = (u_lat - t_lat).to_radians();
    let d_lam = (u_lon - t_lon).to_radians();
    let sin_dp = (d_phi * 0.5).sin();
    let sin_dl = (d_lam * 0.5).sin();
    let a = sin_dp * sin_dp + cos_t_phi * u_lat.to_radians().cos() * sin_dl * sin_dl;
    if a >= 1.0 {
        return scale * PI;
    }
    if a <= 0.0 {
        return 0.0;
    }
    scale * 2.0 * a.sqrt().atan2((1.0 - a).sqrt())
}

pub fn astar_edge_path(
    graph: &RoutingGraph,
    source: u32,
    target: u32,
    weights: &RouteWeights,
) -> Option<Vec<usize>> {
    if source == target {
        return Some(Vec::new());
    }

    let min_mult = weights.min_edge_multiplier();
    let t_lat = graph.node_lat[target as usize];
    let t_lon = graph.node_lon[target as usize];
    let cos_t_phi = t_lat.to_radians().cos();
    let scale = EARTH_RADIUS_METERS * min_mult;

    let mut heap: BinaryHeap<HeapItem> = BinaryHeap::with_capacity(1024);
    // Maps node -> (best_g, parent_node, edge_index)
    let mut visited: FxHashMap<u32, (f64, u32, u32)> =
        FxHashMap::with_capacity_and_hasher(4096, Default::default());

    let h0 = if min_mult > 0.0 {
        heuristic_meters(
            graph.node_lat[source as usize],
            graph.node_lon[source as usize],
            t_lat,
            t_lon,
            cos_t_phi,
            scale,
        )
    } else {
        0.0
    };

    visited.insert(source, (0.0, u32::MAX, u32::MAX));
    heap.push(HeapItem {
        f_score: h0,
        g_score: 0.0,
        node: source,
    });

    while let Some(HeapItem { g_score, node: u, .. }) = heap.pop() {
        if u == target {
            // Reconstruct edge indices
            let mut rev_edges = Vec::new();
            let mut cur = target;
            while cur != source {
                let &(_, parent, edge_idx) = visited.get(&cur)?;
                rev_edges.push(edge_idx as usize);
                cur = parent;
            }
            rev_edges.reverse();
            return Some(rev_edges);
        }

        if let Some(&(best_g, _, _)) = visited.get(&u) {
            if g_score > best_g {
                continue;
            }
        }

        let start_idx = graph.adj_offsets[u as usize] as usize;
        let end_idx = graph.adj_offsets[u as usize + 1] as usize;
        for edge_idx in start_idx..end_idx {
            let e = &graph.edges[edge_idx];
            let (_, edge_cost) = compute_edge_cost(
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
                weights,
            );
            let tentative_g = g_score + edge_cost;
            let v = e.target;

            let is_better = match visited.get(&v) {
                Some(&(prev_g, _, _)) => tentative_g < prev_g,
                None => true,
            };
            if is_better {
                visited.insert(v, (tentative_g, u, edge_idx as u32));
                let h = if min_mult > 0.0 {
                    heuristic_meters(
                        graph.node_lat[v as usize],
                        graph.node_lon[v as usize],
                        t_lat,
                        t_lon,
                        cos_t_phi,
                        scale,
                    )
                } else {
                    0.0
                };
                heap.push(HeapItem {
                    f_score: tentative_g + h,
                    g_score: tentative_g,
                    node: v,
                });
            }
        }
    }

    None
}

pub fn route_through_points(
    graph: &RoutingGraph,
    points: &[(f64, f64)],
    weights: &RouteWeights,
    max_snap_distance_meters: f64,
) -> Result<RouteResult, RouteError> {
    if points.len() < 2 {
        return Err(RouteError::NoPath);
    }

    let mut snapped: Vec<(u32, f64)> = Vec::with_capacity(points.len());
    for (idx, &(lat, lon)) in points.iter().enumerate() {
        let Some((nid, dist)) = graph.find_nearest_node(lat, lon) else {
            return Err(RouteError::NoNode {
                point_index: idx + 1,
            });
        };
        if dist > max_snap_distance_meters {
            return Err(RouteError::SnapTooFar {
                point_index: idx + 1,
                snap_distance_meters: dist,
            });
        }
        snapped.push((nid, dist));
    }

    let mut segments = Vec::new();
    let mut legs = Vec::with_capacity(snapped.len().saturating_sub(1));
    let mut total_length = 0.0;
    let mut total_weight = 0.0;

    for (leg_index, leg) in snapped.windows(2).enumerate() {
        let src = leg[0].0;
        let dst = leg[1].0;
        let edge_indices = astar_edge_path(graph, src, dst, weights).ok_or(RouteError::NoPath)?;
        let segment_start = segments.len();
        let mut leg_length = 0.0;
        let mut leg_weight = 0.0;
        for edge_idx in edge_indices {
            let e = &graph.edges[edge_idx];
            let (multiplier, cost) = compute_edge_cost(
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
                weights,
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
            leg_length += e.length;
            leg_weight += cost;
            total_length += e.length;
            total_weight += cost;
            let raw_start_e = graph
                .node_elevation_m
                .get(e.source as usize)
                .copied()
                .unwrap_or(f32::NAN);
            let raw_end_e = graph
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
            let bike_route_name = graph
                .bike_route_names
                .get(e.bike_route_name_id as usize)
                .cloned()
                .unwrap_or_default();
            segments.push(RouteSegment {
                leg_index,
                coords: [
                    [
                        graph.node_lat[e.source as usize],
                        graph.node_lon[e.source as usize],
                    ],
                    [
                        graph.node_lat[e.target as usize],
                        graph.node_lon[e.target as usize],
                    ],
                ],
                infra_type: e.infra_type.as_str().to_string(),
                name: graph.names[e.name_id as usize].clone(),
                length: e.length,
                multiplier,
                bikestress: graph.bikestress_strings[e.bikestress_id as usize].clone(),
                offstreet_type: graph.offstreet_strings[e.offstreet_type_id as usize].clone(),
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
                grade_pct: e.grade_pct,
                elevation_gain_m: e.elevation_gain_m,
                start_elevation_m,
                end_elevation_m,
                bike_route_network: e.bike_route_code.as_str().to_string(),
                bike_route_name,
                quality: quality_tier.as_str().to_string(),
                quality_color: quality_tier.color_hex().to_string(),
                speed_mph: e.speed_mph,
                arterial_adjacent: (e.flags & FLAG_ARTERIAL_ADJACENT) != 0,
                crossing_major_roads,
            });
        }
        let segment_end = segments.len();
        legs.push(RouteLeg {
            leg_index,
            segment_start,
            segment_end,
            distance_meters: leg_length,
            total_weight: leg_weight,
            start_snap_dist_meters: leg[0].1,
            end_snap_dist_meters: leg[1].1,
        });
    }

    Ok(RouteResult {
        segments,
        legs,
        total_length_meters: total_length,
        total_weight,
        start_node_dist_meters: snapped.first().map(|s| s.1).unwrap_or(0.0),
        end_node_dist_meters: snapped.last().map(|s| s.1).unwrap_or(0.0),
    })
}
