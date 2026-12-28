use std::fs;
use std::path::Path;

pub const ELEVATION_GRID_MAGIC: &[u8; 8] = b"CBMELEV1";
pub const ELEVATION_GRID_VERSION: u32 = 1;
pub const ELEVATION_HEADER_BYTES: usize = 60;
pub const ELEVATION_NODATA_U16: u16 = 65535;

pub const GRADE_MIN_EFFECTIVE_LENGTH_M: f64 = 15.0;
pub const GRADE_MIN_EFFECTIVE_LENGTH_PATH_M: f64 = 25.0;
pub const GRADE_MAX_ABS_PCT: f64 = 18.0;
pub const GRADE_MAX_SEPARATED_PATH_PCT: f64 = 10.0;
pub const GRADE_MAX_GRADE_SEPARATED_PCT: f64 = 5.0;

#[derive(Debug, Clone)]
pub struct ElevationGrid {
    pub rows: usize,
    pub cols: usize,
    pub min_lat: f64,
    pub min_lon: f64,
    pub dlat: f64,
    pub dlon: f64,
    pub base_elev_m: f32,
    pub scale_m: f32,
    pub data: Vec<u16>,
}

impl ElevationGrid {
    pub fn load(path: &str) -> Result<Option<Self>, String> {
        if path.is_empty() || !Path::new(path).exists() {
            return Ok(None);
        }
        let bytes = fs::read(path)
            .map_err(|e| format!("Failed to read elevation grid {}: {}", path, e))?;
        if bytes.len() < ELEVATION_HEADER_BYTES {
            return Err(format!("Truncated elevation grid header in {}", path));
        }
        if &bytes[0..8] != ELEVATION_GRID_MAGIC {
            return Err(format!("Invalid elevation grid magic in {}", path));
        }
        let version = u32::from_le_bytes(bytes[8..12].try_into().unwrap());
        if version != ELEVATION_GRID_VERSION {
            return Err(format!(
                "Unsupported elevation grid version {} in {}",
                version, path
            ));
        }
        let rows = u32::from_le_bytes(bytes[12..16].try_into().unwrap()) as usize;
        let cols = u32::from_le_bytes(bytes[16..20].try_into().unwrap()) as usize;
        let min_lat = f64::from_le_bytes(bytes[20..28].try_into().unwrap());
        let min_lon = f64::from_le_bytes(bytes[28..36].try_into().unwrap());
        let dlat = f64::from_le_bytes(bytes[36..44].try_into().unwrap());
        let dlon = f64::from_le_bytes(bytes[44..52].try_into().unwrap());
        let base_elev_m = f32::from_le_bytes(bytes[52..56].try_into().unwrap());
        let scale_m = f32::from_le_bytes(bytes[56..60].try_into().unwrap());

        let expected_cells = rows
            .checked_mul(cols)
            .ok_or_else(|| format!("Overflow in elevation grid dimensions {}x{}", rows, cols))?;
        let payload = &bytes[ELEVATION_HEADER_BYTES..];
        if payload.len() != expected_cells * 2 {
            return Err(format!(
                "Elevation grid payload mismatch in {}: got {} bytes, expected {}",
                path,
                payload.len(),
                expected_cells * 2
            ));
        }

        let mut data = Vec::with_capacity(expected_cells);
        for chunk in payload.chunks_exact(2) {
            data.push(u16::from_le_bytes([chunk[0], chunk[1]]));
        }

        Ok(Some(Self {
            rows,
            cols,
            min_lat,
            min_lon,
            dlat,
            dlon,
            base_elev_m,
            scale_m,
            data,
        }))
    }

    #[inline]
    pub fn sample(&self, lat: f64, lon: f64) -> Option<f32> {
        if self.rows < 2 || self.cols < 2 || self.dlat <= 0.0 || self.dlon <= 0.0 {
            return None;
        }
        let fy = (lat - self.min_lat) / self.dlat;
        let fx = (lon - self.min_lon) / self.dlon;
        if fy < 0.0 || fx < 0.0 || fy > (self.rows - 1) as f64 || fx > (self.cols - 1) as f64 {
            return None;
        }

        let r0 = fy.floor() as usize;
        let c0 = fx.floor() as usize;
        let r1 = (r0 + 1).min(self.rows - 1);
        let c1 = (c0 + 1).min(self.cols - 1);
        let ty = fy - (r0 as f64);
        let tx = fx - (c0 as f64);

        let v00 = self.data[r0 * self.cols + c0];
        let v01 = self.data[r0 * self.cols + c1];
        let v10 = self.data[r1 * self.cols + c0];
        let v11 = self.data[r1 * self.cols + c1];

        if v00 == ELEVATION_NODATA_U16
            || v01 == ELEVATION_NODATA_U16
            || v10 == ELEVATION_NODATA_U16
            || v11 == ELEVATION_NODATA_U16
        {
            let mut sum = 0.0_f64;
            let mut cnt = 0usize;
            for v in [v00, v01, v10, v11] {
                if v != ELEVATION_NODATA_U16 {
                    sum += v as f64;
                    cnt += 1;
                }
            }
            if cnt == 0 {
                return None;
            }
            let avg_q = sum / (cnt as f64);
            return Some((self.base_elev_m as f64 + avg_q * (self.scale_m as f64)) as f32);
        }

        let top = (v00 as f64) * (1.0 - tx) + (v01 as f64) * tx;
        let bot = (v10 as f64) * (1.0 - tx) + (v11 as f64) * tx;
        let q = top * (1.0 - ty) + bot * ty;
        Some((self.base_elev_m as f64 + q * (self.scale_m as f64)) as f32)
    }
}

/// Compute smoothed directional `(grade_pct, elevation_gain_m)` for a directed edge.
/// Matches `backend/elevation_grid.py::compute_smoothed_edge_grade`.
#[inline]
pub fn compute_smoothed_edge_grade(
    elev_u: f32,
    elev_v: f32,
    length_m: f64,
    is_crossing: bool,
    is_grade_separated: bool,
    is_separated_path: bool,
) -> (f32, f32) {
    if is_crossing || !elev_u.is_finite() || !elev_v.is_finite() || length_m <= 0.0 || !length_m.is_finite() {
        return (0.0, 0.0);
    }
    let dz = (elev_v as f64) - (elev_u as f64);
    let min_run = if is_grade_separated || is_separated_path {
        GRADE_MIN_EFFECTIVE_LENGTH_PATH_M
    } else {
        GRADE_MIN_EFFECTIVE_LENGTH_M
    };
    let effective_run = length_m.max(min_run);
    let max_grade = if is_grade_separated {
        GRADE_MAX_GRADE_SEPARATED_PCT
    } else if is_separated_path {
        GRADE_MAX_SEPARATED_PATH_PCT
    } else {
        GRADE_MAX_ABS_PCT
    };
    let grade_pct = ((dz / effective_run) * 100.0).clamp(-max_grade, max_grade);
    let gain_m = if dz > 0.0 {
        dz.min((effective_run * max_grade) / 100.0)
    } else {
        0.0
    };
    (grade_pct as f32, gain_m as f32)
}
