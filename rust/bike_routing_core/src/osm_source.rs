//! Shared streaming OSM source loader supporting both native `.osm.pbf` (two-pass parallel
//! streaming via `osmpbf` + `rayon`) and Overpass `.json` (streaming `serde::de::SeqAccess`,
//! kept for unit test fixtures and legacy callers).
//!
//! Memory optimization design:
//! - Pass 1 (`.osm.pbf`): scans only ways and `route=bicycle` relations across blobs in parallel,
//!   propagating signed bicycle route metadata onto member ways and collecting the set of
//!   referenced node IDs (`FxHashSet<i64>`). Nodes are not decoded at all in Pass 1.
//! - Pass 2 (`.osm.pbf`): scans only nodes/dense-nodes across blobs in parallel, storing flat
//!   `(f64, f64)` coordinates for referenced nodes and sparse `HashMap<String, String>` tags ONLY
//!   for nodes that carry routing/crossing/signal/barrier tags (~1-2% of nodes). Zero `HashMap`
//!   allocations on untagged geometry nodes, zero `Vec<RawElement>` DOM.

use osmpbf::{BlobDecode, BlobReader, RelMemberType};
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};
use serde::de::{DeserializeSeed, IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::Deserialize;
use std::collections::HashMap;
use std::fmt;
use std::fs::File;
use std::io::BufReader;
use std::path::Path;

#[derive(Clone, Debug)]
pub struct OsmWay {
    pub id: i64,
    pub nodes: Vec<i64>,
    pub tags: HashMap<String, String>,
}

pub struct OsmDataset {
    /// Flat `(lat, lon)` coordinates for nodes referenced by kept ways (and standalone relevant
    /// tagged nodes when `OsmLoadOptions::include_standalone_tagged_nodes` is true).
    pub node_coords: FxHashMap<i64, (f64, f64)>,
    /// Sparse node tags ONLY for nodes that carry crossing/signal/barrier/bicycle/highway tags.
    pub node_tags: FxHashMap<i64, HashMap<String, String>>,
    /// Deduplicated highway/crossing ways with `route=bicycle` relation tags propagated.
    pub ways: Vec<OsmWay>,
}

#[derive(Clone, Copy, Debug)]
pub struct OsmLoadOptions {
    /// Populate `node_tags` for nodes carrying relevant crossing/signal/barrier/bicycle tags.
    pub include_node_tags: bool,
    /// Retain standalone (unreferenced) nodes if they carry relevant crossing/signal tags.
    pub include_standalone_tagged_nodes: bool,
    /// Return an error if any configured path does not exist on disk.
    pub require_all_files: bool,
}

impl Default for OsmLoadOptions {
    fn default() -> Self {
        Self {
            include_node_tags: true,
            include_standalone_tagged_nodes: true,
            require_all_files: true,
        }
    }
}

#[derive(Clone, Debug)]
struct BikeRouteInfo {
    network: &'static str,
    rank: u8,
    name: String,
    ref_val: String,
}

impl BikeRouteInfo {
    #[inline]
    fn score(&self) -> (u8, u8, u8) {
        (
            self.rank,
            u8::from(!self.name.is_empty()),
            u8::from(!self.ref_val.is_empty()),
        )
    }

    fn is_better_than(&self, other: &Self) -> bool {
        let s1 = self.score();
        let s2 = other.score();
        if s1 != s2 {
            return s1 > s2;
        }
        // Deterministic tie-breaker across parallel blob reduction
        (self.name.as_str(), self.ref_val.as_str()) < (other.name.as_str(), other.ref_val.as_str())
    }
}

#[inline]
fn bike_route_network_rank(raw: &str) -> u8 {
    match raw.trim().to_ascii_lowercase().as_str() {
        "ncn" => 3,
        "rcn" => 2,
        "lcn" => 1,
        _ => 0,
    }
}

#[inline]
fn normalize_bike_route_network(raw: &str) -> (&'static str, u8) {
    match raw.trim().to_ascii_lowercase().as_str() {
        "ncn" => ("ncn", 3),
        "rcn" => ("rcn", 2),
        _ => ("lcn", 1),
    }
}

#[inline]
pub fn is_pbf_path(path: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    lower.ends_with(".pbf")
}

/// Returns true if a node tag key is relevant to routing, crossings, signals, barriers, or
/// road markings. Untagged nodes and nodes with only metadata tags skip `HashMap` allocation.
#[inline]
pub fn is_relevant_node_tag_key(key: &str) -> bool {
    matches!(
        key,
        "highway"
            | "crossing"
            | "traffic_signals"
            | "flashing_lights"
            | "bicycle"
            | "barrier"
            | "lanes"
            | "lanes:forward"
            | "lanes:backward"
    ) || key.starts_with("crossing:")
        || key.starts_with("traffic_signals:")
        || key.starts_with("bicycle:")
        || key.starts_with("signal:")
}

#[inline]
fn is_kept_way_tag(k: &str, v: &str) -> bool {
    k == "highway"
        || k == "bike_route_network"
        || (matches!(k, "footway" | "cycleway" | "path") && v.eq_ignore_ascii_case("crossing"))
}

fn is_kept_way_map(tags: &HashMap<String, String>) -> bool {
    tags.iter().any(|(k, v)| is_kept_way_tag(k, v))
}

fn merge_bike_route_membership(
    dst: &mut FxHashMap<i64, BikeRouteInfo>,
    src: FxHashMap<i64, BikeRouteInfo>,
) {
    for (wid, info) in src {
        match dst.get_mut(&wid) {
            Some(prev) => {
                if info.is_better_than(prev) {
                    *prev = info;
                }
            }
            None => {
                dst.insert(wid, info);
            }
        }
    }
}

fn insert_bike_route_member(
    map: &mut FxHashMap<i64, BikeRouteInfo>,
    way_id: i64,
    info: &BikeRouteInfo,
) {
    match map.get_mut(&way_id) {
        Some(prev) => {
            if info.is_better_than(prev) {
                *prev = info.clone();
            }
        }
        None => {
            map.insert(way_id, info.clone());
        }
    }
}

fn apply_bike_route_membership_to_ways(
    ways: &mut [OsmWay],
    membership: &FxHashMap<i64, BikeRouteInfo>,
) {
    if membership.is_empty() {
        return;
    }
    for way in ways.iter_mut() {
        let Some(info) = membership.get(&way.id) else {
            continue;
        };
        let prev_rank = way
            .tags
            .get("bike_route_network")
            .map(|s| bike_route_network_rank(s))
            .unwrap_or(0);
        if info.rank >= prev_rank {
            way.tags
                .insert("bike_route_network".to_string(), info.network.to_string());
            if !info.name.is_empty() {
                way.tags
                    .insert("bike_route_name".to_string(), info.name.clone());
            }
            if !info.ref_val.is_empty() {
                way.tags
                    .insert("bike_route_ref".to_string(), info.ref_val.clone());
            }
        }
    }
}

fn parse_bike_route_relation<'a, I>(tags_iter: I) -> Option<BikeRouteInfo>
where
    I: Iterator<Item = (&'a str, &'a str)>,
{
    let mut is_type_route = false;
    let mut is_route_bicycle = false;
    let mut raw_network: Option<&str> = None;
    let mut name: Option<&str> = None;
    let mut ref_val: Option<&str> = None;

    for (k, v) in tags_iter {
        match k {
            "type" => is_type_route = v == "route",
            "route" => is_route_bicycle = v == "bicycle",
            "network" => raw_network = Some(v),
            "name" => name = Some(v),
            "ref" => ref_val = Some(v),
            _ => {}
        }
    }

    if !is_type_route || !is_route_bicycle {
        return None;
    }

    let raw_net = raw_network.unwrap_or("").trim();
    let clean_name = name.unwrap_or("").trim();
    let clean_ref = ref_val.unwrap_or("").trim();

    let explicit_rank = bike_route_network_rank(raw_net);
    if explicit_rank == 0 && clean_name.is_empty() && clean_ref.is_empty() {
        return None;
    }

    let (network, rank) = normalize_bike_route_network(raw_net);
    Some(BikeRouteInfo {
        network,
        rank,
        name: clean_name.to_string(),
        ref_val: clean_ref.to_string(),
    })
}

struct PbfPass1Acc {
    ways: Vec<OsmWay>,
    rel_membership: FxHashMap<i64, BikeRouteInfo>,
    error: Option<String>,
}

impl Default for PbfPass1Acc {
    fn default() -> Self {
        Self {
            ways: Vec::new(),
            rel_membership: FxHashMap::default(),
            error: None,
        }
    }
}

struct PbfPass2Acc {
    coords: Vec<(i64, (f64, f64))>,
    tags: Vec<(i64, HashMap<String, String>)>,
    error: Option<String>,
}

impl Default for PbfPass2Acc {
    fn default() -> Self {
        Self {
            coords: Vec::new(),
            tags: Vec::new(),
            error: None,
        }
    }
}

fn load_single_pbf(
    path: &str,
    options: OsmLoadOptions,
    seen_ways: &mut FxHashSet<i64>,
    ways_out: &mut Vec<OsmWay>,
    node_coords: &mut FxHashMap<i64, (f64, f64)>,
    node_tags: &mut FxHashMap<i64, HashMap<String, String>>,
) -> Result<(), String> {
    // Pass 1: parallel scan of ways + route=bicycle relations (skipping nodes entirely).
    let reader1 = BlobReader::from_path(path)
        .map_err(|e| format!("Failed to open PBF {}: {}", path, e))?;

    let pass1 = reader1
        .par_bridge()
        .fold(PbfPass1Acc::default, |mut acc, blob_res| {
            if acc.error.is_some() {
                return acc;
            }
            let blob = match blob_res {
                Ok(b) => b,
                Err(e) => {
                    acc.error = Some(format!("Failed reading PBF blob in {}: {}", path, e));
                    return acc;
                }
            };
            let block = match blob.decode() {
                Ok(BlobDecode::OsmData(block)) => block,
                Ok(_) => return acc,
                Err(e) => {
                    acc.error = Some(format!("Failed decoding PBF blob in {}: {}", path, e));
                    return acc;
                }
            };

            for group in block.groups() {
                for way in group.ways() {
                    if !way.tags().any(|(k, v)| is_kept_way_tag(k, v)) {
                        continue;
                    }
                    let nodes: Vec<i64> = way.refs().collect();
                    if nodes.is_empty() {
                        continue;
                    }
                    let mut tags = HashMap::new();
                    for (k, v) in way.tags() {
                        tags.insert(k.to_string(), v.to_string());
                    }
                    acc.ways.push(OsmWay {
                        id: way.id(),
                        nodes,
                        tags,
                    });
                }

                for rel in group.relations() {
                    if let Some(info) = parse_bike_route_relation(rel.tags()) {
                        for member in rel.members() {
                            if member.member_type == RelMemberType::Way {
                                insert_bike_route_member(
                                    &mut acc.rel_membership,
                                    member.member_id,
                                    &info,
                                );
                            }
                        }
                    }
                }
            }
            acc
        })
        .reduce(PbfPass1Acc::default, |mut a, mut b| {
            if a.error.is_some() {
                return a;
            }
            if b.error.is_some() {
                return b;
            }
            if a.ways.len() < b.ways.len() {
                std::mem::swap(&mut a.ways, &mut b.ways);
            }
            a.ways.extend(b.ways);
            if a.rel_membership.len() < b.rel_membership.len() {
                std::mem::swap(&mut a.rel_membership, &mut b.rel_membership);
            }
            merge_bike_route_membership(&mut a.rel_membership, b.rel_membership);
            a
        });

    if let Some(err) = pass1.error {
        return Err(err);
    }

    let mut local_ways = pass1.ways;
    // Canonical OSM ID order guarantees deterministic graph construction across CPU counts.
    local_ways.sort_unstable_by_key(|w| w.id);
    apply_bike_route_membership_to_ways(&mut local_ways, &pass1.rel_membership);

    let mut referenced_nodes: FxHashSet<i64> = FxHashSet::default();
    let start_idx = ways_out.len();
    for way in local_ways {
        if !seen_ways.insert(way.id) {
            continue;
        }
        for &nid in &way.nodes {
            if !node_coords.contains_key(&nid) {
                referenced_nodes.insert(nid);
            }
        }
        ways_out.push(way);
    }
    let _ = start_idx;

    if referenced_nodes.is_empty() && !options.include_standalone_tagged_nodes {
        return Ok(());
    }

    // Pass 2: parallel scan of nodes/dense-nodes for referenced coords + sparse relevant tags.
    let reader2 = BlobReader::from_path(path)
        .map_err(|e| format!("Failed to reopen PBF {}: {}", path, e))?;

    let include_node_tags = options.include_node_tags;
    let include_standalone = options.include_standalone_tagged_nodes;

    let pass2 = reader2
        .par_bridge()
        .fold(PbfPass2Acc::default, |mut acc, blob_res| {
            if acc.error.is_some() {
                return acc;
            }
            let blob = match blob_res {
                Ok(b) => b,
                Err(e) => {
                    acc.error = Some(format!("Failed reading PBF blob in {}: {}", path, e));
                    return acc;
                }
            };
            let block = match blob.decode() {
                Ok(BlobDecode::OsmData(block)) => block,
                Ok(_) => return acc,
                Err(e) => {
                    acc.error = Some(format!("Failed decoding PBF blob in {}: {}", path, e));
                    return acc;
                }
            };

            for group in block.groups() {
                for dn in group.dense_nodes() {
                    let nid = dn.id();
                    let in_ref = referenced_nodes.contains(&nid);
                    if !in_ref && !include_standalone {
                        continue;
                    }
                    let has_rel_tags = if include_node_tags || !in_ref {
                        dn.tags().any(|(k, _)| is_relevant_node_tag_key(k))
                    } else {
                        false
                    };
                    if in_ref || has_rel_tags {
                        acc.coords.push((nid, (dn.lat(), dn.lon())));
                    }
                    if include_node_tags && has_rel_tags {
                        let mut map = HashMap::new();
                        for (k, v) in dn.tags() {
                            map.insert(k.to_string(), v.to_string());
                        }
                        acc.tags.push((nid, map));
                    }
                }

                for node in group.nodes() {
                    let nid = node.id();
                    let in_ref = referenced_nodes.contains(&nid);
                    if !in_ref && !include_standalone {
                        continue;
                    }
                    let has_rel_tags = if include_node_tags || !in_ref {
                        node.tags().any(|(k, _)| is_relevant_node_tag_key(k))
                    } else {
                        false
                    };
                    if in_ref || has_rel_tags {
                        acc.coords.push((nid, (node.lat(), node.lon())));
                    }
                    if include_node_tags && has_rel_tags {
                        let mut map = HashMap::new();
                        for (k, v) in node.tags() {
                            map.insert(k.to_string(), v.to_string());
                        }
                        acc.tags.push((nid, map));
                    }
                }
            }
            acc
        })
        .reduce(PbfPass2Acc::default, |mut a, mut b| {
            if a.error.is_some() {
                return a;
            }
            if b.error.is_some() {
                return b;
            }
            if a.coords.len() < b.coords.len() {
                std::mem::swap(&mut a.coords, &mut b.coords);
            }
            a.coords.extend(b.coords);
            if a.tags.len() < b.tags.len() {
                std::mem::swap(&mut a.tags, &mut b.tags);
            }
            a.tags.extend(b.tags);
            a
        });

    if let Some(err) = pass2.error {
        return Err(err);
    }

    node_coords.reserve(pass2.coords.len());
    for (nid, coord) in pass2.coords {
        node_coords.entry(nid).or_insert(coord);
    }
    if include_node_tags {
        node_tags.reserve(pass2.tags.len());
        for (nid, tags) in pass2.tags {
            node_tags
                .entry(nid)
                .and_modify(|existing| {
                    for (k, v) in &tags {
                        existing.insert(k.clone(), v.clone());
                    }
                })
                .or_insert(tags);
        }
    }

    Ok(())
}

// --- Streaming JSON loader (for unit test fixtures & legacy JSON files) ---

#[derive(Deserialize)]
struct RawJsonRelMember {
    #[serde(rename = "type")]
    mtype: Option<String>,
    #[serde(rename = "ref")]
    mref: Option<i64>,
}

#[derive(Deserialize)]
struct RawJsonElement {
    #[serde(rename = "type")]
    el_type: String,
    id: Option<i64>,
    lat: Option<f64>,
    lon: Option<f64>,
    #[serde(default)]
    nodes: Option<Vec<i64>>,
    #[serde(default)]
    members: Option<Vec<RawJsonRelMember>>,
    #[serde(default)]
    tags: Option<HashMap<String, serde_json::Value>>,
}

fn json_val_to_string(v: &serde_json::Value) -> String {
    match v {
        serde_json::Value::String(s) => s.clone(),
        serde_json::Value::Number(n) => n.to_string(),
        serde_json::Value::Bool(b) => b.to_string(),
        serde_json::Value::Null => String::new(),
        other => other.to_string(),
    }
}

fn convert_json_tags(raw: HashMap<String, serde_json::Value>) -> HashMap<String, String> {
    let mut out = HashMap::with_capacity(raw.len());
    for (k, v) in raw {
        if !v.is_null() {
            out.insert(k, json_val_to_string(&v));
        }
    }
    out
}

struct JsonStreamState {
    include_node_tags: bool,
    raw_nodes: Vec<(i64, f64, f64)>,
    tagged_nodes: Vec<(i64, f64, f64, HashMap<String, String>)>,
    ways: Vec<OsmWay>,
    rel_membership: FxHashMap<i64, BikeRouteInfo>,
}

struct ElementsSeqSeed<'a> {
    state: &'a mut JsonStreamState,
}

