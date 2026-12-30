pub mod builder;
pub mod cache;
pub mod classify;
pub mod elevation;
pub mod geo;
pub mod graph;
pub mod minzoom_accel;
pub mod minzoom_solver;
pub mod osm_display_index;
pub mod osm_pipeline_loader;
pub mod osm_source;
pub mod pavement_index;
pub mod router;
pub mod spatial;
pub mod weights;

#[cfg(feature = "python")]
pub mod py_bindings;

#[cfg(test)]
mod tests {
    use crate::classify::{
        bike_edge_direction, compute_is_major_from_tags, get_way_class_and_multiplier,
        normalize_road_corridor_name, parse_maxspeed_mph, TravelDirection, HW_BUSY_BIT,
    };
    use crate::geo::{
        bearing_difference_undirected, get_segment_bearing, haversine_distance,
        point_to_segment_distance,
    };
    use crate::weights::{
        compute_crossing_quality, compute_edge_cost, compute_edge_quality, BikeRouteCode,
        FacilityCode, InfraType, OffstreetCode, QualityTier, RouteWeights, StressCode,
        ARTERIAL_SIGNAL_WAIT_METERS, FLAG_ARTERIAL_ADJACENT, FLAG_CROSSING_MAJOR,
        FLAG_CROSSING_MAJOR_INTERSECTION, FLAG_DIVIDED_ARTERIAL_CROSSING, FLAG_FOUR_LANE,
        FLAG_IS_MAJOR, MAJOR_CROSSING_WAIT_METERS, MAJOR_INTERSECTION_WAIT_METERS,
        MIN_EFFECTIVE_EDGE_MULTIPLIER,
    };
    use rustc_hash::{FxHashMap, FxHashSet};
    use std::collections::HashMap;

    #[test]
    fn test_haversine_boulder_to_broomfield() {
        let d = haversine_distance(40.0085, -105.2435, 39.927, -105.080);
        // ~16.6 km straight-line
        assert!(d > 16_000.0 && d < 17_200.0, "got {}", d);
    }

    #[test]
    fn test_bearing_and_point_to_segment() {
        let b = get_segment_bearing(40.0, -105.25, 40.01, -105.25);
        assert!(b.abs() < 0.1 || (360.0 - b).abs() < 0.1);
        assert!((bearing_difference_undirected(10.0, 190.0) - 0.0).abs() < 1e-6);
        assert!((bearing_difference_undirected(10.0, 100.0) - 90.0).abs() < 1e-6);

        let d = point_to_segment_distance(40.005, -105.25, 40.0, -105.25, 40.01, -105.25);
        assert!(d < 1e-6);
    }

    #[test]
    fn test_min_effective_multiplier_floor() {
        let mut w = RouteWeights::default();
        w.separated_path = 0.1;
        w.stress_low = 0.5;
        w.offstreet_multiuse = 0.3;
        let (mult, cost) = compute_edge_cost(
            InfraType::SeparatedPath,
            FacilityCode::None,
            StressCode::Low,
            OffstreetCode::MultiUsePath,
            0,
            123,
            100.0,
            0.0,
            BikeRouteCode::None,
            0,
            &w,
        );
        assert!((mult - MIN_EFFECTIVE_EDGE_MULTIPLIER).abs() < 1e-9);
        assert!((cost - 100.0 * MIN_EFFECTIVE_EDGE_MULTIPLIER).abs() < 1e-9);
    }

    #[test]
    fn test_divided_arterial_crossing_half_signal_wait() {
        let w = RouteWeights::default();
        let (_, cost_undivided) = compute_edge_cost(
            InfraType::CrossingSafe,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            -1,
            15.0,
            0.0,
            BikeRouteCode::None,
            0,
            &w,
        );
        let (_, cost_divided) = compute_edge_cost(
            InfraType::CrossingSafe,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            FLAG_DIVIDED_ARTERIAL_CROSSING,
            -1,
            15.0,
            0.0,
            BikeRouteCode::None,
            0,
            &w,
        );
        assert!((cost_undivided - (15.0 + ARTERIAL_SIGNAL_WAIT_METERS)).abs() < 1e-9);
        assert!((cost_divided - (15.0 + ARTERIAL_SIGNAL_WAIT_METERS * 0.5)).abs() < 1e-9);
    }

