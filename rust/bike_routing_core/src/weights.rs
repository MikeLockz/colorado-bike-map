use serde::{Deserialize, Serialize};
use std::collections::HashMap;

pub const ARTERIAL_SIGNAL_WAIT_METERS: f64 = 110.0;
pub const MAJOR_CROSSING_WAIT_METERS: f64 = 180.0;
pub const MAJOR_INTERSECTION_WAIT_METERS: f64 = 300.0;
pub const MIN_EFFECTIVE_EDGE_MULTIPLIER: f64 = 0.32;

/// Objective 5-tier route & intersection comfort/quality classification.
/// Deliberately independent of user slider tweaks so safety colors stay honest.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum QualityTier {
    Great = 0,
    Good = 1,
    Fair = 2,
    Caution = 3,
    Poor = 4,
}

impl QualityTier {
    #[inline]
    pub fn as_str(self) -> &'static str {
        match self {
            QualityTier::Great => "great",
            QualityTier::Good => "good",
            QualityTier::Fair => "fair",
            QualityTier::Caution => "caution",
            QualityTier::Poor => "poor",
        }
    }

    #[inline]
    pub fn color_hex(self) -> &'static str {
        match self {
            QualityTier::Great => "#00e676",   // Emerald green — dedicated path / protected lane
            QualityTier::Good => "#84cc16",    // Lime green — quiet residential / low-stress
            QualityTier::Fair => "#facc15",    // Yellow — moderate road (e.g. Midway 30–35 mph) / calm sidewalk
            QualityTier::Caution => "#ff7a00", // Orange — arterial sidewalk (Sheridan/120th) / 1x major crossing
            QualityTier::Poor => "#ff1744",    // Red — high-speed arterial lane (Sheridan) / 2x major intersection / unsafe
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum InfraType {
    SeparatedPath = 0,
    SharrowMinor = 1,
    Sidewalk = 2,
    Residential = 3,
    BusyWithLane = 4,
    BusyWithSharrow = 5,
    BusyUndesignated = 6,
    SidewalkForced = 7,
    CrossingSafe = 8,
    CrossingUnsafe = 9,
    Blocked = 10,
}

impl InfraType {
    #[inline]
    pub fn as_str(self) -> &'static str {
        match self {
            InfraType::SeparatedPath => "separated_path",
            InfraType::SharrowMinor => "sharrow_minor",
            InfraType::Sidewalk => "sidewalk",
            InfraType::Residential => "residential",
            InfraType::BusyWithLane => "busy_with_lane",
            InfraType::BusyWithSharrow => "busy_with_sharrow",
            InfraType::BusyUndesignated => "busy_undesignated",
            InfraType::SidewalkForced => "sidewalk_forced",
            InfraType::CrossingSafe => "crossing_safe",
            InfraType::CrossingUnsafe => "crossing_unsafe",
            InfraType::Blocked => "blocked",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum FacilityCode {
    None = 0,
    DesignatedBikeRoute = 1,
    ProtectedBikeLane = 2,
    SeparatedBikeLane = 3,
    OnStreetBikeLane = 4,
    BikeableShoulder = 5,
    ContraFlowBikeLane = 6,
}

impl FacilityCode {
    #[inline]
    pub fn from_str(s: &str) -> Self {
        match s {
            "Designated Bike Route" => FacilityCode::DesignatedBikeRoute,
            "Protected Bike Lane" => FacilityCode::ProtectedBikeLane,
            "Separated Bike Lane" => FacilityCode::SeparatedBikeLane,
            "On-Street Bike Lane" => FacilityCode::OnStreetBikeLane,
            "Bikeable Shoulder" => FacilityCode::BikeableShoulder,
            "Contra Flow Bike Lane" => FacilityCode::ContraFlowBikeLane,
            _ => FacilityCode::None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum StressCode {
    None = 0,
    Low = 1,
    High = 2,
    Other = 3,
}

impl StressCode {
    #[inline]
    pub fn from_str(s: &str) -> Self {
        match s {
            "Low" => StressCode::Low,
            "High" => StressCode::High,
            "None" | "" => StressCode::None,
            _ => StressCode::Other,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum OffstreetCode {
    None = 0,
    MultiUsePath = 1,
    BikeParkPath = 2,
    SoftSurfaceTrail = 3,
    Other = 4,
}

impl OffstreetCode {
    #[inline]
    pub fn from_str(s: &str) -> Self {
        match s {
            "Multi-Use Path" => OffstreetCode::MultiUsePath,
            "Bike Park Path" => OffstreetCode::BikeParkPath,
            "Soft Surface Trail" => OffstreetCode::SoftSurfaceTrail,
            "None" | "" => OffstreetCode::None,
            _ => OffstreetCode::Other,
        }
    }

    #[inline]
    pub fn is_multiuse(self) -> bool {
        matches!(self, OffstreetCode::MultiUsePath | OffstreetCode::BikeParkPath)
    }

    #[inline]
    pub fn is_trail(self) -> bool {
        matches!(
            self,
            OffstreetCode::MultiUsePath
                | OffstreetCode::BikeParkPath
                | OffstreetCode::SoftSurfaceTrail
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[repr(u8)]
pub enum BikeRouteCode {
    None = 0,
    Lcn = 1,
    Rcn = 2,
    Ncn = 3,
}

impl BikeRouteCode {
    #[inline]
    pub fn from_str(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "lcn" => BikeRouteCode::Lcn,
            "rcn" => BikeRouteCode::Rcn,
            "ncn" => BikeRouteCode::Ncn,
            _ => BikeRouteCode::None,
        }
    }

    #[inline]
    pub fn as_str(self) -> &'static str {
        match self {
            BikeRouteCode::None => "",
            BikeRouteCode::Lcn => "lcn",
            BikeRouteCode::Rcn => "rcn",
            BikeRouteCode::Ncn => "ncn",
        }
    }
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
pub struct RouteWeights {
    pub separated_path: f64,
    pub sharrow_minor: f64,
    pub sidewalk: f64,
    pub residential: f64,
    pub busy_with_lane: f64,
    pub busy_with_sharrow: f64,
    pub busy_undesignated: f64,
    pub sidewalk_forced: f64,
    pub crossing_safe: f64,
    pub crossing_unsafe: f64,
    pub stress_low: f64,
    pub stress_high: f64,
    pub offstreet_multiuse: f64,
    pub offstreet_soft_surface: f64,
    pub ebike_restricted: f64,
    pub facility_designated_route: f64,
    pub facility_protected_lane: f64,
    pub facility_onstreet_lane: f64,
    pub facility_bikeable_shoulder: f64,
    pub facility_contraflow: f64,
    pub hill_penalty: f64,
    pub signed_bike_route: f64,
}

impl Default for RouteWeights {
    fn default() -> Self {
        Self {
            separated_path: 0.5,
            sharrow_minor: 1.5,
            sidewalk: 2.0,
            residential: 0.7,
            busy_with_lane: 5.0,
            busy_with_sharrow: 8.0,
            busy_undesignated: 15.0,
            sidewalk_forced: 6.0,
            crossing_safe: 1.0,
            crossing_unsafe: 6.0,
            stress_low: 0.7,
            stress_high: 2.0,
            offstreet_multiuse: 0.8,
            offstreet_soft_surface: 1.0,
            ebike_restricted: 1.0,
            facility_designated_route: 0.55,
            facility_protected_lane: 0.20,
            facility_onstreet_lane: 0.55,
            facility_bikeable_shoulder: 0.65,
            facility_contraflow: 0.45,
            hill_penalty: 1.0,
            signed_bike_route: 0.90,
        }
    }
}

impl RouteWeights {
    pub fn from_map(map: &HashMap<String, f64>) -> Self {
        let mut w = Self::default();
        if let Some(&v) = map.get("separated_path") { w.separated_path = v; }
        if let Some(&v) = map.get("sharrow_minor") { w.sharrow_minor = v; }
        if let Some(&v) = map.get("sidewalk") { w.sidewalk = v; }
        if let Some(&v) = map.get("residential") { w.residential = v; }
        if let Some(&v) = map.get("busy_with_lane") { w.busy_with_lane = v; }
        if let Some(&v) = map.get("busy_with_sharrow") { w.busy_with_sharrow = v; }
        if let Some(&v) = map.get("busy_undesignated") { w.busy_undesignated = v; }
        if let Some(&v) = map.get("sidewalk_forced") { w.sidewalk_forced = v; }
        if let Some(&v) = map.get("crossing_safe") { w.crossing_safe = v; }
        if let Some(&v) = map.get("crossing_unsafe") { w.crossing_unsafe = v; }
        if let Some(&v) = map.get("stress_low") { w.stress_low = v; }
        if let Some(&v) = map.get("stress_high") { w.stress_high = v; }
        if let Some(&v) = map.get("offstreet_multiuse") { w.offstreet_multiuse = v; }
        if let Some(&v) = map.get("offstreet_soft_surface") { w.offstreet_soft_surface = v; }
        if let Some(&v) = map.get("ebike_restricted") { w.ebike_restricted = v; }
        if let Some(&v) = map.get("facility_designated_route") { w.facility_designated_route = v; }
        if let Some(&v) = map.get("facility_protected_lane") { w.facility_protected_lane = v; }
        if let Some(&v) = map.get("facility_onstreet_lane") { w.facility_onstreet_lane = v; }
        if let Some(&v) = map.get("facility_bikeable_shoulder") { w.facility_bikeable_shoulder = v; }
        if let Some(&v) = map.get("facility_contraflow") { w.facility_contraflow = v; }
        if let Some(&v) = map.get("hill_penalty") { w.hill_penalty = v; }
        if let Some(&v) = map.get("signed_bike_route") { w.signed_bike_route = v; }
        w
    }

    #[inline]
    pub fn base_for(&self, infra: InfraType) -> f64 {
        match infra {
            InfraType::SeparatedPath => self.separated_path,
            InfraType::SharrowMinor => self.sharrow_minor,
            InfraType::Sidewalk => self.sidewalk,
            InfraType::Residential => self.residential,
            InfraType::BusyWithLane => self.busy_with_lane,
            InfraType::BusyWithSharrow => self.busy_with_sharrow,
            InfraType::BusyUndesignated => self.busy_undesignated,
            InfraType::SidewalkForced => self.sidewalk_forced,
            InfraType::CrossingSafe => self.crossing_safe,
            InfraType::CrossingUnsafe => self.crossing_unsafe,
            InfraType::Blocked => 999_999.0,
        }
    }

    #[inline]
    pub fn min_edge_multiplier(&self) -> f64 {
        let min_base = [
            1.0,
            self.separated_path,
            self.sharrow_minor,
            self.sidewalk,
            self.residential,
            self.busy_with_lane,
            self.busy_with_sharrow,
            self.busy_undesignated,
            self.sidewalk_forced,
            self.crossing_safe,
            self.crossing_unsafe,
        ]
        .into_iter()
        .fold(f64::INFINITY, f64::min);

        let min_facility = [
            1.0,
            self.facility_designated_route,
            self.facility_protected_lane,
            self.facility_onstreet_lane,
            self.facility_bikeable_shoulder,
            self.facility_contraflow,
        ]
        .into_iter()
        .fold(f64::INFINITY, f64::min);

        let min_stress = 1.0_f64.min(self.stress_low).min(self.stress_high);
        let min_offstreet = 1.0_f64
            .min(self.offstreet_multiuse)
            .min(self.offstreet_soft_surface);
        let min_ebike = 1.0_f64.min(self.ebike_restricted);
        let min_signed = 1.0_f64.min(self.signed_bike_route);
        let min_speed = 0.45_f64;

        let prod =
            min_base * min_facility * min_stress * min_offstreet * min_ebike * min_signed * min_speed;
        MIN_EFFECTIVE_EDGE_MULTIPLIER.max(prod)
    }
}

/// Directional uphill penalty multiplier (>= 1.0), matching `backend/elevation_grid.py`.
#[inline]
pub fn compute_grade_modifier(grade_pct: f64, hill_penalty: f64) -> f64 {
    if hill_penalty <= 0.0 || grade_pct <= 3.0 || !grade_pct.is_finite() {
        return 1.0;
    }
    let extra = if grade_pct <= 6.0 {
        ((grade_pct - 3.0) / 3.0) * 0.35
    } else {
        (0.35 + ((grade_pct - 6.0) / 3.0) * 0.65).min(3.0)
    };
    1.0 + hill_penalty * extra
}

/// Bitflags packed into Edge::flags.
pub const FLAG_IS_MAJOR: u8 = 1 << 0;
pub const FLAG_BICYCLES_PROHIBITED: u8 = 1 << 1;
pub const FLAG_EBIKE_PROHIBITED: u8 = 1 << 2;
pub const FLAG_DIVIDED_ARTERIAL_CROSSING: u8 = 1 << 3;
pub const FLAG_CROSSING_MAJOR: u8 = 1 << 4;
pub const FLAG_CROSSING_MAJOR_INTERSECTION: u8 = 1 << 5;
pub const FLAG_ARTERIAL_ADJACENT: u8 = 1 << 6;
pub const FLAG_FOUR_LANE: u8 = 1 << 7;

/// Speed-limit modifier for on-street roadways and sidewalks parallel to roadways.
/// Keeps calm 30-35 mph corridors (like Midway Blvd) meaningfully lower-cost than
/// 40-50 mph arterials (like Sheridan Blvd/Pkwy and 120th Ave).
#[inline]
pub fn compute_speed_modifier(
    infra: InfraType,
    facility: FacilityCode,
    flags: u8,
    speed_mph: u8,
) -> f64 {
    if speed_mph == 0 {
        return 1.0;
    }
    let is_arterial_adjacent = (flags & FLAG_ARTERIAL_ADJACENT) != 0;
    let is_four_lane = (flags & FLAG_FOUR_LANE) != 0;

    match infra {
        InfraType::Sidewalk => {
            if speed_mph <= 30 {
                1.0
            } else if speed_mph <= 35 {
                if is_arterial_adjacent { 1.35 } else { 1.20 }
            } else if speed_mph <= 40 {
                if is_arterial_adjacent { 2.00 } else { 1.50 }
            } else if speed_mph <= 45 {
                if is_arterial_adjacent { 2.40 } else { 1.80 }
            } else if is_arterial_adjacent {
                2.80
            } else {
                2.10
            }
        }
        InfraType::SidewalkForced => {
            if speed_mph <= 30 {
                0.90
            } else if speed_mph <= 35 {
                1.00
            } else if speed_mph <= 40 {
                1.30
            } else if speed_mph <= 45 {
                1.55
            } else {
                1.80
            }
        }
        InfraType::BusyWithLane => {
            // Calm 2-3 lane collector with dedicated bike lane (e.g. Midway 30-35 mph)
            if !is_four_lane && speed_mph <= 35 {
                if speed_mph <= 25 {
                    0.45
                } else if speed_mph <= 30 {
                    0.55
                } else {
                    0.70
                }
            } else if speed_mph <= 25 {
                0.70
            } else if speed_mph <= 30 {
                0.80
            } else if speed_mph <= 35 {
                0.95
            } else if speed_mph <= 40 {
                1.35
            } else if speed_mph <= 45 {
                1.70
            } else {
                2.10
            }
        }
        InfraType::SharrowMinor
        | InfraType::BusyWithSharrow
        | InfraType::BusyUndesignated => {
            if matches!(
                facility,
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane
            ) {
                return 1.0;
            }
            if speed_mph <= 25 {
                0.75
            } else if speed_mph <= 30 {
                0.85
            } else if speed_mph <= 35 {
                1.00
            } else if speed_mph <= 40 {
                1.35
            } else if speed_mph <= 45 {
                1.70
            } else {
                2.10
            }
        }
        _ => 1.0,
    }
}

/// Objective route quality tier for a graph edge (used to color route lines).
#[inline]
pub fn compute_edge_quality(
    infra: InfraType,
    facility: FacilityCode,
    stress: StressCode,
    offstreet: OffstreetCode,
    flags: u8,
    speed_mph: u8,
) -> QualityTier {
    if (flags & FLAG_BICYCLES_PROHIBITED) != 0 || infra == InfraType::Blocked {
        return QualityTier::Poor;
    }

    let is_four_lane = (flags & FLAG_FOUR_LANE) != 0;
    let is_arterial_adjacent = (flags & FLAG_ARTERIAL_ADJACENT) != 0;

    match infra {
        InfraType::CrossingUnsafe => QualityTier::Poor,
        InfraType::CrossingSafe => {
            if (flags & FLAG_CROSSING_MAJOR_INTERSECTION) != 0 {
                QualityTier::Poor
            } else if (flags & FLAG_CROSSING_MAJOR) != 0 {
                QualityTier::Caution
            } else if speed_mph >= 30 {
                QualityTier::Fair
            } else {
                QualityTier::Good
            }
        }
        InfraType::SeparatedPath => QualityTier::Great,
        InfraType::Residential => {
            if matches!(
                facility,
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane
            ) {
                QualityTier::Great
            } else {
                QualityTier::Good
            }
        }
        InfraType::SharrowMinor => {
            if matches!(
                facility,
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane
            ) {
                QualityTier::Great
            } else if speed_mph >= 40 || is_four_lane {
                QualityTier::Caution
            } else {
                QualityTier::Fair
            }
        }
        InfraType::Sidewalk => {
            if is_arterial_adjacent || speed_mph >= 40 {
                QualityTier::Caution
            } else {
                QualityTier::Fair
            }
        }
        InfraType::SidewalkForced => {
            if matches!(
                facility,
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane
            ) {
                QualityTier::Great
            } else if speed_mph >= 45 {
                QualityTier::Poor
            } else {
                QualityTier::Caution
            }
        }
        InfraType::BusyWithLane => {
            if matches!(
                facility,
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane
            ) {
                QualityTier::Great
            } else if speed_mph > 0 && speed_mph <= 25 && !is_four_lane {
                QualityTier::Good
            } else if speed_mph > 0 && speed_mph <= 35 && !is_four_lane {
                QualityTier::Fair
            } else if speed_mph >= 40 || is_four_lane || stress == StressCode::High {
                QualityTier::Poor
            } else {
                QualityTier::Caution
            }
        }
        InfraType::BusyWithSharrow => {
            if matches!(
                facility,
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane
            ) {
                QualityTier::Great
            } else if speed_mph > 0 && speed_mph <= 30 && !is_four_lane {
                QualityTier::Caution
            } else {
                QualityTier::Poor
            }
        }
        InfraType::BusyUndesignated => {
            if matches!(
                facility,
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane
            ) {
                QualityTier::Great
            } else if offstreet.is_trail() {
                QualityTier::Great
            } else {
                QualityTier::Poor
            }
        }
        InfraType::Blocked => QualityTier::Poor,
    }
}

/// Objective quality tier for an intersection / crossing icon on the map.
#[inline]
pub fn compute_crossing_quality(
    crossing_type: &str,
    major_road_count: u8,
    max_speed_mph: u8,
) -> QualityTier {
    match crossing_type {
        "crosswalk" => {
            if major_road_count >= 1 || max_speed_mph >= 35 {
                QualityTier::Poor
            } else {
                QualityTier::Caution
            }
        }
        "bike_signal" | "flashing_beacon" => {
            if major_road_count >= 2 {
                QualityTier::Caution
            } else if major_road_count == 1 {
                QualityTier::Fair
            } else {
                QualityTier::Great
            }
        }
        _ => {
            // "stop_light" / signalized intersection
            if major_road_count >= 2 {
                QualityTier::Poor
            } else if major_road_count == 1 && max_speed_mph >= 40 {
                QualityTier::Caution
            } else if major_road_count == 1 {
                QualityTier::Fair
            } else {
                QualityTier::Good
            }
        }
    }
}

#[inline]
#[allow(clippy::too_many_arguments)]
pub fn compute_edge_cost(
    infra: InfraType,
    facility: FacilityCode,
    stress: StressCode,
    offstreet: OffstreetCode,
    flags: u8,
    way_id: i64,
    length: f64,
    grade_pct: f64,
    bike_route_code: BikeRouteCode,
    speed_mph: u8,
    w: &RouteWeights,
) -> (f64, f64) {
    let is_crossing = matches!(infra, InfraType::CrossingSafe | InfraType::CrossingUnsafe);
    let is_major_intersection = (flags & FLAG_CROSSING_MAJOR_INTERSECTION) != 0;
    let is_major_crossing = (flags & FLAG_CROSSING_MAJOR) != 0 || is_major_intersection;
    let is_divided = (flags & FLAG_DIVIDED_ARTERIAL_CROSSING) != 0;
    let is_four_lane = (flags & FLAG_FOUR_LANE) != 0;

    let multiplier = if (flags & FLAG_BICYCLES_PROHIBITED) != 0 {
        999_999.0
    } else if is_crossing {
        // Crossings must not inherit off-street trail or low-stress street discounts,
        // and major / 2x-major intersections incur higher stress multipliers even when signalized.
        let base = w.base_for(infra);
        let crossing_factor = match infra {
            InfraType::CrossingSafe => {
                if is_major_intersection {
                    2.2
                } else if is_major_crossing {
                    if speed_mph >= 45 { 1.75 } else { 1.5 }
                } else {
                    1.0
                }
            }
            InfraType::CrossingUnsafe => {
                if is_major_intersection {
                    1.6
                } else if is_major_crossing {
                    1.25
                } else {
                    1.0
                }
            }
            _ => 1.0,
        };
        (base * crossing_factor).max(MIN_EFFECTIVE_EDGE_MULTIPLIER)
    } else {
        let mut base_multiplier = w.base_for(infra);

        let facility_modifier = match facility {
            FacilityCode::DesignatedBikeRoute => w.facility_designated_route,
            FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane => {
                w.facility_protected_lane
            }
            FacilityCode::OnStreetBikeLane => w.facility_onstreet_lane,
            FacilityCode::BikeableShoulder => w.facility_bikeable_shoulder,
            FacilityCode::ContraFlowBikeLane => w.facility_contraflow,
            FacilityCode::None => 1.0,
        };

        let is_major = (flags & FLAG_IS_MAJOR) != 0;
        let cap = if is_major {
            match facility {
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane => {
                    Some(w.separated_path)
                }
                FacilityCode::OnStreetBikeLane | FacilityCode::ContraFlowBikeLane => {
                    Some(w.busy_with_lane)
                }
                FacilityCode::DesignatedBikeRoute => Some(w.busy_with_sharrow),
                FacilityCode::BikeableShoulder => Some(w.busy_undesignated),
                FacilityCode::None => None,
            }
        } else {
            match facility {
                FacilityCode::ProtectedBikeLane | FacilityCode::SeparatedBikeLane => {
                    Some(w.separated_path)
                }
                FacilityCode::OnStreetBikeLane | FacilityCode::ContraFlowBikeLane => {
                    Some(w.sharrow_minor)
                }
                FacilityCode::DesignatedBikeRoute => Some(w.residential),
                FacilityCode::BikeableShoulder => Some(w.busy_with_lane),
                FacilityCode::None => None,
            }
        };
        if let Some(c) = cap {
            if c < base_multiplier {
                base_multiplier = c;
            }
        }

        let effective_stress =
            if stress == StressCode::None && (infra == InfraType::SeparatedPath || offstreet.is_multiuse()) {
                StressCode::Low
            } else {
                stress
            };
        // Calm <= 35 mph non-4-lane streets with dedicated bike lanes (e.g. Midway Blvd)
        // should not receive a double coarse municipal "High" stress penalty on top of busy_with_lane.
        let calm_bike_lane = infra == InfraType::BusyWithLane
            && !is_four_lane
            && speed_mph > 0
            && speed_mph <= 35;
        let stress_modifier = match effective_stress {
            StressCode::Low => w.stress_low,
            StressCode::High => {
                if calm_bike_lane {
                    1.0
                } else {
                    w.stress_high
                }
            }
            _ => 1.0,
        };

        let offstreet_modifier = if offstreet.is_multiuse() {
            if w.separated_path < base_multiplier {
                base_multiplier = w.separated_path;
            }
            w.offstreet_multiuse
        } else if offstreet == OffstreetCode::SoftSurfaceTrail {
            if w.separated_path < base_multiplier {
                base_multiplier = w.separated_path;
            }
            w.offstreet_soft_surface
        } else {
            1.0
        };

        let ebike_modifier = if (flags & FLAG_EBIKE_PROHIBITED) != 0 {
            w.ebike_restricted
        } else {
            1.0
        };

        let signed_modifier = if bike_route_code != BikeRouteCode::None {
            w.signed_bike_route
        } else {
            1.0
        };

        let speed_modifier = compute_speed_modifier(infra, facility, flags, speed_mph);

        let raw = base_multiplier
            * facility_modifier
            * stress_modifier
            * offstreet_modifier
            * ebike_modifier
            * signed_modifier
            * speed_modifier;
        let base_eff = raw.max(MIN_EFFECTIVE_EDGE_MULTIPLIER);
        let grade_modifier = compute_grade_modifier(grade_pct, w.hill_penalty);
        base_eff * grade_modifier
    };

    let cost = match infra {
        InfraType::CrossingUnsafe => {
            let extra = if is_major_intersection {
                250.0
            } else if is_major_crossing {
                150.0
            } else {
                100.0
            };
            let scaled_extra = if way_id >= 0 {
                extra * (length / 15.0).clamp(0.15, 1.0)
            } else {
                extra
            };
            (length + scaled_extra) * multiplier
        }
        InfraType::CrossingSafe => {
            let base_wait = if is_major_intersection {
                MAJOR_INTERSECTION_WAIT_METERS
            } else if is_major_crossing {
                MAJOR_CROSSING_WAIT_METERS
            } else if way_id < 0 {
                ARTERIAL_SIGNAL_WAIT_METERS
            } else {
                0.0
            };
            let scaled_wait = if way_id >= 0 {
                base_wait * (length / 15.0).clamp(0.15, 1.0)
            } else {
                base_wait
            };
            let signal_wait = if is_divided {
                scaled_wait * 0.5
            } else {
                scaled_wait
            };
            (length + signal_wait) * multiplier
        }
        _ => length * multiplier,
    };

    (multiplier, cost)
}
