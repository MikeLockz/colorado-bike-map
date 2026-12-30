use crate::builder::build_graph_from_files;
use crate::cache::{
    load_rust_cache, save_rust_cache, RustCacheMetadata, RUST_CACHE_FORMAT_VERSION,
};
use crate::graph::RoutingGraph;
use crate::minzoom_accel::{build_minzoom_spatial_graphs, MinzoomSpatialInput};
use crate::minzoom_solver::{optimize_minzoom_assignments_rust, MinzoomOptimizeInput};
use crate::osm_display_index::{BikeRouteSpatialGrid, OsmDisplayIndex};
use crate::osm_pipeline_loader::load_filtered_osm_files;
use crate::pavement_index::{write_pavement_geojson_from_file, PavementCurbIndex};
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

#[pyclass(name = "RustOsmDisplayIndex", frozen)]
pub struct PyOsmDisplayIndex {
    inner: Arc<OsmDisplayIndex>,
}

#[pymethods]
impl PyOsmDisplayIndex {
    #[staticmethod]
    fn from_files(py: Python<'_>, osm_files: Vec<String>) -> PyResult<Self> {
        let idx = py
            .allow_threads(|| OsmDisplayIndex::from_files(&osm_files))
            .map_err(PyRuntimeError::new_err)?;
        Ok(Self {
            inner: Arc::new(idx),
        })
    }

    fn has_forbidden_segs(&self) -> bool {
        self.inner.has_forbidden_segs()
    }

    fn has_bike_routes(&self) -> bool {
        self.inner.has_bike_routes()
    }

    fn has_named_paths(&self) -> bool {
        self.inner.has_named_paths()
    }

    #[pyo3(signature = (
        coords,
        forbidden_dist_m=22.0,
        bikeable_road_dist_m=14.0,
        on_road_dist_m=16.0,
        road_margin_m=3.0,
        min_alignment=0.819,
        step_m=25.0,
        min_forbidden_m=20.0,
        min_forbidden_ratio=0.5,
        max_on_road_ratio=0.25
    ))]
    #[allow(clippy::too_many_arguments)]
    fn is_line_on_forbidden_highway(
        &self,
        coords: Vec<[f64; 2]>,
        forbidden_dist_m: f64,
        bikeable_road_dist_m: f64,
        on_road_dist_m: f64,
        road_margin_m: f64,
        min_alignment: f64,
        step_m: f64,
        min_forbidden_m: f64,
        min_forbidden_ratio: f64,
        max_on_road_ratio: f64,
    ) -> bool {
        self.inner.is_line_on_forbidden_highway(
            &coords,
            forbidden_dist_m,
            bikeable_road_dist_m,
            on_road_dist_m,
            road_margin_m,
            min_alignment,
            step_m,
            min_forbidden_m,
            min_forbidden_ratio,
            max_on_road_ratio,
        )
    }

    fn filter_forbidden_lines(&self, py: Python<'_>, lines: Vec<Vec<[f64; 2]>>) -> Vec<bool> {
        let inner = Arc::clone(&self.inner);
        py.allow_threads(|| inner.filter_forbidden_lines(&lines))
    }

    #[pyo3(signature = (lat, lon, max_dist_m=30.0))]
    fn match_bike_route(
        &self,
        lat: f64,
        lon: f64,
        max_dist_m: f64,
    ) -> Option<(String, String, u8)> {
        self.inner
            .match_bike_route(lat, lon, max_dist_m)
            .map(|(net, name, rank)| (net.to_string(), name.to_string(), rank))
    }

    #[pyo3(signature = (coords, max_dist_m=12.0, min_alignment=0.7))]
    fn match_named_path(
        &self,
        coords: Vec<[f64; 2]>,
        max_dist_m: f64,
        min_alignment: f64,
    ) -> Option<String> {
        self.inner
            .match_named_path(&coords, max_dist_m, min_alignment)
    }
}

#[pyclass(name = "RustBikeRouteSpatialGrid")]
pub struct PyBikeRouteSpatialGrid {
    inner: BikeRouteSpatialGrid,
}