    #[test]
    fn test_way_classification_and_contraflow() {
        let w = RouteWeights::default();
        let safe: FxHashSet<i64> = FxHashSet::default();
        let mut busy: FxHashMap<i64, u8> = FxHashMap::default();
        busy.insert(1, HW_BUSY_BIT);

        let mut tags = HashMap::new();
        tags.insert("highway".to_string(), "footway".to_string());
        tags.insert("footway".to_string(), "crossing".to_string());
        let (infra, _) = get_way_class_and_multiplier(&tags, &w, &[1, 2], &safe, &busy);
        assert_eq!(infra, InfraType::CrossingUnsafe);

        let mut oneway_tags = HashMap::new();
        oneway_tags.insert("highway".to_string(), "primary".to_string());
        oneway_tags.insert("lanes".to_string(), "2".to_string());
        oneway_tags.insert("oneway".to_string(), "yes".to_string());
        assert!(compute_is_major_from_tags(&oneway_tags));
        assert_eq!(
            bike_edge_direction(&oneway_tags, "None"),
            TravelDirection::Forward
        );
        assert_eq!(
            bike_edge_direction(&oneway_tags, "Contra Flow Bike Lane"),
            TravelDirection::Both
        );
    }

    #[test]
    fn test_major_road_facility_cap() {
        let w = RouteWeights::default();
        let (mult, _) = compute_edge_cost(
            InfraType::BusyUndesignated,
            FacilityCode::OnStreetBikeLane,
            StressCode::None,
            OffstreetCode::None,
            FLAG_IS_MAJOR,
            42,
            100.0,
            0.0,
            BikeRouteCode::None,
            0,
            &w,
        );
        // base capped to busy_with_lane (5.0), * facility_onstreet_lane (0.55) = 2.75
        assert!((mult - 2.75).abs() < 1e-9, "got {}", mult);
    }

    #[test]
    fn test_hill_penalty_and_signed_route_bonus() {
        let w = RouteWeights::default();
        let (flat_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            0.0,
            BikeRouteCode::None,
            25,
            &w,
        );
        let (steep_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            8.0,
            BikeRouteCode::None,
            25,
            &w,
        );
        let (downhill_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            -8.0,
            BikeRouteCode::None,
            25,
            &w,
        );
        let (signed_mult, _) = compute_edge_cost(
            InfraType::Residential,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            10,
            100.0,
            0.0,
            BikeRouteCode::Rcn,
            25,
            &w,
        );
        assert!((flat_mult - downhill_mult).abs() < 1e-9);
        assert!(steep_mult > flat_mult * 1.5, "steep={} flat={}", steep_mult, flat_mult);
        assert!((signed_mult - flat_mult * w.signed_bike_route).abs() < 1e-9);
    }

    #[test]
    fn test_speed_limit_midway_vs_sheridan_and_sidewalk_penalties() {
        let w = RouteWeights::default();

        // Midway 30 mph dedicated bike lane (2-3 lanes, not 4-lane arterial)
        let (midway_lane_mult, _) = compute_edge_cost(
            InfraType::BusyWithLane,
            FacilityCode::None,
            StressCode::High,
            OffstreetCode::None,
            FLAG_IS_MAJOR,
            1,
            100.0,
            0.0,
            BikeRouteCode::None,
            30,
            &w,
        );
        // Sheridan 45 mph dedicated bike lane (4+ lanes)
        let (sheridan_lane_mult, _) = compute_edge_cost(
            InfraType::BusyWithLane,
            FacilityCode::None,
            StressCode::High,
            OffstreetCode::None,
            FLAG_IS_MAJOR | FLAG_FOUR_LANE,
            2,
            100.0,
            0.0,
            BikeRouteCode::None,
            45,
            &w,
        );
        // Sidewalk next to Midway (30 mph, not arterial-adjacent)
        let (midway_sw_mult, _) = compute_edge_cost(
            InfraType::Sidewalk,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            3,
            100.0,
            0.0,
            BikeRouteCode::None,
            30,
            &w,
        );
        // Sidewalk next to Sheridan (45 mph, arterial-adjacent)
        let (sheridan_sw_mult, _) = compute_edge_cost(
            InfraType::Sidewalk,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            FLAG_ARTERIAL_ADJACENT,
            4,
            100.0,
            0.0,
            BikeRouteCode::None,
            45,
            &w,
        );
        // Sidewalk next to 120th (50 mph, arterial-adjacent)
        let (hw120_sw_mult, _) = compute_edge_cost(
            InfraType::Sidewalk,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            FLAG_ARTERIAL_ADJACENT,
            5,
            100.0,
            0.0,
            BikeRouteCode::None,
            50,
            &w,
        );

        assert!(midway_lane_mult < sheridan_lane_mult * 0.25, "midway={} sheridan={}", midway_lane_mult, sheridan_lane_mult);
        assert!(midway_sw_mult < sheridan_sw_mult * 0.5, "midway_sw={} sheridan_sw={}", midway_sw_mult, sheridan_sw_mult);
        assert!(sheridan_sw_mult < sheridan_lane_mult, "sidewalk next to Sheridan should still beat riding in Sheridan lane");
        assert!(hw120_sw_mult > sheridan_sw_mult, "120th 50mph sidewalk should exceed Sheridan 45mph sidewalk");

        // Objective quality colors
        assert_eq!(
            compute_edge_quality(InfraType::SeparatedPath, FacilityCode::None, StressCode::Low, OffstreetCode::MultiUsePath, 0, 0),
            QualityTier::Great
        );
        assert_eq!(
            compute_edge_quality(InfraType::BusyWithLane, FacilityCode::None, StressCode::High, OffstreetCode::None, FLAG_IS_MAJOR, 30),
            QualityTier::Fair
        );
        assert_eq!(
            compute_edge_quality(InfraType::Sidewalk, FacilityCode::None, StressCode::None, OffstreetCode::None, FLAG_ARTERIAL_ADJACENT, 45),
            QualityTier::Caution
        );
        assert_eq!(
            compute_edge_quality(InfraType::BusyWithLane, FacilityCode::None, StressCode::High, OffstreetCode::None, FLAG_IS_MAJOR | FLAG_FOUR_LANE, 45),
            QualityTier::Poor
        );
    }

