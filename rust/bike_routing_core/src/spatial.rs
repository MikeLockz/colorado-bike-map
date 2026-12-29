use crate::geo::{
    bearing_difference_undirected, get_segment_bearing, point_to_segment_distance,
};
use rustc_hash::FxHashMap;

pub const PEDESTRIAN_ONLY_TYPES: &[&str] = &[
    "Sidewalk",
    "Pedestrian Path",
    "Pedestrian Overpass",
    "Pedestrian Underpass",
    "Plaza Path",
];

#[derive(Debug, Clone)]
pub struct StressSegment {
    pub lat1: f64,
    pub lon1: f64,
    pub lat2: f64,
    pub lon2: f64,
    pub bearing: f64,
    pub priority: i32,
    pub stress: String,
    pub facility: String,
}

#[derive(Debug, Clone)]
pub struct OffstreetSegment {
    pub lat1: f64,
    pub lon1: f64,
    pub lat2: f64,
    pub lon2: f64,
    pub bearing: f64,
    pub priority: i32,
    pub facility: String,
    pub bicycles: String,
    pub ebike: String,
}

#[inline]
fn cell_key(lat: f64, lon: f64, cell_size: f64) -> (i32, i32) {
    // Matches Python's int(lat / cell_size), int(lon / cell_size) truncation toward zero.
    ((lat / cell_size) as i32, (lon / cell_size) as i32)
}

#[inline]
fn valid_segment(lat1: f64, lon1: f64, lat2: f64, lon2: f64) -> bool {
    (-90.0..=90.0).contains(&lat1)
        && (-180.0..=180.0).contains(&lon1)
        && (-90.0..=90.0).contains(&lat2)
        && (-180.0..=180.0).contains(&lon2)
        && (lat1 - lat2).abs() <= 0.05
        && (lon1 - lon2).abs() <= 0.05
}

pub struct StressSpatialIndex {
    cell_size: f64,
    segments: Vec<StressSegment>,
    grid: FxHashMap<(i32, i32), Vec<u32>>,
}

impl StressSpatialIndex {
    pub fn new(cell_size: f64) -> Self {
        Self {
            cell_size,
            segments: Vec::new(),
            grid: FxHashMap::default(),
        }
    }

    pub fn add_segment(
        &mut self,
        lat1: f64,
        lon1: f64,
        lat2: f64,
        lon2: f64,
        priority: i32,
        stress: String,
        facility: String,
    ) {
        if !valid_segment(lat1, lon1, lat2, lon2) {
            return;
        }
        let min_lat = lat1.min(lat2);
        let max_lat = lat1.max(lat2);
        let min_lon = lon1.min(lon2);
        let max_lon = lon1.max(lon2);

        let (sx, sy) = cell_key(min_lat, min_lon, self.cell_size);
        let (ex, ey) = cell_key(max_lat, max_lon, self.cell_size);
        if (ex - sx) > 50 || (ey - sy) > 50 {
            return;
        }

        let bearing = get_segment_bearing(lat1, lon1, lat2, lon2);
        let seg_idx = self.segments.len() as u32;
        self.segments.push(StressSegment {
            lat1,
            lon1,
            lat2,
            lon2,
            bearing,
            priority,
            stress,
            facility,
        });

        for x in sx..=ex {
            for y in sy..=ey {
                self.grid.entry((x, y)).or_default().push(seg_idx);
            }
        }
    }

    pub fn match_stress_for_edge(
        &self,
        lat_u: f64,
        lon_u: f64,
        lat_v: f64,
        lon_v: f64,
    ) -> (&str, &str) {
        let mid_lat = (lat_u + lat_v) * 0.5;
        let mid_lon = (lon_u + lon_v) * 0.5;
        let osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v);
        let (cx, cy) = cell_key(mid_lat, mid_lon, self.cell_size);

        let mut best_stress: &str = "None";
        let mut best_stress_prio: i32 = 999_999;
        let mut best_stress_dist: f64 = 15.0;

        let mut best_facility: &str = "None";
        let mut best_facility_prio: i32 = 999_999;
        let mut best_facility_dist: f64 = 15.0;

