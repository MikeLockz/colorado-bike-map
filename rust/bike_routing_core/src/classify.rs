use crate::weights::{InfraType, RouteWeights};
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::HashMap;

pub fn is_non_roadway_highway(highway: &str) -> bool {
    matches!(
        highway,
        "footway" | "path" | "pedestrian" | "steps" | "cycleway"
    )
}

pub fn is_unpaved_surface_tag(surface: &str) -> bool {
    matches!(
        surface,
        "dirt"
            | "gravel"
            | "unpaved"
            | "ground"
            | "earth"
            | "rock"
            | "grass"
            | "sand"
            | "mud"
            | "fine_gravel"
            | "compacted"
            | "woodchips"
    )
}

pub fn parse_osm_layer(tags: &HashMap<String, String>) -> i32 {
    let raw = tag(tags, "layer").trim();
    if !raw.is_empty() {
        if let Some(first) = raw.split(';').next() {
            if let Ok(v) = first.trim().parse::<f64>() {
                if v.is_finite() {
                    return v as i32;
                }
            }
        }
    }
    let tunnel = tag(tags, "tunnel").trim().to_ascii_lowercase();
    if matches!(
        tunnel.as_str(),
        "yes" | "building_passage" | "culvert" | "underpass"
    ) {
        return -1;
    }
    let bridge = tag(tags, "bridge").trim().to_ascii_lowercase();
    if matches!(bridge.as_str(), "yes" | "viaduct" | "boardwalk") {
        return 1;
    }
    0
}

pub fn is_grade_separated_way(tags: &HashMap<String, String>) -> bool {
    let tunnel = tag(tags, "tunnel").trim().to_ascii_lowercase();
    if matches!(
        tunnel.as_str(),
        "yes" | "building_passage" | "culvert" | "underpass"
    ) {
        return true;
    }
    let bridge = tag(tags, "bridge").trim().to_ascii_lowercase();
    if matches!(bridge.as_str(), "yes" | "viaduct" | "boardwalk") {
        return true;
    }
    parse_osm_layer(tags) != 0
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TravelDirection {
    Both,
    Forward,
    Reverse,
}

#[inline]
fn tag<'a>(tags: &'a HashMap<String, String>, key: &str) -> &'a str {
    tags.get(key).map(|s| s.as_str()).unwrap_or("")
}

pub fn parse_lanes_strict(tags: &HashMap<String, String>) -> (i32, bool) {
    let lanes_str = tag(tags, "lanes");
    let mut has_explicit = false;
    let mut lanes = 2;

    if lanes_str.contains(';') {
        let mut max_val: Option<i32> = None;
        for part in lanes_str.split(';') {
            if !part.is_empty() && part.bytes().all(|b| b.is_ascii_digit()) {
                if let Ok(v) = part.parse::<i32>() {
                    max_val = Some(max_val.map_or(v, |m| m.max(v)));
                }
            }
        }
        if let Some(v) = max_val {
            lanes = v;
            has_explicit = true;
        }
    } else if !lanes_str.is_empty() && lanes_str.bytes().all(|b| b.is_ascii_digit()) {
        if let Ok(v) = lanes_str.parse::<i32>() {
            lanes = v;
            has_explicit = true;
        }
    }

    if let (Ok(fwd), Ok(bwd)) = (
        tags.get("lanes:forward")
            .map(|s| s.as_str())
            .unwrap_or("0")
            .parse::<i32>(),
        tags.get("lanes:backward")
            .map(|s| s.as_str())
            .unwrap_or("0")
            .parse::<i32>(),
    ) {
        if fwd + bwd > 0 {
            lanes = fwd + bwd;
            has_explicit = true;
        }
    }

    (lanes, has_explicit)
}