#[pymethods]
impl PyBikeRouteSpatialGrid {
    #[new]
    #[pyo3(signature = (cell_deg=0.00025))]
    fn new(cell_deg: f64) -> Self {
        Self {
            inner: BikeRouteSpatialGrid::new(cell_deg),
        }
    }

    fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }

    #[pyo3(signature = (line, step_m=15.0))]
    fn add_line(&mut self, line: Vec<[f64; 2]>, step_m: f64) {
        self.inner.add_line(&line, step_m);
    }

    #[pyo3(signature = (
        lon,
        lat,
        radius_m,
        cos_lat,
        tx=None,
        ty=None,
        min_alignment=0.0,
        end_slack_m=None
    ))]
    #[allow(clippy::too_many_arguments)]
    fn has_point_within(
        &self,
        lon: f64,
        lat: f64,
        radius_m: f64,
        cos_lat: f64,
        tx: Option<f64>,
        ty: Option<f64>,
        min_alignment: f64,
        end_slack_m: Option<f64>,
    ) -> bool {
        self.inner.has_point_within(
            lon,
            lat,
            radius_m,
            cos_lat,
            tx,
            ty,
            min_alignment,
            end_slack_m,
        )
    }

    #[pyo3(signature = (
        line,
        radius_m,
        sample_step_m=8.0,
        min_suppress_m=20.0,
        min_keep_m=25.0,
        min_alignment=0.0,
        end_slack_m=2.5
    ))]
    #[allow(clippy::too_many_arguments)]
    fn clip_line(
        &self,
        line: Vec<[f64; 2]>,
        radius_m: f64,
        sample_step_m: f64,
        min_suppress_m: f64,
        min_keep_m: f64,
        min_alignment: f64,
        end_slack_m: f64,
    ) -> Vec<Vec<[f64; 2]>> {
        self.inner.clip_line(
            &line,
            radius_m,
            sample_step_m,
            min_suppress_m,
            min_keep_m,
            min_alignment,
            end_slack_m,
        )
    }
}

#[pyclass(name = "RustPavementCurbIndex", frozen)]
pub struct PyPavementCurbIndex {
    inner: Arc<PavementCurbIndex>,
}

#[pymethods]
impl PyPavementCurbIndex {
    #[staticmethod]
    fn from_pavement_file(py: Python<'_>, path: String) -> PyResult<Self> {
        let idx = py
            .allow_threads(|| PavementCurbIndex::from_pavement_file(&path))
            .map_err(PyRuntimeError::new_err)?;
        Ok(Self {
            inner: Arc::new(idx),
        })
    }

    #[staticmethod]
    fn from_rings(
        py: Python<'_>,
        rings: Vec<(i32, bool, Vec<(f64, f64)>)>,
        polygon_count: usize,
    ) -> Self {
        let idx = py.allow_threads(|| PavementCurbIndex::from_rings(rings, polygon_count));
        Self {
            inner: Arc::new(idx),
        }
    }

    fn polygon_count(&self) -> usize {
        self.inner.polygon_count()
    }

    fn segment_count(&self) -> usize {
        self.inner.segment_count()
    }

    fn cell_count(&self) -> usize {
        self.inner.cell_count()
    }

    fn __bool__(&self) -> bool {
        self.inner.cell_count() > 0
    }

    fn __len__(&self) -> usize {
        self.inner.cell_count()
    }

    #[allow(clippy::too_many_arguments)]
    fn raycast_curb_distance(
        &self,
        px: f64,
        py_coord: f64,
        tx: f64,
        ty: f64,
        nx: f64,
        ny: f64,
        lon0: f64,
        lat0: f64,
        mx: f64,
        my: f64,
    ) -> Option<f64> {
        self.inner
            .raycast_curb_distance(px, py_coord, tx, ty, nx, ny, lon0, lat0, mx, my)
    }