    #[test]
    fn test_major_and_2x_major_crossing_penalties_and_icon_colors() {
        let w = RouteWeights::default();
        let (_, minor_cost) = compute_edge_cost(
            InfraType::CrossingSafe,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            0,
            100,
            15.0,
            0.0,
            BikeRouteCode::None,
            25,
            &w,
        );
        let (_, major1_cost) = compute_edge_cost(
            InfraType::CrossingSafe,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            FLAG_CROSSING_MAJOR,
            101,
            15.0,
            0.0,
            BikeRouteCode::None,
            45,
            &w,
        );
        let (_, major2_cost) = compute_edge_cost(
            InfraType::CrossingSafe,
            FacilityCode::None,
            StressCode::None,
            OffstreetCode::None,
            FLAG_CROSSING_MAJOR | FLAG_CROSSING_MAJOR_INTERSECTION,
            102,
            15.0,
            0.0,
            BikeRouteCode::None,
            50,
            &w,
        );
        assert!(major1_cost > minor_cost * 10.0, "major1={} minor={}", major1_cost, minor_cost);
        assert!(major2_cost > major1_cost * 1.5, "major2={} major1={}", major2_cost, major1_cost);
        assert!((major1_cost - (15.0 + MAJOR_CROSSING_WAIT_METERS) * 1.75).abs() < 1e-6);
        assert!((major2_cost - (15.0 + MAJOR_INTERSECTION_WAIT_METERS) * 2.2).abs() < 1e-6);

        assert_eq!(compute_crossing_quality("bike_signal", 0, 25), QualityTier::Great);
        assert_eq!(compute_crossing_quality("stop_light", 0, 25), QualityTier::Good);
        assert_eq!(compute_crossing_quality("stop_light", 1, 35), QualityTier::Fair);
        assert_eq!(compute_crossing_quality("stop_light", 1, 45), QualityTier::Caution);
        assert_eq!(compute_crossing_quality("stop_light", 2, 50), QualityTier::Poor);
        assert_eq!(compute_crossing_quality("crosswalk", 1, 40), QualityTier::Poor);
    }

    #[test]
    fn test_parse_maxspeed_and_corridor_normalization() {
        let mut t = HashMap::new();
        t.insert("maxspeed".to_string(), "45 mph".to_string());
        assert_eq!(parse_maxspeed_mph(&t), 45);
        t.insert("maxspeed".to_string(), "50 km/h".to_string());
        assert_eq!(parse_maxspeed_mph(&t), 31);

        assert_eq!(normalize_road_corridor_name("East 120th Avenue"), "120th");
        assert_eq!(normalize_road_corridor_name("West 120th Avenue"), "120th");
        assert_eq!(normalize_road_corridor_name("Sheridan Boulevard"), "sheridan");
        assert_eq!(normalize_road_corridor_name("Sheridan Parkway"), "sheridan");
        assert_ne!(
            normalize_road_corridor_name("Sheridan Boulevard"),
            normalize_road_corridor_name("West 120th Avenue")
        );
    }
}