pub fn parse_maxspeed_mph(tags: &HashMap<String, String>) -> u8 {
    let raw = tag(tags, "maxspeed").trim().to_ascii_lowercase();
    if raw.is_empty() {
        return 0;
    }
    let is_kph = raw.contains("km/h") || raw.contains("kph") || raw.contains("kmh");
    let mut num_str = String::new();
    for ch in raw.chars() {
        if ch.is_ascii_digit() || (ch == '.' && !num_str.is_empty() && !num_str.contains('.')) {
            num_str.push(ch);
        } else if !num_str.is_empty() {
            break;
        }
    }
    let Ok(val) = num_str.parse::<f64>() else {
        return 0;
    };
    if !val.is_finite() || val <= 0.0 {
        return 0;
    }
    let mph = if is_kph {
        (val * 0.621_371).round()
    } else {
        val.round()
    };
    if !(5.0..=80.0).contains(&mph) {
        return 0;
    }
    mph as u8
}

pub fn effective_roadway_speed_mph(tags: &HashMap<String, String>) -> u8 {
    let explicit = parse_maxspeed_mph(tags);
    if explicit > 0 {
        return explicit;
    }
    let highway = tag(tags, "highway").trim().to_ascii_lowercase();
    match highway.as_str() {
        "primary" | "primary_link" => 40,
        "secondary" | "secondary_link" => 35,
        "tertiary" | "tertiary_link" => 30,
        "unclassified" | "residential" | "living_street" | "service" => 25,
        _ => 0,
    }
}

/// Normalize a road name to its corridor root so "East 120th Avenue" and "West 120th Avenue"
/// or "Sheridan Boulevard" and "Sheridan Parkway" collapse to one corridor, while
/// "Sheridan Boulevard" + "West 120th Avenue" stay distinct.
pub fn normalize_road_corridor_name(name: &str) -> String {
    let tokens: Vec<String> = name
        .to_ascii_lowercase()
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|t| !t.is_empty())
        .map(|s| s.to_string())
        .collect();
    if tokens.is_empty() {
        return String::new();
    }
    let is_dir = |t: &str| {
        matches!(
            t,
            "n" | "s" | "e" | "w" | "north" | "south" | "east" | "west"
        )
    };
    let is_suffix = |t: &str| {
        matches!(
            t,
            "st" | "street"
                | "ave"
                | "avenue"
                | "blvd"
                | "boulevard"
                | "rd"
                | "road"
                | "pkwy"
                | "parkway"
                | "dr"
                | "drive"
                | "ln"
                | "lane"
                | "way"
                | "ct"
                | "court"
                | "cir"
                | "circle"
                | "pl"
                | "place"
                | "trl"
                | "trail"
                | "hwy"
                | "highway"
                | "n"
                | "s"
                | "e"
                | "w"
                | "north"
                | "south"
                | "east"
                | "west"
        )
    };
    let mut start = 0usize;
    while start + 1 < tokens.len() && is_dir(&tokens[start]) {
        start += 1;
    }
    let mut end = tokens.len();
    while end > start + 1 && is_suffix(&tokens[end - 1]) {
        end -= 1;
    }
    tokens[start..end].join(" ")
}

/// Exact port of Python's `compute_is_major_from_tags`.
pub fn compute_is_major_from_tags(tags: &HashMap<String, String>) -> bool {
    if tags.is_empty() {
        return false;
    }
    let lanes_str = tag(tags, "lanes");
    let mut lanes = 2i32;
    let mut max_digit: Option<i32> = None;
    let mut cur: i32 = 0;
    let mut in_num = false;
    for b in lanes_str.bytes() {
        if b.is_ascii_digit() {
            cur = cur.saturating_mul(10).saturating_add((b - b'0') as i32);
            in_num = true;
        } else if in_num {
            max_digit = Some(max_digit.map_or(cur, |m| m.max(cur)));
            cur = 0;
            in_num = false;
        }
    }
    if in_num {
        max_digit = Some(max_digit.map_or(cur, |m| m.max(cur)));
    }
    if let Some(v) = max_digit {
        lanes = v;
    }

    if let (Ok(fwd), Ok(bwd)) = (
        tags.get("lanes:forward")
            .map(|s| s.as_str())
            .unwrap_or("0")
            .parse::<i32>(),
        tags.get("lanes:backward")
            .map(|s| s.as_str())
            .unwrap_or("0")
            .parse::<i32>(),
    ) {
        if fwd + bwd != 0 {
            lanes = fwd + bwd;
        }
    }

    lanes >= 4
        || matches!(
            tag(tags, "highway"),
            "primary" | "primary_link" | "secondary" | "secondary_link"
        )
}

