"""Compact binary elevation grid (CBMELEV1) and grade/profile utilities.

Standard-library only so Flask backend, unit tests, and CLI scripts can sample
USGS 3DEP elevations identically to `rust/bike_routing_core/src/elevation.rs`
without requiring numpy or rasterio at runtime.

Binary layout (little-endian):
  - 8 bytes : magic = b"CBMELEV1"
  - u32     : version = 1
  - u32     : rows (south -> north)
  - u32     : cols (west -> east)
  - f64     : min_lat
  - f64     : min_lon
  - f64     : dlat
  - f64     : dlon
  - f32     : base_elev_m (e.g. 1000.0)
  - f32     : scale_m (e.g. 0.1)
  - u16[rows * cols] : quantized elevations, 65535 = nodata
"""

from array import array
import math
import os
import struct
import sys
import tempfile

ELEVATION_GRID_MAGIC = b"CBMELEV1"
ELEVATION_GRID_VERSION = 1
ELEVATION_HEADER_STRUCT = struct.Struct("<8sIIIddddff")
ELEVATION_NODATA_U16 = 65535

# Shared grade smoothing / clamping constants (must stay identical to Rust elevation.rs)
GRADE_MIN_EFFECTIVE_LENGTH_M = 15.0
GRADE_MIN_EFFECTIVE_LENGTH_PATH_M = 25.0
GRADE_MAX_ABS_PCT = 18.0
GRADE_MAX_SEPARATED_PATH_PCT = 10.0
GRADE_MAX_GRADE_SEPARATED_PCT = 5.0
ELEVATION_DEADBAND_M = 1.2


class ElevationGrid:
    """In-memory quantized elevation raster with O(1) bilinear interpolation."""

    __slots__ = (
        "rows",
        "cols",
        "min_lat",
        "min_lon",
        "dlat",
        "dlon",
        "base_elev_m",
        "scale_m",
        "data",
    )

    def __init__(self, rows, cols, min_lat, min_lon, dlat, dlon, base_elev_m, scale_m, data):
        self.rows = int(rows)
        self.cols = int(cols)
        self.min_lat = float(min_lat)
        self.min_lon = float(min_lon)
        self.dlat = float(dlat)
        self.dlon = float(dlon)
        self.base_elev_m = float(base_elev_m)
        self.scale_m = float(scale_m)
        self.data = data

    @classmethod
    def load(cls, path):
        if not path or not os.path.isfile(path):
            return None
        with open(path, "rb") as handle:
            header_bytes = handle.read(ELEVATION_HEADER_STRUCT.size)
            if len(header_bytes) != ELEVATION_HEADER_STRUCT.size:
                raise ValueError(f"Truncated elevation grid header in {path}")
            (
                magic,
                version,
                rows,
                cols,
                min_lat,
                min_lon,
                dlat,
                dlon,
                base_elev_m,
                scale_m,
            ) = ELEVATION_HEADER_STRUCT.unpack(header_bytes)
            if magic != ELEVATION_GRID_MAGIC:
                raise ValueError(f"Invalid elevation grid magic in {path}: {magic!r}")
            if version != ELEVATION_GRID_VERSION:
                raise ValueError(f"Unsupported elevation grid version {version} in {path}")
            expected_count = rows * cols
            raw = handle.read()
        if len(raw) != expected_count * 2:
            raise ValueError(
                f"Elevation grid payload size mismatch in {path}: got {len(raw)}, expected {expected_count * 2}"
            )
        arr = array("H")
        arr.frombytes(raw)
        if sys.byteorder != "little":
            arr.byteswap()
        return cls(rows, cols, min_lat, min_lon, dlat, dlon, base_elev_m, scale_m, arr)

    def save(self, path):
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        header = ELEVATION_HEADER_STRUCT.pack(
            ELEVATION_GRID_MAGIC,
            ELEVATION_GRID_VERSION,
            self.rows,
            self.cols,
            self.min_lat,
            self.min_lon,
            self.dlat,
            self.dlon,
            self.base_elev_m,
            self.scale_m,
        )
        out_arr = array("H", self.data)
        if sys.byteorder != "little":
            out_arr.byteswap()
        fd, tmp_path = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(header)
                handle.write(out_arr.tobytes())
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    def sample(self, lat, lon):
        """Bilinearly interpolate elevation in meters at (lat, lon), or None if out of bounds/nodata."""
        if self.rows < 2 or self.cols < 2 or self.dlat <= 0.0 or self.dlon <= 0.0:
            return None
        fy = (lat - self.min_lat) / self.dlat
        fx = (lon - self.min_lon) / self.dlon
        if fy < 0.0 or fx < 0.0 or fy > (self.rows - 1) or fx > (self.cols - 1):
            return None

        r0 = int(math.floor(fy))
        c0 = int(math.floor(fx))
        r1 = min(r0 + 1, self.rows - 1)
        c1 = min(c0 + 1, self.cols - 1)
        ty = fy - r0
        tx = fx - c0

        cols = self.cols
        data = self.data
        v00 = data[r0 * cols + c0]
        v01 = data[r0 * cols + c1]
        v10 = data[r1 * cols + c0]
        v11 = data[r1 * cols + c1]

        if (
            v00 == ELEVATION_NODATA_U16
            or v01 == ELEVATION_NODATA_U16
            or v10 == ELEVATION_NODATA_U16
            or v11 == ELEVATION_NODATA_U16
        ):
            valid = [v for v in (v00, v01, v10, v11) if v != ELEVATION_NODATA_U16]
            if not valid:
                return None
            avg_q = sum(valid) / len(valid)
            return float(self.base_elev_m + avg_q * self.scale_m)

        top = v00 * (1.0 - tx) + v01 * tx
        bot = v10 * (1.0 - tx) + v11 * tx
        q = top * (1.0 - ty) + bot * ty
        return float(self.base_elev_m + q * self.scale_m)


