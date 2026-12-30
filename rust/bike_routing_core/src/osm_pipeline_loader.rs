//! Fast parallel Rust OSM JSON loader for the tile pipeline (`osm_conflation.py` & `road_markings.py`).
//!
//! Parses multiple Overpass JSON files in parallel with `rayon` + `serde_json`,
//! keeping only highway/crossing ways and their referenced nodes (plus tagged
//! crossing/signal nodes), avoiding allocating millions of irrelevant Python dicts.

use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use serde::Deserialize;
use std::fs::File;
use std::io::BufReader;

#[derive(Deserialize)]
struct RawOsmDoc {
    #[serde(default)]
    elements: Vec<RawOsmElement>,
}

#[derive(Deserialize)]
struct RawOsmElement {
    #[serde(rename = "type")]
    etype: String,
    id: Option<i64>,
    lat: Option<f64>,
    lon: Option<f64>,
    #[serde(default)]
    nodes: Option<Vec<i64>>,
    #[serde(default)]
    tags: Option<FxHashMap<String, String>>,
}

struct ParsedOsmFile {
    nodes: Vec<(i64, f64, f64, Option<FxHashMap<String, String>>)>,
    ways: Vec<(i64, Vec<i64>, FxHashMap<String, String>)>,
}

fn parse_single_osm_file(path: &str) -> Result<ParsedOsmFile, String> {
    let file = File::open(path).map_err(|e| format!("Failed to open {}: {}", path, e))?;
    let reader = BufReader::with_capacity(1024 * 1024, file);
    let doc: RawOsmDoc = serde_json::from_reader(reader)
        .map_err(|e| format!("Failed to parse {}: {}", path, e))?;

    let mut nodes = Vec::new();
    let mut ways = Vec::new();
    for el in doc.elements {
        match el.etype.as_str() {
            "node" => {
                if let (Some(id), Some(lat), Some(lon)) = (el.id, el.lat, el.lon) {
                    let tags = el.tags.filter(|t| !t.is_empty());
                    nodes.push((id, lon, lat, tags));
                }
            }
            "way" => {
                if let (Some(id), Some(nds), Some(tags)) = (el.id, el.nodes, el.tags) {
                    // Only keep ways with a `highway` tag or explicit crossing tags
                    if tags.contains_key("highway")
                        || tags.get("footway").map(|s| s.eq_ignore_ascii_case("crossing")).unwrap_or(false)
                        || tags.get("cycleway").map(|s| s.eq_ignore_ascii_case("crossing")).unwrap_or(false)
                        || tags.get("path").map(|s| s.eq_ignore_ascii_case("crossing")).unwrap_or(false)
                    {
                        ways.push((id, nds, tags));
                    }
                }
            }
            _ => {}
        }
    }
    Ok(ParsedOsmFile { nodes, ways })
}

pub struct FilteredOsmPipelineData {
    /// Referenced nodes only: `(node_id, lon, lat)`
    pub nodes: Vec<(i64, f64, f64)>,
    /// Tagged nodes (only those referenced by kept ways or tagged as highway=crossing)
    pub node_tags: Vec<(i64, Vec<(String, String)>)>,
    /// Deduplicated highway/crossing ways: `(way_id, node_ids, tag_pairs)`
    pub ways: Vec<(i64, Vec<i64>, Vec<(String, String)>)>,
    /// Total raw way count across files (including non-highway ways skipped or kept)
    pub total_ways_kept: usize,
}

/// Load & deduplicate highway/crossing OSM elements across `osm_files` in parallel.
pub fn load_filtered_osm_files(
    osm_files: &[String],
    include_node_tags: bool,
) -> Result<FilteredOsmPipelineData, String> {
    let parsed_results: Vec<Result<ParsedOsmFile, String>> = osm_files
        .par_iter()
        .map(|p| parse_single_osm_file(p))
        .collect();

    let mut all_nodes: FxHashMap<i64, (f64, f64)> = FxHashMap::default();
    let mut all_node_tags: FxHashMap<i64, FxHashMap<String, String>> = FxHashMap::default();
    let mut seen_ways: FxHashSet<i64> = FxHashSet::default();
    let mut ways_out: Vec<(i64, Vec<i64>, Vec<(String, String)>)> = Vec::new();
    let mut referenced_nodes: FxHashSet<i64> = FxHashSet::default();

    for res in parsed_results {
        let pf = res?;
        for (nid, lon, lat, tags_opt) in pf.nodes {
            if include_node_tags {
                all_nodes.insert(nid, (lon, lat));
            } else {
                all_nodes.entry(nid).or_insert((lon, lat));
            }
            if include_node_tags {
                if let Some(tags) = tags_opt {
                    let is_relevant = tags.contains_key("highway")
                        || tags.contains_key("crossing")
                        || tags.contains_key("crossing:markings")
                        || tags.contains_key("bicycle")
                        || tags.contains_key("crossing:bicycle");
                    if is_relevant {
                        all_node_tags
                            .entry(nid)
                            .and_modify(|existing| {
                                for (k, v) in &tags {
                                    existing.insert(k.clone(), v.clone());
                                }
                            })
                            .or_insert(tags);
                    }
                }
            }
        }
        for (wid, nds, tags) in pf.ways {
            if !seen_ways.insert(wid) {
                continue;
            }
            for &nid in &nds {
                referenced_nodes.insert(nid);
            }
            let tag_pairs: Vec<(String, String)> = tags.into_iter().collect();
            ways_out.push((wid, nds, tag_pairs));
        }
    }

    let mut nodes_out: Vec<(i64, f64, f64)> = Vec::with_capacity(referenced_nodes.len());
    for nid in &referenced_nodes {
        if let Some(&(lon, lat)) = all_nodes.get(nid) {
            nodes_out.push((*nid, lon, lat));
        }
    }

    let mut node_tags_out: Vec<(i64, Vec<(String, String)>)> = Vec::new();
    if include_node_tags {
        for (nid, tags) in all_node_tags {
            if referenced_nodes.contains(&nid) {
                node_tags_out.push((nid, tags.into_iter().collect()));
            }
        }
    }

    let total_ways_kept = ways_out.len();
    Ok(FilteredOsmPipelineData {
        nodes: nodes_out,
        node_tags: node_tags_out,
        ways: ways_out,
        total_ways_kept,
    })
}