pub fn infer_osm_roadway_stress(tags: &HashMap<String, String>, is_major_way: bool) -> &'static str {
    let highway = tag(tags, "highway");
    if is_major_way
        || matches!(
            highway,
            "primary" | "primary_link" | "secondary" | "secondary_link"
        )
    {
        return "High";
    }
    if matches!(highway, "residential" | "living_street") {
        return "Low";
    }
    "None"
}

pub fn is_safe_crossing_way_tags(tags: &HashMap<String, String>) -> bool {
    let crossing = tag(tags, "crossing");
    matches!(
        crossing,
        "traffic_signals"
            | "toucan"
            | "pelican"
            | "pegasus"
            | "controlled"
            | "marked"
            | "zebra"
    ) || tag(tags, "crossing:signals") == "yes"
        || tag(tags, "crossing:signals:pedestrian") == "yes"
        || matches!(tag(tags, "flashing_lights"), "yes" | "button")
        || matches!(tag(tags, "crossing:bicycle"), "yes" | "designated")
        || matches!(
            tag(tags, "crossing:markings"),
            "yes" | "marked" | "zebra" | "surface"
        )
}

pub fn is_safe_crossing_node(tags: &HashMap<String, String>) -> bool {
    let highway = tag(tags, "highway");
    if highway == "traffic_signals" {
        return true;
    }
    if highway == "crossing" {
        return is_safe_crossing_way_tags(tags);
    }
    false
}

/// Bitmask for node highway membership to avoid HashSet<String> per node.
pub const HW_BUSY_BIT: u8 = 1 << 0;

#[inline]
pub fn is_busy_highway_str(highway: &str) -> bool {
    matches!(
        highway,
        "primary"
            | "primary_link"
            | "secondary"
            | "secondary_link"
            | "tertiary"
            | "tertiary_link"
    )
}

pub fn is_golf_path_way(tags: &HashMap<String, String>) -> bool {
    let golf = tag(tags, "golf").trim().to_ascii_lowercase();
    if matches!(golf.as_str(), "cartpath" | "path") {
        return true;
    }
    let highway = tag(tags, "highway").trim().to_ascii_lowercase();
    if !matches!(highway.as_str(), "path" | "footway" | "track" | "service") {
        return false;
    }
    let golf_cart = tag(tags, "golf_cart").trim().to_ascii_lowercase();
    if matches!(golf_cart.as_str(), "designated" | "only" | "yes") {
        return true;
    }
    for key in ["note", "description"] {
        let text = tag(tags, key).trim().to_ascii_lowercase();
        if text.contains("no golf")
            || text.contains("prohibited")
            || text.contains("not allowed")
            || text.contains("crossing")
        {
            continue;
        }
        if text.contains("golf cart path") || text.contains("cartpath") || text.contains("cart path")
        {
            return true;
        }
    }
    false
}