def quantize_elevation_m(elev_m, base_elev_m=1000.0, scale_m=0.1):
    if elev_m is None or not math.isfinite(elev_m):
        return ELEVATION_NODATA_U16
    q = int(round((float(elev_m) - base_elev_m) / scale_m))
    if q < 0:
        return 0
    if q >= ELEVATION_NODATA_U16:
        return ELEVATION_NODATA_U16 - 1
    return q


def compute_smoothed_edge_grade(
    elev_u,
    elev_v,
    length_m,
    is_crossing=False,
    is_grade_separated=False,
    is_separated_path=False,
):
    """Compute directional (grade_pct, elevation_gain_m) with micro-jitter & DEM artifact smoothing.

    Matches `rust/bike_routing_core/src/elevation.rs::compute_smoothed_edge_grade`.
    """
    if is_crossing or elev_u is None or elev_v is None:
        return 0.0, 0.0
    if not (math.isfinite(elev_u) and math.isfinite(elev_v)):
        return 0.0, 0.0
    if length_m <= 0.0 or not math.isfinite(length_m):
        return 0.0, 0.0
    dz = float(elev_v) - float(elev_u)
    min_run = (
        GRADE_MIN_EFFECTIVE_LENGTH_PATH_M
        if (is_grade_separated or is_separated_path)
        else GRADE_MIN_EFFECTIVE_LENGTH_M
    )
    effective_run = max(float(length_m), min_run)
    if is_grade_separated:
        max_grade = GRADE_MAX_GRADE_SEPARATED_PCT
    elif is_separated_path:
        max_grade = GRADE_MAX_SEPARATED_PATH_PCT
    else:
        max_grade = GRADE_MAX_ABS_PCT
    grade_pct = (dz / effective_run) * 100.0
    if grade_pct > max_grade:
        grade_pct = max_grade
    elif grade_pct < -max_grade:
        grade_pct = -max_grade
    if dz > 0.0:
        max_gain = (effective_run * max_grade) / 100.0
        gain_m = min(dz, max_gain)
    else:
        gain_m = 0.0
    return grade_pct, gain_m


def compute_grade_modifier(grade_pct, hill_penalty):
    """Directional uphill cost multiplier (>= 1.0) matching Rust weights.rs.

    - Grades <= 3%: 1.0 (zero penalty for flat, downhill, and gentle grades)
    - 3% < grade <= 6%: mild progressive ramp up to +0.35 * hill_penalty
    - grade > 6%: steeper ramp (+0.65 per additional 3%, capped at extra <= 3.0)
    """
    if hill_penalty <= 0.0 or grade_pct <= 3.0 or not math.isfinite(grade_pct):
        return 1.0
    if grade_pct <= 6.0:
        extra = ((grade_pct - 3.0) / 3.0) * 0.35
    else:
        extra = 0.35 + ((grade_pct - 6.0) / 3.0) * 0.65
    if extra > 3.0:
        extra = 3.0
    return 1.0 + float(hill_penalty) * extra