impl<'de, 'a> DeserializeSeed<'de> for ElementsSeqSeed<'a> {
    type Value = ();

    fn deserialize<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        struct SeqVisitor<'a> {
            state: &'a mut JsonStreamState,
        }

        impl<'de, 'a> Visitor<'de> for SeqVisitor<'a> {
            type Value = ();

            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("a sequence of OSM elements")
            }

            fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
            where
                A: SeqAccess<'de>,
            {
                while let Some(el) = seq.next_element::<RawJsonElement>()? {
                    match el.el_type.as_str() {
                        "node" => {
                            if let (Some(id), Some(lat), Some(lon)) = (el.id, el.lat, el.lon) {
                                let mut stored_tagged = false;
                                if let Some(raw_tags) = el.tags {
                                    if !raw_tags.is_empty()
                                        && raw_tags
                                            .keys()
                                            .any(|k| is_relevant_node_tag_key(k.as_str()))
                                    {
                                        if self.state.include_node_tags {
                                            let tags = convert_json_tags(raw_tags);
                                            self.state.tagged_nodes.push((id, lat, lon, tags));
                                            stored_tagged = true;
                                        }
                                    }
                                }
                                if !stored_tagged {
                                    self.state.raw_nodes.push((id, lat, lon));
                                }
                            }
                        }
                        "way" => {
                            if let (Some(id), Some(nodes)) = (el.id, el.nodes) {
                                let tags = el.tags.map(convert_json_tags).unwrap_or_default();
                                if is_kept_way_map(&tags) {
                                    self.state.ways.push(OsmWay { id, nodes, tags });
                                }
                            }
                        }
                        "relation" => {
                            if let (Some(members), Some(raw_tags)) = (el.members, el.tags) {
                                let tags = convert_json_tags(raw_tags);
                                if let Some(info) = parse_bike_route_relation(
                                    tags.iter().map(|(k, v)| (k.as_str(), v.as_str())),
                                ) {
                                    for m in members {
                                        if m.mtype.as_deref() == Some("way") {
                                            if let Some(wid) = m.mref {
                                                insert_bike_route_member(
                                                    &mut self.state.rel_membership,
                                                    wid,
                                                    &info,
                                                );
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        _ => {}
                    }
                }
                Ok(())
            }
        }

        deserializer.deserialize_seq(SeqVisitor { state: self.state })
    }
}

struct OsmJsonRootSeed<'a> {
    state: &'a mut JsonStreamState,
}

impl<'de, 'a> DeserializeSeed<'de> for OsmJsonRootSeed<'a> {
    type Value = ();

    fn deserialize<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        struct RootVisitor<'a> {
            state: &'a mut JsonStreamState,
        }

        impl<'de, 'a> Visitor<'de> for RootVisitor<'a> {
            type Value = ();

            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("an OSM JSON object with an elements array")
            }

            fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
            where
                A: MapAccess<'de>,
            {
                while let Some(key) = map.next_key::<String>()? {
                    if key == "elements" {
                        map.next_value_seed(ElementsSeqSeed { state: self.state })?;
                    } else {
                        let _ = map.next_value::<IgnoredAny>()?;
                    }
                }
                Ok(())
            }
        }

        deserializer.deserialize_map(RootVisitor { state: self.state })
    }
}

