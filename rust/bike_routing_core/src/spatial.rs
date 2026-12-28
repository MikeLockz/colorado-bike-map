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