        let mut checked: Vec<u32> = Vec::with_capacity(32);

        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = self.grid.get(&(cx + dx, cy + dy)) {
                    for &seg_idx in bucket {
                        if checked.contains(&seg_idx) {
                            continue;
                        }
                        checked.push(seg_idx);

                        let seg = &self.segments[seg_idx as usize];
                        if bearing_difference_undirected(osm_bearing, seg.bearing) > 30.0 {
                            continue;
                        }
                        let dist = point_to_segment_distance(
                            mid_lat, mid_lon, seg.lat1, seg.lon1, seg.lat2, seg.lon2,
                        );
                        if dist > 15.0 {
                            continue;
                        }
                        if seg.stress != "None"
                            && (seg.priority < best_stress_prio
                                || (seg.priority == best_stress_prio && dist < best_stress_dist))
                        {
                            best_stress_prio = seg.priority;
                            best_stress_dist = dist;
                            best_stress = seg.stress.as_str();
                        }
                        if seg.facility != "None"
                            && (seg.priority < best_facility_prio
                                || (seg.priority == best_facility_prio
                                    && dist < best_facility_dist))
                        {
                            best_facility_prio = seg.priority;
                            best_facility_dist = dist;
                            best_facility = seg.facility.as_str();
                        }
                    }
                }
            }
        }

        (best_stress, best_facility)
    }

    /// Return the strongest Boulder-style `Crossing Enhanced - Type A..E` letter near `(lat, lon)`.
    pub fn match_enhanced_crossing_near(
        &self,
        lat: f64,
        lon: f64,
        max_dist_meters: f64,
    ) -> Option<&'static str> {
        let (cx, cy) = cell_key(lat, lon, self.cell_size);
        let mut checked: Vec<u32> = Vec::with_capacity(16);
        let mut best_rank: u8 = 0;
        let mut best_dist: f64 = max_dist_meters + 1.0;
        let mut best_letter: Option<&'static str> = None;

        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = self.grid.get(&(cx + dx, cy + dy)) {
                    for &seg_idx in bucket {
                        if checked.contains(&seg_idx) {
                            continue;
                        }
                        checked.push(seg_idx);
                        let seg = &self.segments[seg_idx as usize];
                        let (rank, letter) = match seg.facility.as_str() {
                            "Crossing Enhanced - Type E" => (5, "E"),
                            "Crossing Enhanced - Type D" => (4, "D"),
                            "Crossing Enhanced - Type B" => (3, "B"),
                            "Crossing Enhanced - Type C" => (2, "C"),
                            "Crossing Enhanced - Type A" => (1, "A"),
                            _ => continue,
                        };
                        let dist = point_to_segment_distance(
                            lat, lon, seg.lat1, seg.lon1, seg.lat2, seg.lon2,
                        );
                        if dist > max_dist_meters {
                            continue;
                        }
                        if rank > best_rank || (rank == best_rank && dist < best_dist) {
                            best_rank = rank;
                            best_dist = dist;
                            best_letter = Some(letter);
                        }
                    }
                }
            }
        }
        best_letter
    }

    pub fn has_nearby_facility(
        &self,
        lat_u: f64,
        lon_u: f64,
        lat_v: f64,
        lon_v: f64,
        target_facility: &str,
        max_dist_meters: f64,
        bearing_tolerance: f64,
    ) -> bool {
        let mid_lat = (lat_u + lat_v) * 0.5;
        let mid_lon = (lon_u + lon_v) * 0.5;
        let osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v);
        let (cx, cy) = cell_key(mid_lat, mid_lon, self.cell_size);
        let mut checked: Vec<u32> = Vec::with_capacity(16);

        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = self.grid.get(&(cx + dx, cy + dy)) {
                    for &seg_idx in bucket {
                        let seg = &self.segments[seg_idx as usize];
                        if seg.facility != target_facility {
                            continue;
                        }
                        if checked.contains(&seg_idx) {
                            continue;
                        }
                        checked.push(seg_idx);
                        if bearing_difference_undirected(osm_bearing, seg.bearing)
                            > bearing_tolerance
                        {
                            continue;
                        }
                        let dist = point_to_segment_distance(
                            mid_lat, mid_lon, seg.lat1, seg.lon1, seg.lat2, seg.lon2,
                        );
                        if dist <= max_dist_meters {
                            return true;
                        }
                    }
                }
            }
        }
        false
    }
}

