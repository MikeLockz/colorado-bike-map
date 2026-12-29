use crate::builder::build_graph_from_files;
use crate::cache::{
    load_rust_cache, save_rust_cache, RustCacheMetadata, RUST_CACHE_FORMAT_VERSION,
};
use crate::graph::RoutingGraph;
use crate::router::{route_through_points, RouteError};
use crate::weights::RouteWeights;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use std::collections::HashMap;
use std::sync::Arc;

#[pyclass(name = "RustRoutingGraph", frozen)]
pub struct PyRoutingGraph {
    inner: Arc<RoutingGraph>,
}

#[pymethods]
impl PyRoutingGraph {
    #[staticmethod]
    #[pyo3(signature = (osm_files, stress_files, offstreet_files, weights=None, elevation_grid_path=None))]
    fn build_from_files(
        py: Python<'_>,
        osm_files: Vec<String>,
        stress_files: Vec<String>,
        offstreet_files: Vec<String>,
        weights: Option<HashMap<String, f64>>,
        elevation_grid_path: Option<String>,
    ) -> PyResult<Self> {
        let route_weights = match weights {
            Some(ref map) => RouteWeights::from_map(map),
            None => RouteWeights::default(),
        };
        let graph = py
            .allow_threads(|| {
                build_graph_from_files(
                    &osm_files,
                    &stress_files,
                    &offstreet_files,
                    &route_weights,
                    elevation_grid_path.as_deref(),
                )
            })
            .map_err(PyRuntimeError::new_err)?;
        Ok(Self {
            inner: Arc::new(graph),
        })
    }

