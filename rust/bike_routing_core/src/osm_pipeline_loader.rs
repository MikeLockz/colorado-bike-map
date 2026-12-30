//! Fast parallel Rust OSM loader for the tile pipeline (`osm_conflation.py`, `road_markings.py`,
//! and `tools/extract_aerial_markings.py`).
//!
//! Powered by `osm_source` so it transparently streams either native `.osm.pbf` or Overpass `.json`
//! files without allocating millions of irrelevant Python dicts or untagged node tag maps.

use crate::osm_source::{load_osm_files, OsmLoadOptions};

pub struct FilteredOsmPipelineData {
    /// Referenced nodes only: `(node_id, lon, lat)`
    pub nodes: Vec<(i64, f64, f64)>,
    /// Tagged nodes (only those referenced by kept ways with relevant crossing/signal tags)
    pub node_tags: Vec<(i64, Vec<(String, String)>)>,
    /// Deduplicated highway/crossing ways: `(way_id, node_ids, tag_pairs)`
    pub ways: Vec<(i64, Vec<i64>, Vec<(String, String)>)>,
    /// Total kept way count across files
    pub total_ways_kept: usize,
}

/// Load & deduplicate highway/crossing OSM elements across `osm_files` (`.osm.pbf` or `.json`).
pub fn load_filtered_osm_files(
    osm_files: &[String],
    include_node_tags: bool,
) -> Result<FilteredOsmPipelineData, String> {
    let ds = load_osm_files(
        osm_files,
        OsmLoadOptions {
            include_node_tags,
            include_standalone_tagged_nodes: false,
            require_all_files: true,
        },
    )?;

    let nodes_out: Vec<(i64, f64, f64)> = ds
        .node_coords
        .into_iter()
        .map(|(nid, (lat, lon))| (nid, lon, lat))
        .collect();

    let node_tags_out: Vec<(i64, Vec<(String, String)>)> = if include_node_tags {
        ds.node_tags
            .into_iter()
            .filter(|(_, tags)| {
                tags.contains_key("highway")
                    || tags.contains_key("crossing")
                    || tags.contains_key("crossing:markings")
                    || tags.contains_key("bicycle")
                    || tags.contains_key("crossing:bicycle")
            })
            .map(|(nid, tags)| (nid, tags.into_iter().collect()))
            .collect()
    } else {
        Vec::new()
    };

    let ways_out: Vec<(i64, Vec<i64>, Vec<(String, String)>)> = ds
        .ways
        .into_iter()
        .map(|w| (w.id, w.nodes, w.tags.into_iter().collect()))
        .collect();

    let total_ways_kept = ways_out.len();
    Ok(FilteredOsmPipelineData {
        nodes: nodes_out,
        node_tags: node_tags_out,
        ways: ways_out,
        total_ways_kept,
    })
}