pub struct OffstreetSpatialIndex {
    cell_size: f64,
    segments: Vec<OffstreetSegment>,
    grid: FxHashMap<(i32, i32), Vec<u32>>,
}

impl OffstreetSpatialIndex {
    pub fn new(cell_size: f64) -> Self {
        Self {
            cell_size,
            segments: Vec::new(),
            grid: FxHashMap::default(),
        }
    }

    pub fn add_segment(
        &mut self,
        lat1: f64,
        lon1: f64,
        lat2: f64,
        lon2: f64,
        priority: i32,
        facility: String,
        bicycles: String,
        ebike: String,
    ) {
        if !valid_segment(lat1, lon1, lat2, lon2) {
            return;
        }
        let min_lat = lat1.min(lat2);
        let max_lat = lat1.max(lat2);
        let min_lon = lon1.min(lon2);
        let max_lon = lon1.max(lon2);

        let (sx, sy) = cell_key(min_lat, min_lon, self.cell_size);
        let (ex, ey) = cell_key(max_lat, max_lon, self.cell_size);
        if (ex - sx) > 50 || (ey - sy) > 50 {
            return;
        }

        let bearing = get_segment_bearing(lat1, lon1, lat2, lon2);
        let seg_idx = self.segments.len() as u32;
        self.segments.push(OffstreetSegment {
            lat1,
            lon1,
            lat2,
            lon2,
            bearing,
            priority,
            facility,
            bicycles,
            ebike,
        });

        for x in sx..=ex {
            for y in sy..=ey {
                self.grid.entry((x, y)).or_default().push(seg_idx);
            }
        }
    }

    pub fn match_offstreet_for_edge(
        &self,
        lat_u: f64,
        lon_u: f64,
        lat_v: f64,
        lon_v: f64,
    ) -> (&str, &str, &str) {
        let mid_lat = (lat_u + lat_v) * 0.5;
        let mid_lon = (lon_u + lon_v) * 0.5;
        let osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v);
        let (cx, cy) = cell_key(mid_lat, mid_lon, self.cell_size);

        let mut best_seg: Option<&OffstreetSegment> = None;
        let mut best_is_ped_only: u8 = 2;
        let mut best_prio: i32 = 999_999;
        let mut best_dist: f64 = f64::INFINITY;
        let mut checked: Vec<u32> = Vec::with_capacity(32);

        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = self.grid.get(&(cx + dx, cy + dy)) {
                    for &seg_idx in bucket {
                        if checked.contains(&seg_idx) {
                            continue;
                        }
                        checked.push(seg_idx);

                        let seg = &self.segments[seg_idx as usize];
                        if bearing_difference_undirected(osm_bearing, seg.bearing) > 30.0 {
                            continue;
                        }
                        let dist = point_to_segment_distance(
                            mid_lat, mid_lon, seg.lat1, seg.lon1, seg.lat2, seg.lon2,
                        );
                        if dist > 15.0 {
                            continue;
                        }
                        let is_ped_only: u8 = if PEDESTRIAN_ONLY_TYPES.contains(&seg.facility.as_str()) {
                            1
                        } else {
                            0
                        };
                        if is_ped_only < best_is_ped_only
                            || (is_ped_only == best_is_ped_only
                                && (seg.priority < best_prio
                                    || (seg.priority == best_prio && dist < best_dist)))
                        {
                            best_is_ped_only = is_ped_only;
                            best_prio = seg.priority;
                            best_dist = dist;
                            best_seg = Some(seg);
                        }
                    }
                }
            }
        }

        if let Some(seg) = best_seg {
            let fac = seg.facility.as_str();
            if PEDESTRIAN_ONLY_TYPES.contains(&fac) {
                return (fac, "Yes", "Yes");
            }
            return (fac, seg.bicycles.as_str(), seg.ebike.as_str());
        }
        ("None", "Yes", "Yes")
    }
}