fn load_single_json(
    path: &str,
    options: OsmLoadOptions,
    seen_ways: &mut FxHashSet<i64>,
    ways_out: &mut Vec<OsmWay>,
    node_coords: &mut FxHashMap<i64, (f64, f64)>,
    node_tags: &mut FxHashMap<i64, HashMap<String, String>>,
) -> Result<(), String> {
    let file =
        File::open(path).map_err(|e| format!("Failed to open OSM file {}: {}", path, e))?;
    let reader = BufReader::with_capacity(1024 * 1024, file);
    let mut de = serde_json::Deserializer::from_reader(reader);

    let mut state = JsonStreamState {
        include_node_tags: options.include_node_tags,
        raw_nodes: Vec::new(),
        tagged_nodes: Vec::new(),
        ways: Vec::new(),
        rel_membership: FxHashMap::default(),
    };

    OsmJsonRootSeed { state: &mut state }
        .deserialize(&mut de)
        .map_err(|e| format!("Failed to parse OSM file {}: {}", path, e))?;

    apply_bike_route_membership_to_ways(&mut state.ways, &state.rel_membership);

    let mut referenced_nodes: FxHashSet<i64> = FxHashSet::default();
    for way in state.ways {
        if !seen_ways.insert(way.id) {
            continue;
        }
        for &nid in &way.nodes {
            referenced_nodes.insert(nid);
        }
        ways_out.push(way);
    }

    for (nid, lat, lon) in state.raw_nodes {
        if referenced_nodes.contains(&nid) {
            node_coords.entry(nid).or_insert((lat, lon));
        }
    }
    for (nid, lat, lon, tags) in state.tagged_nodes {
        let in_ref = referenced_nodes.contains(&nid);
        if in_ref || options.include_standalone_tagged_nodes {
            node_coords.entry(nid).or_insert((lat, lon));
            if options.include_node_tags {
                node_tags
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

    Ok(())
}

/// Load and merge one or more `.osm.pbf` or `.json` files using the shared streaming loader.
pub fn load_osm_files(osm_files: &[String], options: OsmLoadOptions) -> Result<OsmDataset, String> {
    let mut seen_ways: FxHashSet<i64> = FxHashSet::default();
    let mut ways: Vec<OsmWay> = Vec::new();
    let mut node_coords: FxHashMap<i64, (f64, f64)> = FxHashMap::default();
    let mut node_tags: FxHashMap<i64, HashMap<String, String>> = FxHashMap::default();

    for path in osm_files {
        if path.is_empty() || !Path::new(path).exists() {
            if options.require_all_files {
                return Err(format!("Missing required OSM file: {}", path));
            }
            continue;
        }
        if is_pbf_path(path) {
            load_single_pbf(
                path,
                options,
                &mut seen_ways,
                &mut ways,
                &mut node_coords,
                &mut node_tags,
            )?;
        } else {
            load_single_json(
                path,
                options,
                &mut seen_ways,
                &mut ways,
                &mut node_coords,
                &mut node_tags,
            )?;
        }
    }

    Ok(OsmDataset {
        node_coords,
        node_tags,
        ways,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn test_json_streaming_sparse_tags_and_bike_relations() {
        let dir = std::env::temp_dir();
        let path = dir.join(format!("test_osm_source_{}.json", std::process::id()));
        let json_payload = r#"{
            "elements": [
                {"type":"node","id":1,"lat":40.015,"lon":-105.270},
                {"type":"node","id":2,"lat":40.016,"lon":-105.265,"tags":{"highway":"traffic_signals","crossing":"traffic_signals"}},
                {"type":"node","id":3,"lat":40.017,"lon":-105.260,"tags":{"source":"survey"}},
                {"type":"node","id":99,"lat":40.020,"lon":-105.250,"tags":{"amenity":"bench"}},
                {"type":"way","id":100,"nodes":[1,2,3],"tags":{"highway":"cycleway","name":"Creek Path"}},
                {"type":"way","id":200,"nodes":[1,99],"tags":{"building":"yes"}},
                {"type":"relation","id":500,"members":[{"type":"way","ref":100}],"tags":{"type":"route","route":"bicycle","network":"lcn","name":"Local Spur"}},
                {"type":"relation","id":501,"members":[{"type":"way","ref":100}],"tags":{"type":"route","route":"bicycle","network":"rcn","name":"US 36 Bikeway","ref":"US36"}}
            ]
        }"#;
        let mut f = File::create(&path).unwrap();
        f.write_all(json_payload.as_bytes()).unwrap();
        drop(f);

        let ds = load_osm_files(
            &[path.to_string_lossy().to_string()],
            OsmLoadOptions::default(),
        )
        .unwrap();
        let _ = std::fs::remove_file(&path);

        assert_eq!(ds.ways.len(), 1);
        assert_eq!(ds.ways[0].id, 100);
        // Higher-ranked RCN relation wins over LCN
        assert_eq!(
            ds.ways[0].tags.get("bike_route_network").map(|s| s.as_str()),
            Some("rcn")
        );
        assert_eq!(
            ds.ways[0].tags.get("bike_route_name").map(|s| s.as_str()),
            Some("US 36 Bikeway")
        );
        assert_eq!(
            ds.ways[0].tags.get("bike_route_ref").map(|s| s.as_str()),
            Some("US36")
        );
        // Referenced nodes present, unreferenced building node 99 dropped
        assert!(ds.node_coords.contains_key(&1));
        assert!(ds.node_coords.contains_key(&2));
        assert!(ds.node_coords.contains_key(&3));
        assert!(!ds.node_coords.contains_key(&99));
        // Only node 2 has relevant tags; untagged node 1 and metadata-only node 3 have no tag entry
        assert_eq!(ds.node_tags.len(), 1);
        assert!(ds.node_tags.contains_key(&2));
        assert!(!ds.node_tags.contains_key(&1));
        assert!(!ds.node_tags.contains_key(&3));
    }
}