pub fn get_way_class_and_multiplier(
    tags: &HashMap<String, String>,
    weights: &RouteWeights,
    way_nodes: &[i64],
    safe_crossing_nodes: &FxHashSet<i64>,
    node_busy_flags: &FxHashMap<i64, u8>,
) -> (InfraType, f64) {
    if is_golf_path_way(tags) {
        return (InfraType::Blocked, 999_999.0);
    }

    let highway_owned = tag(tags, "highway").trim().to_ascii_lowercase();
    let highway = highway_owned.as_str();
    let cycleway = tag(tags, "cycleway");
    let cycleway_left = tag(tags, "cycleway:left");
    let cycleway_right = tag(tags, "cycleway:right");
    let cycleway_both = tag(tags, "cycleway:both");
    let sidewalk = tag(tags, "sidewalk");
    let bicycle_owned = tag(tags, "bicycle").trim().to_ascii_lowercase();
    let bicycle = bicycle_owned.as_str();

    // Explicitly prohibited or illegal ways must never leak into the routable graph.
    if matches!(bicycle, "no" | "prohibited") {
        return (InfraType::Blocked, 999_999.0);
    }
    if matches!(
        highway,
        "motorway" | "motorway_link" | "trunk" | "trunk_link" | "steps" | "construction" | "proposed"
    ) {
        return (InfraType::Blocked, 999_999.0);
    }
    if highway == "busway" {
        if matches!(bicycle, "yes" | "designated" | "permissive") {
            return (InfraType::BusyWithLane, weights.busy_with_lane);
        }
        return (InfraType::Blocked, 999_999.0);
    }

    let is_crossing =
        tag(tags, "footway") == "crossing" || cycleway == "crossing" || highway == "crossing";
    if is_crossing && !way_nodes.is_empty() {
        let mut intersects_busy = false;
        let mut intersects_safe_node = false;

        for &nid in way_nodes {
            if let Some(&bits) = node_busy_flags.get(&nid) {
                if (bits & HW_BUSY_BIT) != 0 {
                    intersects_busy = true;
                }
            }
            if safe_crossing_nodes.contains(&nid) {
                intersects_safe_node = true;
            }
        }

        if intersects_busy {
            if intersects_safe_node || is_safe_crossing_way_tags(tags) {
                return (InfraType::CrossingSafe, weights.crossing_safe);
            } else {
                return (InfraType::CrossingUnsafe, weights.crossing_unsafe);
            }
        } else {
            return (InfraType::CrossingSafe, weights.crossing_safe);
        }
    }

    let (lanes, _) = parse_lanes_strict(tags);

    let has_sidewalk = matches!(sidewalk, "yes" | "both" | "left" | "right" | "shared")
        || tags.contains_key("sidewalk:left")
        || tags.contains_key("sidewalk:right")
        || tags.contains_key("sidewalk:both");

    let has_track = cycleway == "track"
        || cycleway_left == "track"
        || cycleway_right == "track"
        || cycleway_both == "track";

    let has_bike_lane = matches!(cycleway, "lane" | "opposite_lane")
        || matches!(cycleway_left, "lane" | "opposite_lane")
        || matches!(cycleway_right, "lane" | "opposite_lane")
        || matches!(cycleway_both, "lane" | "opposite_lane");

    let is_sidewalk_way = tag(tags, "footway") == "sidewalk";
    let surface = tag(tags, "surface").to_ascii_lowercase();
    let access_tag = tag(tags, "access").trim().to_ascii_lowercase();
    let has_explicit_bike_allow = matches!(bicycle, "yes" | "designated" | "permissive");
    let is_private_path =
        matches!(access_tag.as_str(), "private" | "no") && !has_explicit_bike_allow;
    let is_shared_or_paved_path = highway == "path"
        && !is_sidewalk_way
        && !is_private_path
        && !matches!(bicycle, "no" | "private")
        && (matches!(tag(tags, "segregated"), "no" | "yes")
            || matches!(surface.as_str(), "paved" | "asphalt" | "concrete"));

    if highway == "cycleway"
        || (matches!(highway, "path" | "footway")
            && !is_sidewalk_way
            && matches!(bicycle, "yes" | "designated"))
        || is_shared_or_paved_path
        || has_track
    {
        return (InfraType::SeparatedPath, weights.separated_path);
    }

    if lanes >= 4 {
        if has_bike_lane {
            return (InfraType::BusyWithLane, weights.busy_with_lane);
        } else if !has_sidewalk {
            return (InfraType::Blocked, 999_999.0);
        } else {
            return (InfraType::SidewalkForced, weights.sidewalk_forced);
        }
    }

    let has_sharrow = cycleway == "shared_lane"
        || cycleway_left == "shared_lane"
        || cycleway_right == "shared_lane"
        || cycleway_both == "shared_lane";

    if matches!(highway, "footway" | "pedestrian" | "path") || is_sidewalk_way {
        return (InfraType::Sidewalk, weights.sidewalk);
    }

    if matches!(highway, "residential" | "living_street" | "service") {
        if has_sharrow {
            return (InfraType::SharrowMinor, weights.sharrow_minor);
        } else {
            return (InfraType::Residential, weights.residential);
        }
    }

    if is_busy_highway_str(highway) {
        if has_bike_lane {
            let is_designated = matches!(bicycle, "yes" | "designated");
            if is_designated
                && lanes <= 2
                && matches!(highway, "tertiary" | "tertiary_link" | "unclassified")
            {
                return (InfraType::SharrowMinor, weights.sharrow_minor);
            } else {
                return (InfraType::BusyWithLane, weights.busy_with_lane);
            }
        } else if has_sharrow {
            let is_designated = matches!(bicycle, "yes" | "designated");
            if is_designated
                && lanes <= 2
                && matches!(highway, "tertiary" | "tertiary_link" | "unclassified")
            {
                return (InfraType::SharrowMinor, weights.sharrow_minor);
            } else {
                return (InfraType::BusyWithSharrow, weights.busy_with_sharrow);
            }
        } else if has_sidewalk {
            return (InfraType::Sidewalk, weights.sidewalk);
        } else {
            return (InfraType::BusyUndesignated, weights.busy_undesignated);
        }
    }

    if has_bike_lane {
        return (InfraType::BusyWithLane, weights.busy_with_lane);
    }
    (InfraType::Residential, weights.residential)
}