#[derive(Debug, Clone)]
pub struct RoadwaySegment {
    pub lat1: f64,
    pub lon1: f64,
    pub lat2: f64,
    pub lon2: f64,
    pub bearing: f64,
    pub speed_mph: u8,
    pub is_major: bool,
    pub is_high_stress_arterial: bool,
    pub layer: i32,
    pub corridor: String,
    pub display_name: String,
}

#[derive(Debug, Clone)]
pub struct CrossingRoadContext {
    pub major_road_count: u8,
    pub max_speed_mph: u8,
    pub road_names: Vec<String>,
}

pub struct RoadwaySpatialIndex {
    cell_size: f64,
    segments: Vec<RoadwaySegment>,
    grid: FxHashMap<(i32, i32), Vec<u32>>,
}

impl RoadwaySpatialIndex {
    pub fn new(cell_size: f64) -> Self {
        Self {
            cell_size,
            segments: Vec::new(),
            grid: FxHashMap::default(),
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn add_segment(
        &mut self,
        lat1: f64,
        lon1: f64,
        lat2: f64,
        lon2: f64,
        speed_mph: u8,
        is_major: bool,
        is_high_stress_arterial: bool,
        layer: i32,
        corridor: String,
        display_name: String,
    ) {
        if !valid_segment(lat1, lon1, lat2, lon2) {
            return;
        }
        let min_lat = lat1.min(lat2);
        let max_lat = lat1.max(lat2);
        let min_lon = lon1.min(lon2);
        let max_lon = lon1.max(lon2);

        let (sx, sy) = cell_key(min_lat, min_lon, self.cell_size);
        let (ex, ey) = cell_key(max_lat, max_lon, self.cell_size);
        if (ex - sx) > 50 || (ey - sy) > 50 {
            return;
        }

        let bearing = get_segment_bearing(lat1, lon1, lat2, lon2);
        let seg_idx = self.segments.len() as u32;
        self.segments.push(RoadwaySegment {
            lat1,
            lon1,
            lat2,
            lon2,
            bearing,
            speed_mph,
            is_major,
            is_high_stress_arterial,
            layer,
            corridor,
            display_name,
        });

        for x in sx..=ex {
            for y in sy..=ey {
                self.grid.entry((x, y)).or_default().push(seg_idx);
            }
        }
    }

    /// Find the highest-speed parallel roadway within 24m on the same layer.
    /// Returns `(max_speed_mph, is_high_stress_arterial)`.
    pub fn match_parallel_roadway(
        &self,
        lat_u: f64,
        lon_u: f64,
        lat_v: f64,
        lon_v: f64,
        edge_layer: i32,
    ) -> (u8, bool) {
        let mid_lat = (lat_u + lat_v) * 0.5;
        let mid_lon = (lon_u + lon_v) * 0.5;
        let osm_bearing = get_segment_bearing(lat_u, lon_u, lat_v, lon_v);
        let (cx, cy) = cell_key(mid_lat, mid_lon, self.cell_size);

        let mut max_speed: u8 = 0;
        let mut arterial_adj = false;
        let mut checked: Vec<u32> = Vec::with_capacity(32);

        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = self.grid.get(&(cx + dx, cy + dy)) {
                    for &seg_idx in bucket {
                        if checked.contains(&seg_idx) {
                            continue;
                        }
                        checked.push(seg_idx);

                        let seg = &self.segments[seg_idx as usize];
                        if seg.layer != edge_layer {
                            continue;
                        }
                        if bearing_difference_undirected(osm_bearing, seg.bearing) > 30.0 {
                            continue;
                        }
                        let dist = point_to_segment_distance(
                            mid_lat, mid_lon, seg.lat1, seg.lon1, seg.lat2, seg.lon2,
                        );
                        if dist > 24.0 {
                            continue;
                        }
                        if seg.speed_mph > max_speed {
                            max_speed = seg.speed_mph;
                        }
                        if seg.is_high_stress_arterial {
                            arterial_adj = true;
                        }
                    }
                }
            }
        }

        (max_speed, arterial_adj)
    }