def build_route_elevation_data(segments, target_points=120):
    """Compute `elevation_summary` and downsampled `elevation_profile` from route segments.

    Expects optional `start_elevation_m`, `end_elevation_m`, `grade_pct`, and `length`
    on each segment. Returns `(None, [])` if no valid elevation data is present.
    """
    if not segments:
        return None, []

    samples = []  # list of (distance_m, elevation_m, grade_pct)
    cum_dist = 0.0
    max_grade_pct = 0.0

    for seg in segments:
        seg_len = float(seg.get("length") or 0.0)
        start_e = seg.get("start_elevation_m")
        end_e = seg.get("end_elevation_m")
        grade = float(seg.get("grade_pct") or 0.0)
        if seg.get("type") not in {"crossing_safe", "crossing_unsafe"} and abs(grade) > 0.0:
            if grade > max_grade_pct:
                max_grade_pct = grade
        if start_e is not None and math.isfinite(start_e):
            if not samples:
                samples.append((0.0, float(start_e), grade))
        cum_dist += seg_len
        if end_e is not None and math.isfinite(end_e):
            samples.append((cum_dist, float(end_e), grade))
        elif start_e is not None and math.isfinite(start_e):
            samples.append((cum_dist, float(start_e), grade))

    if len(samples) < 2:
        return None, []

    # Hysteresis-filtered ascent / descent so micro-jitter along flat paths doesn't inflate gain
    total_ascent = 0.0
    total_descent = 0.0
    anchor_elev = samples[0][1]
    min_elev = anchor_elev
    max_elev = anchor_elev

    for _, elev, _ in samples[1:]:
        if elev < min_elev:
            min_elev = elev
        if elev > max_elev:
            max_elev = elev
        delta = elev - anchor_elev
        if delta >= ELEVATION_DEADBAND_M:
            total_ascent += delta
            anchor_elev = elev
        elif delta <= -ELEVATION_DEADBAND_M:
            total_descent += -delta
            anchor_elev = elev

    # Capture trailing net change smaller than deadband if consistent with last sample
    final_delta = samples[-1][1] - anchor_elev
    if final_delta > 0.0:
        total_ascent += final_delta
    elif final_delta < 0.0:
        total_descent += -final_delta

    # Downsample to ~80-150 evenly spaced points along route distance (preserving endpoints & extrema)
    total_dist = samples[-1][0]
    desired = max(2, min(int(target_points), len(samples)))
    if len(samples) <= desired or total_dist <= 0.0:
        profile_raw = samples
    else:
        profile_raw = [samples[0]]
        step = total_dist / float(desired - 1)
        idx = 0
        n = len(samples)
        for k in range(1, desired - 1):
            target_d = k * step
            while idx + 1 < n - 1 and samples[idx + 1][0] < target_d:
                idx += 1
            d0, e0, g0 = samples[idx]
            d1, e1, g1 = samples[min(idx + 1, n - 1)]
            if d1 > d0:
                t = max(0.0, min(1.0, (target_d - d0) / (d1 - d0)))
                elev_interp = e0 + (e1 - e0) * t
                grade_interp = g1
            else:
                elev_interp = e0
                grade_interp = g0
            profile_raw.append((target_d, elev_interp, grade_interp))
        profile_raw.append(samples[-1])

    # Smooth profile grades using local window across profile points (avoids noisy single-edge spikes)
    profile = []
    for i, (dist_m, elev_m, raw_g) in enumerate(profile_raw):
        if i == 0:
            if len(profile_raw) > 1:
                run = max(profile_raw[1][0] - dist_m, GRADE_MIN_EFFECTIVE_LENGTH_M)
                local_g = ((profile_raw[1][1] - elev_m) / run) * 100.0
            else:
                local_g = raw_g
        else:
            prev_d, prev_e, _ = profile_raw[i - 1]
            run = max(dist_m - prev_d, GRADE_MIN_EFFECTIVE_LENGTH_M)
            local_g = ((elev_m - prev_e) / run) * 100.0
        local_g = max(-GRADE_MAX_ABS_PCT, min(GRADE_MAX_ABS_PCT, local_g))
        profile.append(
            {
                "distance_meters": round(dist_m, 1),
                "elevation_meters": round(elev_m, 1),
                "grade_pct": round(local_g, 1),
            }
        )

    summary = {
        "total_ascent_meters": round(total_ascent, 1),
        "total_descent_meters": round(total_descent, 1),
        "min_elevation_meters": round(min_elev, 1),
        "max_elevation_meters": round(max_elev, 1),
        "max_grade_pct": round(max_grade_pct, 1),
    }
    return summary, profile