pub fn bike_edge_direction(
    tags: &HashMap<String, String>,
    facility_type: &str,
) -> TravelDirection {
    let tv = |k: &str| tag(tags, k).trim().to_ascii_lowercase();
    let is_no = |v: &str| matches!(v, "no" | "0" | "false");
    let is_yes = |v: &str| matches!(v, "yes" | "1" | "true");

    let oneway = tv("oneway");
    let bike_oneway_primary = tv("oneway:bicycle");
    let bike_oneway = if !bike_oneway_primary.is_empty() {
        bike_oneway_primary
    } else {
        tv("bicycle:oneway")
    };

    let c0 = tv("cycleway");
    let c1 = tv("cycleway:left");
    let c2 = tv("cycleway:right");
    let c3 = tv("cycleway:both");
    let has_opp = [c0.as_str(), c1.as_str(), c2.as_str(), c3.as_str()]
        .iter()
        .any(|v| {
            matches!(
                *v,
                "opposite" | "opposite_lane" | "opposite_track" | "opposite_share_busway"
            )
        });
    let has_contraflow = has_opp
        || tv("cycleway:oneway") == "no"
        || tv("cycleway:left:oneway") == "no"
        || tv("cycleway:right:oneway") == "no"
        || tv("cycleway:both:oneway") == "no"
        || matches!(
            tv("bicycle:backward").as_str(),
            "yes" | "designated" | "permissive"
        );

    if facility_type == "Contra Flow Bike Lane" || is_no(&bike_oneway) || has_contraflow {
        return TravelDirection::Both;
    }
    if bike_oneway == "-1" {
        return TravelDirection::Reverse;
    }
    if is_yes(&bike_oneway) {
        return TravelDirection::Forward;
    }

    if oneway == "-1" {
        return TravelDirection::Reverse;
    }
    if is_yes(&oneway) {
        return TravelDirection::Forward;
    }

    TravelDirection::Both
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tags_from(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
            .collect()
    }

    #[test]
    fn blocks_golf_cart_paths_but_allows_normal_streets() {
        let weights = RouteWeights::default();
        let safe_nodes = FxHashSet::default();
        let busy_flags = FxHashMap::default();

        let cartpath_tags = tags_from(&[
            ("highway", "service"),
            ("golf", "cartpath"),
            ("golf_cart", "designated"),
        ]);
        assert!(is_golf_path_way(&cartpath_tags));
        let (infra, _) = get_way_class_and_multiplier(
            &cartpath_tags,
            &weights,
            &[1, 2],
            &safe_nodes,
            &busy_flags,
        );
        assert_eq!(infra, InfraType::Blocked);

        let cartpath_bike_yes = tags_from(&[
            ("highway", "path"),
            ("golf", "cartpath"),
            ("bicycle", "yes"),
            ("surface", "paved"),
        ]);
        assert_eq!(
            get_way_class_and_multiplier(
                &cartpath_bike_yes,
                &weights,
                &[1, 2],
                &safe_nodes,
                &busy_flags,
            )
            .0,
            InfraType::Blocked
        );

        let golf_cart_designated = tags_from(&[
            ("highway", "path"),
            ("golf_cart", "designated"),
        ]);
        assert!(is_golf_path_way(&golf_cart_designated));

        let note_cartpath = tags_from(&[
            ("highway", "track"),
            ("note", "Golf Cart path"),
        ]);
        assert!(is_golf_path_way(&note_cartpath));

        let normal_street = tags_from(&[
            ("highway", "residential"),
            ("name", "Golf Club Drive"),
        ]);
        assert!(!is_golf_path_way(&normal_street));
        let (street_infra, _) = get_way_class_and_multiplier(
            &normal_street,
            &weights,
            &[1, 2],
            &safe_nodes,
            &busy_flags,
        );
        assert_eq!(street_infra, InfraType::Residential);

        let residential_golf_cart = tags_from(&[
            ("highway", "residential"),
            ("golf_cart", "designated"),
        ]);
        assert!(!is_golf_path_way(&residential_golf_cart));

        let cycleway_prohibition = tags_from(&[
            ("highway", "cycleway"),
            ("note", "No golf carts"),
        ]);
        assert!(!is_golf_path_way(&cycleway_prohibition));

        let trail_prohibition = tags_from(&[
            ("highway", "path"),
            ("surface", "paved"),
            ("note", "No golf carts allowed on cart path crossing"),
        ]);
        assert!(!is_golf_path_way(&trail_prohibition));
    }

    #[test]
    fn blocks_illegal_busway_steps_and_bicycle_no_while_honoring_overrides() {
        let weights = RouteWeights::default();
        let safe_nodes = FxHashSet::default();
        let busy_flags = FxHashMap::default();

        for blocked_tags in [
            tags_from(&[("highway", "busway"), ("bicycle", "no")]),
            tags_from(&[("highway", "busway")]),
            tags_from(&[("highway", "steps")]),
            tags_from(&[("highway", "steps"), ("bicycle", "yes")]),
            tags_from(&[("highway", "path"), ("bicycle", "no"), ("surface", "paved")]),
            tags_from(&[("highway", "footway"), ("bicycle", "prohibited")]),
            tags_from(&[("highway", "primary"), ("bicycle", "no")]),
        ] {
            let (infra, mult) = get_way_class_and_multiplier(
                &blocked_tags,
                &weights,
                &[1, 2],
                &safe_nodes,
                &busy_flags,
            );
            assert_eq!(infra, InfraType::Blocked, "expected blocked for {blocked_tags:?}");
            assert!(mult >= 100_000.0);
        }

        let allowed_busway = tags_from(&[("highway", "busway"), ("bicycle", "designated")]);
        assert_eq!(
            get_way_class_and_multiplier(&allowed_busway, &weights, &[1, 2], &safe_nodes, &busy_flags).0,
            InfraType::BusyWithLane
        );

        let allowed_path = tags_from(&[("highway", "path"), ("bicycle", "permissive"), ("surface", "paved")]);
        assert_eq!(
            get_way_class_and_multiplier(&allowed_path, &weights, &[1, 2], &safe_nodes, &busy_flags).0,
            InfraType::SeparatedPath
        );

        assert_eq!(parse_osm_layer(&tags_from(&[("tunnel", "yes")])), -1);
        assert_eq!(parse_osm_layer(&tags_from(&[("bridge", "yes")])), 1);
        assert_eq!(parse_osm_layer(&tags_from(&[("layer", "-2")])), -2);
        assert!(is_grade_separated_way(&tags_from(&[("bridge", "yes")])));
        assert!(!is_grade_separated_way(&tags_from(&[("highway", "residential")])));
    }
}