    /// Classify the crossing / intersection context at `(lat, lon)` on `edge_layer`.
    /// Requires the point to sit within 18m of a major road before checking for a second
    /// distinct intersecting major corridor within 42m (handles divided carriageways).
    pub fn classify_crossing_context(
        &self,
        lat: f64,
        lon: f64,
        edge_layer: i32,
    ) -> CrossingRoadContext {
        let (cx, cy) = cell_key(lat, lon, self.cell_size);
        let mut checked: Vec<u32> = Vec::with_capacity(48);

        let mut close_major_hits: Vec<(&RoadwaySegment, f64)> = Vec::new();
        let mut wide_major_hits: Vec<(&RoadwaySegment, f64)> = Vec::new();
        let mut max_speed: u8 = 0;

        for dx in -1..=1 {
            for dy in -1..=1 {
                if let Some(bucket) = self.grid.get(&(cx + dx, cy + dy)) {
                    for &seg_idx in bucket {
                        if checked.contains(&seg_idx) {
                            continue;
                        }
                        checked.push(seg_idx);

                        let seg = &self.segments[seg_idx as usize];
                        if seg.layer != edge_layer {
                            continue;
                        }
                        let dist =
                            point_to_segment_distance(lat, lon, seg.lat1, seg.lon1, seg.lat2, seg.lon2);
                        if dist <= 18.0 && seg.speed_mph > max_speed {
                            max_speed = seg.speed_mph;
                        }
                        if seg.is_major && dist <= 42.0 {
                            wide_major_hits.push((seg, dist));
                            if dist <= 18.0 {
                                close_major_hits.push((seg, dist));
                            }
                        }
                    }
                }
            }
        }

        if close_major_hits.is_empty() {
            return CrossingRoadContext {
                major_road_count: 0,
                max_speed_mph: max_speed,
                road_names: Vec::new(),
            };
        }

        // Deduplicate distinct major corridors:
        // First collect corridors directly at the crossing (<= 18m), then check for a second
        // distinct intersecting major corridor within 42m (different normalized name or >= 35 deg angle).
        let mut corridors: Vec<(String, f64, String)> = Vec::new();
        fn add_corridor_if_new(
            corridors: &mut Vec<(String, f64, String)>,
            max_speed: &mut u8,
            seg: &RoadwaySegment,
        ) {
            let key = seg.corridor.clone();
            let already = corridors.iter().any(|(existing_key, existing_bearing, _)| {
                if !key.is_empty() && !existing_key.is_empty() {
                    key == *existing_key
                } else {
                    bearing_difference_undirected(seg.bearing, *existing_bearing) < 35.0
                }
            });
            if !already {
                corridors.push((key, seg.bearing, seg.display_name.clone()));
            }
            if seg.speed_mph > *max_speed {
                *max_speed = seg.speed_mph;
            }
        }

        close_major_hits.sort_by(|a, b| a.1.total_cmp(&b.1));
        for (seg, _) in &close_major_hits {
            add_corridor_if_new(&mut corridors, &mut max_speed, seg);
        }

        wide_major_hits.sort_by(|a, b| a.1.total_cmp(&b.1));
        for (seg, _) in &wide_major_hits {
            if corridors.len() >= 2 {
                break;
            }
            // Require intersecting geometry or a distinct named corridor when using the wider 42m radius
            let is_distinct_cross = corridors.iter().all(|(existing_key, existing_bearing, _)| {
                let diff_name = !seg.corridor.is_empty()
                    && !existing_key.is_empty()
                    && seg.corridor != *existing_key;
                let cross_angle = bearing_difference_undirected(seg.bearing, *existing_bearing) >= 35.0;
                (diff_name && cross_angle)
                    || ((seg.corridor.is_empty() || existing_key.is_empty()) && cross_angle)
            });
            if is_distinct_cross {
                add_corridor_if_new(&mut corridors, &mut max_speed, seg);
            }
        }

        let major_road_count = (corridors.len().min(2)) as u8;
        let mut road_names: Vec<String> = corridors
            .into_iter()
            .map(|(_, _, display)| display)
            .filter(|n| !n.is_empty() && n != "Unnamed Path")
            .collect();
        road_names.sort();
        road_names.dedup();

        CrossingRoadContext {
            major_road_count,
            max_speed_mph: max_speed,
            road_names,
        }
    }
}