    fn measure_curb_half_widths(
        &self,
        pts: Vec<(f64, f64)>,
        tangents: Vec<(f64, f64)>,
        lon0: f64,
        lat0: f64,
        mx: f64,
        my: f64,
    ) -> (Vec<Option<f64>>, Vec<Option<f64>>) {
        self.inner
            .measure_curb_half_widths(&pts, &tangents, lon0, lat0, mx, my)
    }

    #[allow(clippy::too_many_arguments)]
    fn raycast_side_batch(
        &self,
        pts: Vec<(f64, f64)>,
        tangents: Vec<(f64, f64)>,
        side_sign: f64,
        lon0: f64,
        lat0: f64,
        mx: f64,
        my: f64,
    ) -> Vec<Option<f64>> {
        self.inner
            .raycast_side_batch(&pts, &tangents, side_sign, lon0, lat0, mx, my)
    }

    #[pyo3(signature = (coords, curb_inset_m=0.18, min_span_m=2.0))]
    fn clip_crosswalk(
        &self,
        coords: Vec<(f64, f64)>,
        curb_inset_m: f64,
        min_span_m: f64,
    ) -> Vec<Vec<(f64, f64)>> {
        self.inner.clip_crosswalk(&coords, curb_inset_m, min_span_m)
    }

    #[pyo3(signature = (coords_list, curb_inset_m=0.18, min_span_m=2.0))]
    fn clip_crosswalks_batch(
        &self,
        py: Python<'_>,
        coords_list: Vec<Vec<(f64, f64)>>,
        curb_inset_m: f64,
        min_span_m: f64,
    ) -> Vec<Vec<Vec<(f64, f64)>>> {
        let inner = Arc::clone(&self.inner);
        py.allow_threads(|| inner.clip_crosswalks_batch(&coords_list, curb_inset_m, min_span_m))
    }

    fn points_inside_road_pavement(&self, py: Python<'_>, pts: Vec<(f64, f64)>) -> Vec<bool> {
        let inner = Arc::clone(&self.inner);
        py.allow_threads(|| inner.points_inside_road_pavement(&pts))
    }

    fn road_outer_curbs_in_bbox(
        &self,
        min_x: f64,
        min_y: f64,
        max_x: f64,
        max_y: f64,
    ) -> Vec<(f64, f64, f64, f64)> {
        self.inner.road_outer_curbs_in_bbox(min_x, min_y, max_x, max_y)
    }
}

#[pyfunction]
#[pyo3(signature = (pavement_path, out_path, layer_name="road_pavement", min_zoom=15, max_zoom=15))]
fn rust_write_pavement_geojson_from_file(
    py: Python<'_>,
    pavement_path: String,
    out_path: String,
    layer_name: &str,
    min_zoom: u8,
    max_zoom: u8,
) -> PyResult<usize> {
    let layer = layer_name.to_string();
    py.allow_threads(|| {
        write_pavement_geojson_from_file(&pavement_path, &out_path, &layer, min_zoom, max_zoom)
    })
    .map_err(PyRuntimeError::new_err)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn rust_build_minzoom_spatial_graphs<'py>(
    py: Python<'py>,
    active_ids: Vec<usize>,
    coords: Vec<Vec<(f64, f64)>>,
    lens: Vec<f64>,
    starts: Vec<(f64, f64)>,
    ends: Vec<(f64, f64)>,
    t_starts: Vec<(f64, f64)>,
    t_ends: Vec<(f64, f64)>,
    feat_slugs: Vec<String>,
    orig_z: Vec<i32>,
) -> PyResult<Bound<'py, PyDict>> {
    let input = MinzoomSpatialInput {
        active_ids,
        coords,
        lens,
        starts,
        ends,
        t_starts,
        t_ends,
        feat_slugs,
        orig_z,
    };
    let out = py.allow_threads(|| build_minzoom_spatial_graphs(&input));
    let dict = PyDict::new(py);
    dict.set_item("touch6_edges", out.touch6_edges)?;
    dict.set_item("touch10_edges", out.touch10_edges)?;
    dict.set_item("feat_touch15_edges", out.feat_touch15_edges)?;
    dict.set_item("end_touch6", out.end_touch6)?;
    dict.set_item("end_touch10", out.end_touch10)?;
    dict.set_item("end_undershoot15", out.end_undershoot15)?;
    dict.set_item("parallel_pairs", out.parallel_pairs)?;
    dict.set_item("collinear_pairs", out.collinear_pairs)?;
    dict.set_item("side_flip_pairs", out.side_flip_pairs)?;
    dict.set_item("z15_comp_pairs", out.z15_comp_pairs)?;
    Ok(dict)
}