    #[staticmethod]
    fn load_cache(
        py: Python<'_>,
        cache_path: String,
        expected_build_version: u32,
        expected_region_id: String,
        expected_config_fingerprint: String,
        expected_source_hashes_json: String,
    ) -> PyResult<(Option<Self>, Option<String>, Option<String>, String)> {
        let res = py.allow_threads(|| {
            load_rust_cache(
                &cache_path,
                expected_build_version,
                &expected_region_id,
                &expected_config_fingerprint,
                &expected_source_hashes_json,
            )
        });
        match res {
            Ok((graph, meta, bike_routes_json)) => Ok((
                Some(Self {
                    inner: Arc::new(graph),
                }),
                Some(meta.created_at),
                Some(bike_routes_json),
                "hit".to_string(),
            )),
            Err(reason) => Ok((None, None, None, reason)),
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn save_cache(
        &self,
        py: Python<'_>,
        cache_path: String,
        graph_build_version: u32,
        region_id: String,
        created_at: String,
        config_fingerprint: String,
        source_hashes_json: String,
        bike_routes_json: String,
    ) -> PyResult<()> {
        let meta = RustCacheMetadata {
            cache_format_version: RUST_CACHE_FORMAT_VERSION,
            graph_build_version,
            region_id,
            created_at,
            config_fingerprint,
            source_hashes_json,
            node_count: self.inner.num_nodes(),
            edge_count: self.inner.num_edges(),
        };
        let inner = Arc::clone(&self.inner);
        py.allow_threads(|| save_rust_cache(&cache_path, &inner, &meta, &bike_routes_json))
            .map_err(PyRuntimeError::new_err)
    }

    fn number_of_nodes(&self) -> usize {
        self.inner.num_nodes()
    }

    fn number_of_edges(&self) -> usize {
        self.inner.num_edges()
    }

    fn find_nearest_node(&self, py: Python<'_>, lat: f64, lon: f64) -> Option<(u32, f64)> {
        let inner = Arc::clone(&self.inner);
        py.allow_threads(|| inner.find_nearest_node(lat, lon))
    }

    #[pyo3(signature = (points, weights=None, max_snap_distance_meters=1500.0))]
    fn route(
        &self,
        py: Python<'_>,
        points: Vec<(f64, f64)>,
        weights: Option<HashMap<String, f64>>,
        max_snap_distance_meters: f64,
    ) -> PyResult<Py<PyDict>> {
        let route_weights = match weights {
            Some(ref map) => RouteWeights::from_map(map),
            None => RouteWeights::default(),
        };
        let inner = Arc::clone(&self.inner);
        let result = py.allow_threads(|| {
            route_through_points(&inner, &points, &route_weights, max_snap_distance_meters)
        });

        match result {
            Ok(res) => {
                let dict = PyDict::new(py);
                let seg_list = PyList::empty(py);
                for seg in res.segments {
                    let s = PyDict::new(py);
                    let coords = vec![
                        vec![seg.coords[0][0], seg.coords[0][1]],
                        vec![seg.coords[1][0], seg.coords[1][1]],
                    ];
                    s.set_item("leg_index", seg.leg_index)?;
                    s.set_item("coords", coords)?;
                    s.set_item("type", seg.infra_type)?;
                    s.set_item("name", seg.name)?;
                    s.set_item("length", seg.length)?;
                    s.set_item("multiplier", seg.multiplier)?;
                    s.set_item("bikestress", seg.bikestress)?;
                    s.set_item("offstreet_type", seg.offstreet_type)?;
                    s.set_item("bicycles_allowed", seg.bicycles_allowed)?;
                    s.set_item("ebike_allowed", seg.ebike_allowed)?;
                    s.set_item("grade_pct", (seg.grade_pct as f64 * 10.0).round() / 10.0)?;
                    s.set_item("elevation_gain_m", (seg.elevation_gain_m as f64 * 10.0).round() / 10.0)?;
                    if let Some(se) = seg.start_elevation_m {
                        s.set_item("start_elevation_m", (se as f64 * 10.0).round() / 10.0)?;
                    }
                    if let Some(ee) = seg.end_elevation_m {
                        s.set_item("end_elevation_m", (ee as f64 * 10.0).round() / 10.0)?;
                    }
                    if !seg.bike_route_network.is_empty() {
                        s.set_item("bike_route_network", seg.bike_route_network)?;
                    }
                    if !seg.bike_route_name.is_empty() {
                        s.set_item("bike_route_name", seg.bike_route_name)?;
                    }
                    s.set_item("quality", seg.quality)?;
                    s.set_item("quality_color", seg.quality_color)?;
                    if seg.speed_mph > 0 {
                        s.set_item("speed_mph", seg.speed_mph)?;
                    }
                    if seg.arterial_adjacent {
                        s.set_item("arterial_adjacent", true)?;
                    }
                    if seg.crossing_major_roads > 0 {
                        s.set_item("crossing_major_roads", seg.crossing_major_roads)?;
                    }
                    seg_list.append(s)?;
                }
                let legs_list = PyList::empty(py);
                for leg in res.legs {
                    let l = PyDict::new(py);
                    l.set_item("leg_index", leg.leg_index)?;
                    l.set_item("segment_start", leg.segment_start)?;
                    l.set_item("segment_end", leg.segment_end)?;
                    l.set_item("distance_meters", leg.distance_meters)?;
                    l.set_item("total_weight", leg.total_weight)?;
                    l.set_item("start_snap_dist_meters", leg.start_snap_dist_meters)?;
                    l.set_item("end_snap_dist_meters", leg.end_snap_dist_meters)?;
                    legs_list.append(l)?;
                }
                dict.set_item("ok", true)?;
                dict.set_item("segments", seg_list)?;
                dict.set_item("legs", legs_list)?;
                dict.set_item("total_length_meters", res.total_length_meters)?;
                dict.set_item("total_weight", res.total_weight)?;
                dict.set_item("start_node_dist_meters", res.start_node_dist_meters)?;
                dict.set_item("end_node_dist_meters", res.end_node_dist_meters)?;
                Ok(dict.unbind())
            }
            Err(RouteError::NoNode { point_index }) => {
                let dict = PyDict::new(py);
                dict.set_item("ok", false)?;
                dict.set_item("error_kind", "no_node")?;
                dict.set_item("point_index", point_index)?;
                Ok(dict.unbind())
            }
            Err(RouteError::SnapTooFar {
                point_index,
                snap_distance_meters,
            }) => {
                let dict = PyDict::new(py);
                dict.set_item("ok", false)?;
                dict.set_item("error_kind", "snap_too_far")?;
                dict.set_item("point_index", point_index)?;
                dict.set_item("snap_distance_meters", snap_distance_meters)?;
                Ok(dict.unbind())
            }
            Err(RouteError::NoPath) => {
                let dict = PyDict::new(py);
                dict.set_item("ok", false)?;
                dict.set_item("error_kind", "no_path")?;
                Ok(dict.unbind())
            }
        }
    }

    #[pyo3(signature = (lat, lon, weights=None))]
    fn inspect_edge(
        &self,
        py: Python<'_>,
        lat: f64,
        lon: f64,
        weights: Option<HashMap<String, f64>>,
    ) -> PyResult<Option<Py<PyDict>>> {
        let route_weights = match weights {
            Some(ref map) => RouteWeights::from_map(map),
            None => RouteWeights::default(),
        };
        let inner = Arc::clone(&self.inner);
        let inspected = py.allow_threads(|| inner.inspect_nearest_edge(lat, lon, &route_weights));
        let Some(edge) = inspected else {
            return Ok(None);
        };

        let dict = PyDict::new(py);
        dict.set_item("name", edge.name)?;
        dict.set_item("type", edge.infra_type)?;
        dict.set_item("multiplier", edge.multiplier)?;
        dict.set_item("bikestress", edge.bikestress)?;
        dict.set_item("facility_type", edge.facility_type)?;
        dict.set_item("offstreet_type", edge.offstreet_type)?;
        dict.set_item("bicycles_allowed", edge.bicycles_allowed)?;
        dict.set_item("ebike_allowed", edge.ebike_allowed)?;
        dict.set_item("length", edge.length)?;
        dict.set_item("way_id", edge.way_id)?;
        let tags_dict = PyDict::new(py);
        for (k, v) in edge.tags {
            tags_dict.set_item(k, v)?;
        }
        dict.set_item("tags", tags_dict)?;
        let coords = vec![
            vec![edge.coords[0][0], edge.coords[0][1]],
            vec![edge.coords[1][0], edge.coords[1][1]],
        ];
        dict.set_item("coords", coords)?;
        dict.set_item("distance_to_click_meters", edge.distance_to_click_meters)?;
        dict.set_item("grade_pct", (edge.grade_pct as f64 * 10.0).round() / 10.0)?;
        dict.set_item("elevation_gain_m", (edge.elevation_gain_m as f64 * 10.0).round() / 10.0)?;
        dict.set_item(
            "elevation_meters",
            edge.elevation_meters
                .map(|v| (v as f64 * 10.0).round() / 10.0),
        )?;
        dict.set_item(
            "start_elevation_m",
            edge.start_elevation_m
                .map(|v| (v as f64 * 10.0).round() / 10.0),
        )?;
        dict.set_item(
            "end_elevation_m",
            edge.end_elevation_m
                .map(|v| (v as f64 * 10.0).round() / 10.0),
        )?;
        dict.set_item(
            "bike_route_network",
            if edge.bike_route_network.is_empty() {
                None
            } else {
                Some(edge.bike_route_network)
            },
        )?;
        dict.set_item(
            "bike_route_name",
            if edge.bike_route_name.is_empty() {
                None
            } else {
                Some(edge.bike_route_name)
            },
        )?;
        dict.set_item("quality", edge.quality)?;
        dict.set_item("quality_color", edge.quality_color)?;
        dict.set_item("speed_mph", edge.speed_mph)?;
        dict.set_item("arterial_adjacent", edge.arterial_adjacent)?;
        dict.set_item("crossing_major_roads", edge.crossing_major_roads)?;
        Ok(Some(dict.unbind()))
    }

    fn crossings(&self, py: Python<'_>) -> PyResult<Py<PyList>> {
        let list = PyList::empty(py);
        for c in &self.inner.crossings {
            let d = PyDict::new(py);
            d.set_item("id", c.id)?;
            d.set_item("lat", c.lat)?;
            d.set_item("lon", c.lon)?;
            d.set_item("crossing_type", &c.crossing_type)?;
            d.set_item("description", &c.description)?;
            d.set_item("severity", &c.severity)?;
            d.set_item("quality_color", &c.quality_color)?;
            d.set_item("major_road_count", c.major_road_count)?;
            d.set_item("max_speed_mph", c.max_speed_mph)?;
            d.set_item("road_names", &c.road_names)?;
            let tags_dict = PyDict::new(py);
            for (k, v) in &self.inner.tag_sets[c.tags_id as usize] {
                tags_dict.set_item(k, v)?;
            }
            d.set_item("tags", tags_dict)?;
            list.append(d)?;
        }
        Ok(list.unbind())
    }
}

#[pyfunction]
fn rust_cache_format_version() -> u32 {
    RUST_CACHE_FORMAT_VERSION
}

#[pymodule]
pub fn bike_routing_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    if std::mem::size_of::<usize>() < 4 {
        return Err(PyValueError::new_err("Unsupported architecture"));
    }
    m.add_class::<PyRoutingGraph>()?;
    m.add_function(wrap_pyfunction!(rust_cache_format_version, m)?)?;
    Ok(())
}
