use crate::graph::RoutingGraph;
use serde::{Deserialize, Serialize};
use std::fs::{self, File};
use std::io::{BufReader, BufWriter, Read, Write};
use std::path::Path;

pub const RUST_CACHE_MAGIC: &[u8; 8] = b"CBMRUST1";
pub const RUST_CACHE_FORMAT_VERSION: u32 = 3;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RustCacheMetadata {
    pub cache_format_version: u32,
    pub graph_build_version: u32,
    pub region_id: String,
    pub created_at: String,
    pub config_fingerprint: String,
    pub source_hashes_json: String,
    pub node_count: usize,
    pub edge_count: usize,
}

pub fn save_rust_cache(
    cache_path: &str,
    graph: &RoutingGraph,
    metadata: &RustCacheMetadata,
    bike_routes_json: &str,
) -> Result<(), String> {
    let path = Path::new(cache_path);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("Failed to create cache dir {}: {}", parent.display(), e))?;
    }

    let tmp_path = format!("{}.{}.tmp", cache_path, std::process::id());
    {
        let file = File::create(&tmp_path)
            .map_err(|e| format!("Failed to create temp cache file {}: {}", tmp_path, e))?;
        let mut writer = BufWriter::with_capacity(256 * 1024, file);
        writer
            .write_all(RUST_CACHE_MAGIC)
            .map_err(|e| format!("Failed writing magic: {}", e))?;
        writer
            .write_all(&RUST_CACHE_FORMAT_VERSION.to_le_bytes())
            .map_err(|e| format!("Failed writing format version: {}", e))?;

        let meta_bytes =
            serde_json::to_vec(metadata).map_err(|e| format!("Metadata serialize error: {}", e))?;
        writer
            .write_all(&(meta_bytes.len() as u32).to_le_bytes())
            .map_err(|e| format!("Failed writing metadata len: {}", e))?;
        writer
            .write_all(&meta_bytes)
            .map_err(|e| format!("Failed writing metadata: {}", e))?;

        let routes_bytes = bike_routes_json.as_bytes();
        writer
            .write_all(&(routes_bytes.len() as u32).to_le_bytes())
            .map_err(|e| format!("Failed writing bike routes len: {}", e))?;
        writer
            .write_all(routes_bytes)
            .map_err(|e| format!("Failed writing bike routes: {}", e))?;

        bincode::serialize_into(&mut writer, graph)
            .map_err(|e| format!("Failed serializing graph: {}", e))?;
        writer.flush().map_err(|e| format!("Flush error: {}", e))?;
        writer
            .get_ref()
            .sync_all()
            .map_err(|e| format!("Fsync error: {}", e))?;
    }

    fs::rename(&tmp_path, cache_path)
        .map_err(|e| format!("Failed renaming {} -> {}: {}", tmp_path, cache_path, e))?;
    Ok(())
}

pub fn load_rust_cache(
    cache_path: &str,
    expected_build_version: u32,
    expected_region_id: &str,
    expected_config_fingerprint: &str,
    expected_source_hashes_json: &str,
) -> Result<(RoutingGraph, RustCacheMetadata, String), String> {
    let path = Path::new(cache_path);
    if !path.exists() {
        return Err("cache_missing".to_string());
    }

    let file = File::open(path).map_err(|e| format!("cache_open_failed: {}", e))?;
    let mut reader = BufReader::with_capacity(256 * 1024, file);

    let mut magic = [0u8; 8];
    reader
        .read_exact(&mut magic)
        .map_err(|e| format!("cache_corrupt_magic: {}", e))?;
    if &magic != RUST_CACHE_MAGIC {
        return Err("cache_magic_mismatch".to_string());
    }

    let mut ver_bytes = [0u8; 4];
    reader
        .read_exact(&mut ver_bytes)
        .map_err(|e| format!("cache_corrupt_version: {}", e))?;
    let format_ver = u32::from_le_bytes(ver_bytes);
    if format_ver != RUST_CACHE_FORMAT_VERSION {
        return Err(format!(
            "format_version_mismatch: got {}, expected {}",
            format_ver, RUST_CACHE_FORMAT_VERSION
        ));
    }

    let mut meta_len_bytes = [0u8; 4];
    reader
        .read_exact(&mut meta_len_bytes)
        .map_err(|e| format!("cache_corrupt_meta_len: {}", e))?;
    let meta_len = u32::from_le_bytes(meta_len_bytes) as usize;
    if meta_len > 16 * 1024 * 1024 {
        return Err("cache_meta_too_large".to_string());
    }
    let mut meta_bytes = vec![0u8; meta_len];
    reader
        .read_exact(&mut meta_bytes)
        .map_err(|e| format!("cache_corrupt_meta: {}", e))?;

    let metadata: RustCacheMetadata = serde_json::from_slice(&meta_bytes)
        .map_err(|e| format!("cache_meta_parse_failed: {}", e))?;

    // Validate metadata BEFORE deserializing the full graph!
    if metadata.graph_build_version != expected_build_version {
        return Err(format!(
            "build_version_mismatch: got {}, expected {}",
            metadata.graph_build_version, expected_build_version
        ));
    }
    if metadata.region_id != expected_region_id {
        return Err(format!(
            "region_id_mismatch: got {}, expected {}",
            metadata.region_id, expected_region_id
        ));
    }
    if metadata.config_fingerprint != expected_config_fingerprint {
        return Err("config_fingerprint_mismatch".to_string());
    }
    if metadata.source_hashes_json != expected_source_hashes_json {
        return Err("source_hashes_mismatch".to_string());
    }

    let mut routes_len_bytes = [0u8; 4];
    reader
        .read_exact(&mut routes_len_bytes)
        .map_err(|e| format!("cache_corrupt_routes_len: {}", e))?;
    let routes_len = u32::from_le_bytes(routes_len_bytes) as usize;
    if routes_len > 64 * 1024 * 1024 {
        return Err("cache_routes_too_large".to_string());
    }
    let mut routes_bytes = vec![0u8; routes_len];
    reader
        .read_exact(&mut routes_bytes)
        .map_err(|e| format!("cache_corrupt_routes: {}", e))?;
    let bike_routes_json =
        String::from_utf8(routes_bytes).map_err(|e| format!("cache_routes_utf8_failed: {}", e))?;

    let graph: RoutingGraph = bincode::deserialize_from(&mut reader)
        .map_err(|e| format!("graph_deserialize_failed: {}", e))?;
    Ok((graph, metadata, bike_routes_json))
}