#[pyfunction]
#[pyo3(signature = (osm_files, include_node_tags=true))]
fn rust_load_filtered_osm_files<'py>(
    py: Python<'py>,
    osm_files: Vec<String>,
    include_node_tags: bool,
) -> PyResult<(
    Bound<'py, PyDict>,
    Bound<'py, PyDict>,
    Bound<'py, PyList>,
)> {
    let data = py
        .allow_threads(|| load_filtered_osm_files(&osm_files, include_node_tags))
        .map_err(PyRuntimeError::new_err)?;

    let nodes_dict = PyDict::new(py);
    for (nid, lon, lat) in data.nodes {
        nodes_dict.set_item(nid, (lon, lat))?;
    }

    let node_tags_dict = PyDict::new(py);
    for (nid, tag_pairs) in data.node_tags {
        let td = PyDict::new(py);
        for (k, v) in tag_pairs {
            td.set_item(k, v)?;
        }
        node_tags_dict.set_item(nid, td)?;
    }

    let ways_list = PyList::empty(py);
    for (wid, nds, tag_pairs) in data.ways {
        let wd = PyDict::new(py);
        wd.set_item("type", "way")?;
        wd.set_item("id", wid)?;
        wd.set_item("nodes", nds)?;
        let td = PyDict::new(py);
        for (k, v) in tag_pairs {
            td.set_item(k, v)?;
        }
        wd.set_item("tags", td)?;
        ways_list.append(wd)?;
    }

    Ok((nodes_dict, node_tags_dict, ways_list))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn rust_optimize_minzoom_assignments(
    py: Python<'_>,
    active_ids: Vec<usize>,
    coords: Vec<Vec<(f64, f64)>>,
    lens: Vec<f64>,
    starts: Vec<(f64, f64)>,
    ends: Vec<(f64, f64)>,
    t_starts: Vec<(f64, f64)>,
    t_ends: Vec<(f64, f64)>,
    feat_slugs: Vec<String>,
    style_keys: Vec<u32>,
    tiers: Vec<i32>,
    fac_ranks: Vec<i32>,
    mz: Vec<i32>,
    orig_z: Vec<i32>,
    floor_z: i32,
    ceil_z: i32,
    max_rounds: usize,
) -> (Vec<i32>, HashMap<String, i64>) {
    let input = MinzoomOptimizeInput {
        active_ids,
        coords,
        lens,
        starts,
        ends,
        t_starts,
        t_ends,
        feat_slugs,
        style_keys,
        tiers,
        fac_ranks,
        mz,
        orig_z,
        floor_z,
        ceil_z,
        max_rounds,
    };
    py.allow_threads(|| optimize_minzoom_assignments_rust(input))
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
    m.add_class::<PyOsmDisplayIndex>()?;
    m.add_class::<PyBikeRouteSpatialGrid>()?;
    m.add_class::<PyPavementCurbIndex>()?;
    m.add_function(wrap_pyfunction!(rust_cache_format_version, m)?)?;
    m.add_function(wrap_pyfunction!(rust_write_pavement_geojson_from_file, m)?)?;
    m.add_function(wrap_pyfunction!(rust_build_minzoom_spatial_graphs, m)?)?;
    m.add_function(wrap_pyfunction!(rust_optimize_minzoom_assignments, m)?)?;
    m.add_function(wrap_pyfunction!(rust_load_filtered_osm_files, m)?)?;
    Ok(())
}
