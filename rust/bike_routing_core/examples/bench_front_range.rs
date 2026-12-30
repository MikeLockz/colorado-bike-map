use bike_routing_core::builder::build_graph_from_files;
use bike_routing_core::router::route_through_points;
use bike_routing_core::weights::RouteWeights;
use std::time::Instant;

fn main() {
    let base = "../../backend";
    let unified_pbf = format!("{}/front_range.osm.pbf", base);
    let osm = if std::path::Path::new(&unified_pbf).exists() {
        vec![unified_pbf]
    } else {
        vec![
            format!("{}/boulder_osm_data.json", base),
            format!("{}/broomfield_osm_data.json", base),
            format!("{}/front_range_corridor_osm_data.json", base),
        ]
    };
    let stress = vec![
        format!("{}/boulder_bike_stress_data.json", base),
        format!("{}/broomfield_bike_stress_data.json", base),
        format!("{}/boulder_county_bike_stress_data.json", base),
        format!("{}/drcog_bike_stress_data.json", base),
    ];
    let offstreet = vec![
        format!("{}/boulder_bike_offstreet_data.json", base),
        format!("{}/broomfield_bike_offstreet_data.json", base),
        format!("{}/boulder_county_bike_offstreet_data.json", base),
        format!("{}/drcog_bike_offstreet_data.json", base),
        format!("{}/cotrex_bike_offstreet_data.json", base),
    ];
    let elev_path = format!("{}/front_range_elevation_grid.bin", base);

    let weights = RouteWeights::default();
    let t0 = Instant::now();
    let g = build_graph_from_files(&osm, &stress, &offstreet, &weights, Some(&elev_path))
        .expect("build failed");
    let build_s = t0.elapsed().as_secs_f64();
    println!(
        "Built front_range in {:.2}s: {} nodes, {} edges, {} crossings, {} tag_sets",
        build_s,
        g.num_nodes(),
        g.num_edges(),
        g.crossings.len(),
        g.tag_sets.len(),
    );

    let t1 = Instant::now();
    let res = route_through_points(
        &g,
        &[
            (40.0085, -105.2435),
            (39.963, -105.166),
            (39.946, -105.125),
            (39.927, -105.080),
        ],
        &weights,
        1500.0,
    )
    .expect("route 1 failed");
    println!(
        "US-36 Boulder->Broomfield (2 wpts): {:.2} ms, {} segs, {:.2} mi, weight={:.1}",
        t1.elapsed().as_secs_f64() * 1000.0,
        res.segments.len(),
        res.total_length_meters / 1609.344,
        res.total_weight
    );

    let t2 = Instant::now();
    let res2 = route_through_points(
        &g,
        &[(40.0085, -105.2435), (39.927, -105.080)],
        &weights,
        1500.0,
    )
    .expect("route 2 failed");
    println!(
        "Boulder->Broomfield (direct): {:.2} ms, {} segs, {:.2} mi, weight={:.1}",
        t2.elapsed().as_secs_f64() * 1000.0,
        res2.segments.len(),
        res2.total_length_meters / 1609.344,
        res2.total_weight
    );
}
