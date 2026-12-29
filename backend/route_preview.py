"""Pure-stdlib 1200x630 Open Graph / iMessage route map preview PNG renderer.

Composites real dark basemap tiles (with graceful offline fallback), an antialiased
glowing color-coded bike route, start/end/waypoint markers, and a frosted info bar
with crisp vector-stroked typography. Zero third-party image dependencies.
"""

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import math
import struct
import urllib.request
import zlib

PREVIEW_WIDTH = 1200
PREVIEW_HEIGHT = 630
TILE_SIZE = 256

TILE_USER_AGENT = "ColoradoBikeMap/1.0 (+https://bike.lockdev.com)"
TILE_SERVERS = (
    "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
)

QUALITY_RGB = {
    "great": (0, 230, 118),
    "good": (132, 204, 22),
    "fair": (250, 204, 21),
    "caution": (255, 122, 0),
    "poor": (255, 23, 68),
}
INFRA_RGB = {
    "separated_path": (0, 230, 118),
    "residential": (132, 204, 22),
    "sharrow_minor": (250, 204, 21),
    "sidewalk": (250, 204, 21),
    "busy_with_lane": (255, 122, 0),
    "busy_with_sharrow": (255, 23, 68),
    "busy_undesignated": (255, 23, 68),
    "sidewalk_forced": (255, 122, 0),
    "crossing_safe": (132, 204, 22),
    "crossing_unsafe": (255, 23, 68),
}
DEFAULT_ROUTE_RGB = (0, 230, 118)


def _segment_rgb(seg):
    quality = str(seg.get("quality") or "").strip().lower()
    if quality in QUALITY_RGB:
        return QUALITY_RGB[quality]
    hex_color = str(seg.get("quality_color") or "").strip()
    if len(hex_color) == 7 and hex_color.startswith("#"):
        try:
            return (int(hex_color[1:3], 16), int(hex_color[3:5], 16), int(hex_color[5:7], 16))
        except ValueError:
            pass
    return INFRA_RGB.get(seg.get("type"), DEFAULT_ROUTE_RGB)


# --- Pure-Python PNG Decoder & Encoder ---

def _paeth_predictor(a, b, c):
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgb(data, max_width=2048, max_height=2048):
    """Decode a non-interlaced PNG into (width, height, rgb_bytes) with strict bounds."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Invalid PNG header")

    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    palette = None
    idat_chunks = []

    while pos + 8 <= len(data):
        length, chunk_type = struct.unpack(">I4s", data[pos:pos + 8])
        pos += 8
        chunk_data = data[pos:pos + length]
        pos += length + 4  # skip CRC

        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", chunk_data[:13])
            if interlace != 0:
                raise ValueError("Interlaced PNG unsupported")
            if width <= 0 or height <= 0 or width > max_width or height > max_height:
                raise ValueError(f"PNG dimensions out of bounds: {width}x{height}")
        elif chunk_type == b"PLTE":
            palette = chunk_data
        elif chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0 or not idat_chunks:
        raise ValueError("Incomplete PNG data")

    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    channels = channels_map.get(color_type)
    if channels is None:
        raise ValueError(f"Unsupported PNG color_type {color_type}")

    bits_per_pixel = channels * bit_depth
    stride = (width * bits_per_pixel + 7) // 8
    bpp = max(1, (bits_per_pixel + 7) // 8)

    expected = height * (1 + stride)
    decompressor = zlib.decompressobj()
    raw = decompressor.decompress(b"".join(idat_chunks), expected + 1)
    if len(raw) < expected or decompressor.unconsumed_tail:
        raise ValueError("PNG scanline size mismatch or oversized stream")

    prev = bytearray(stride)
    out = bytearray(width * height * 3)

    # Pre-unpack palette RGB tuples for fast lookup
    pal_rgb = None
    if color_type == 3:
        if not palette:
            raise ValueError("Missing PLTE chunk")
        pal_rgb = [(palette[i], palette[i + 1], palette[i + 2]) for i in range(0, len(palette) - 2, 3)]

    src_offset = 0
    out_idx = 0
    for _ in range(height):
        ftype = raw[src_offset]
        src_offset += 1
        row = bytearray(raw[src_offset:src_offset + stride])
        src_offset += stride

        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(a, b, c)) & 0xFF
        elif ftype != 0:
            raise ValueError(f"Unsupported PNG filter {ftype}")

        prev = row

        if color_type == 2 and bit_depth == 8:
            out[out_idx:out_idx + width * 3] = row[:width * 3]
            out_idx += width * 3
        elif color_type == 6 and bit_depth == 8:
            for x in range(width):
                si = x * 4
                out[out_idx] = row[si]
                out[out_idx + 1] = row[si + 1]
                out[out_idx + 2] = row[si + 2]
                out_idx += 3
        elif color_type == 3:
            if bit_depth == 8:
                for x in range(width):
                    r, g, b = pal_rgb[row[x]]
                    out[out_idx] = r
                    out[out_idx + 1] = g
                    out[out_idx + 2] = b
                    out_idx += 3
            elif bit_depth == 4:
                x = 0
                for byte in row:
                    if x < width:
                        r, g, b = pal_rgb[byte >> 4]
                        out[out_idx] = r
                        out[out_idx + 1] = g
                        out[out_idx + 2] = b
                        out_idx += 3
                        x += 1
                    if x < width:
                        r, g, b = pal_rgb[byte & 0x0F]
                        out[out_idx] = r
                        out[out_idx + 1] = g
                        out[out_idx + 2] = b
                        out_idx += 3
                        x += 1
            elif bit_depth == 2:
                x = 0
                for byte in row:
                    for shift in (6, 4, 2, 0):
                        if x >= width:
                            break
                        r, g, b = pal_rgb[(byte >> shift) & 0x03]
                        out[out_idx] = r
                        out[out_idx + 1] = g
                        out[out_idx + 2] = b
                        out_idx += 3
                        x += 1
            elif bit_depth == 1:
                x = 0
                for byte in row:
                    for shift in (7, 6, 5, 4, 3, 2, 1, 0):
                        if x >= width:
                            break
                        r, g, b = pal_rgb[(byte >> shift) & 0x01]
                        out[out_idx] = r
                        out[out_idx + 1] = g
                        out[out_idx + 2] = b
                        out_idx += 3
                        x += 1
            else:
                raise ValueError(f"Unsupported palette bit depth {bit_depth}")
        elif color_type == 0 and bit_depth == 8:
            for x in range(width):
                v = row[x]
                out[out_idx] = v
                out[out_idx + 1] = v
                out[out_idx + 2] = v
                out_idx += 3
        elif color_type == 4 and bit_depth == 8:
            for x in range(width):
                v = row[x * 2]
                out[out_idx] = v
                out[out_idx + 1] = v
                out[out_idx + 2] = v
                out_idx += 3
        else:
            raise ValueError(f"Unsupported color_type={color_type} bit_depth={bit_depth}")

    return width, height, bytes(out)


def encode_png_rgb(width, height, rgb_buf):
    """Encode a flat RGB bytearray into a valid PNG byte string."""
    def chunk(ctype, payload):
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    row_bytes = width * 3
    scanlines = bytearray((row_bytes + 1) * height)
    for y in range(height):
        dst = y * (row_bytes + 1)
        src = y * row_bytes
        scanlines[dst] = 0  # Filter None
        scanlines[dst + 1:dst + 1 + row_bytes] = rgb_buf[src:src + row_bytes]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(scanlines), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


# --- Web Mercator Math & Basemap Tile Fetching ---

def _lat_lon_to_world_px(lat, lon, zoom):
    lat_clamped = max(-85.05112878, min(85.05112878, float(lat)))
    sin_lat = math.sin(math.radians(lat_clamped))
    scale = TILE_SIZE * (2 ** zoom)
    x = (float(lon) + 180.0) / 360.0 * scale
    y = (0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)) * scale
    return x, y


def _choose_zoom_and_center(points, width, height, pad_left=120, pad_right=120, pad_top=88, pad_bottom=185):
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon = min(lons), max(lons)

    avail_w = max(200, width - pad_left - pad_right)
    avail_h = max(150, height - pad_top - pad_bottom)

    best_zoom = 14
    for z in range(16, 8, -1):
        x0, y0 = _lat_lon_to_world_px(max_lat, min_lon, z)
        x1, y1 = _lat_lon_to_world_px(min_lat, max_lon, z)
        span_x = abs(x1 - x0)
        span_y = abs(y1 - y0)
        if span_x <= avail_w and span_y <= avail_h:
            best_zoom = z
            break
    else:
        best_zoom = 9

    x0, y0 = _lat_lon_to_world_px(max_lat, min_lon, best_zoom)
    x1, y1 = _lat_lon_to_world_px(min_lat, max_lon, best_zoom)
    route_cx = (x0 + x1) * 0.5
    route_cy = (y0 + y1) * 0.5

    # Shift map center slightly down so the route sits centered in the visible area above the bottom card
    target_screen_cx = pad_left + avail_w * 0.5
    target_screen_cy = pad_top + avail_h * 0.5
    world_left = route_cx - target_screen_cx
    world_top = route_cy - target_screen_cy
    return best_zoom, world_left, world_top


def _apply_dark_map_grade(rgb_bytes):
    """Transform standard light OSM map tiles into a sleek dark-slate theme.

    Equivalent to invert(100%) + hue-rotate(180deg) + subtle cool-navy tone curve
    so parks keep subtle green-slate tint, roads stand out cleanly, and text stays legible.
    """
    out = bytearray(len(rgb_bytes))
    for i in range(0, len(rgb_bytes), 3):
        r = rgb_bytes[i]
        g = rgb_bytes[i + 1]
        b = rgb_bytes[i + 2]
        # Invert while keeping hue: reflect RGB around (r+g+b)/3 after luminance inversion
        max_c = r if r >= g and r >= b else (g if g >= b else b)
        min_c = r if r <= g and r <= b else (g if g <= b else b)
        pivot = 255 - (max_c + min_c)
        # Preserve chroma direction around inverted lightness, then cool & deepen into dark slate
        nr = pivot + r
        ng = pivot + g
        nb = pivot + b
        # Desaturate slightly and shift into deep forest-slate (#0d151e base)
        luma = (nr * 77 + ng * 150 + nb * 29) >> 8
        nr = int(12 + (luma * 0.58 + nr * 0.42) * 0.62)
        ng = int(18 + (luma * 0.54 + ng * 0.46) * 0.68)
        nb = int(26 + (luma * 0.52 + nb * 0.48) * 0.74)
        out[i] = 255 if nr > 255 else (0 if nr < 0 else nr)
        out[i + 1] = 255 if ng > 255 else (0 if ng < 0 else ng)
        out[i + 2] = 255 if nb > 255 else (0 if nb < 0 else nb)
    return bytes(out)


@lru_cache(maxsize=256)
def _fetch_basemap_tile_rgb(zoom, tx, ty):
    max_tile = 1 << zoom
    if ty < 0 or ty >= max_tile:
        return None
    tx_wrapped = tx % max_tile
    template = TILE_SERVERS[(tx_wrapped + ty) % len(TILE_SERVERS)]
    url = template.format(z=zoom, x=tx_wrapped, y=ty)
    req = urllib.request.Request(url, headers={"User-Agent": TILE_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            if resp.status != 200:
                return None
            max_tile_bytes = 512 * 1024
            raw = resp.read(max_tile_bytes + 1)
            if len(raw) > max_tile_bytes:
                return None
        w, h, rgb = decode_png_rgb(raw, max_width=TILE_SIZE, max_height=TILE_SIZE)
        if w != TILE_SIZE or h != TILE_SIZE:
            return None
        return _apply_dark_map_grade(rgb)
    except Exception:
        return None


# --- Antialiased Drawing Primitives ---

class Canvas:
    __slots__ = ("width", "height", "buf")

    def __init__(self, width, height, bg=(12, 19, 27)):
        self.width = width
        self.height = height
        row = bytes(bg) * width
        self.buf = bytearray(row * height)

    def blend_pixel(self, x, y, r, g, b, alpha):
        if x < 0 or y < 0 or x >= self.width or y >= self.height or alpha <= 0.0:
            return
        idx = (y * self.width + x) * 3
        buf = self.buf
        if alpha >= 0.999:
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
        else:
            inv = 1.0 - alpha
            buf[idx] = int(buf[idx] * inv + r * alpha)
            buf[idx + 1] = int(buf[idx + 1] * inv + g * alpha)
            buf[idx + 2] = int(buf[idx + 2] * inv + b * alpha)

    def blit_rgb(self, src_rgb, src_w, src_h, dst_x, dst_y):
        sx0 = max(0, -dst_x)
        sy0 = max(0, -dst_y)
        sx1 = min(src_w, self.width - dst_x)
        sy1 = min(src_h, self.height - dst_y)
        if sx0 >= sx1 or sy0 >= sy1:
            return
        copy_len = (sx1 - sx0) * 3
        buf = self.buf
        w = self.width
        for sy in range(sy0, sy1):
            dy = dst_y + sy
            src_idx = (sy * src_w + sx0) * 3
            dst_idx = (dy * w + (dst_x + sx0)) * 3
            buf[dst_idx:dst_idx + copy_len] = src_rgb[src_idx:src_idx + copy_len]

    def draw_fallback_grid(self):
        # Subtle dark topo grid when basemap tiles are unavailable
        step = 64
        for x in range(0, self.width, step):
            for y in range(0, self.height):
                self.blend_pixel(x, y, 36, 56, 72, 0.25)
        for y in range(0, self.height, step):
            for x in range(0, self.width):
                self.blend_pixel(x, y, 36, 56, 72, 0.25)

    def draw_bottom_gradient(self, start_y, rgb=(7, 13, 19), max_alpha=0.86):
        h = self.height
        span = max(1, h - start_y)
        r, g, b = rgb
        buf = self.buf
        w = self.width
        for y in range(max(0, start_y), h):
            t = (y - start_y) / span
            alpha = (t * t) * max_alpha
            if alpha <= 0.004:
                continue
            inv = 1.0 - alpha
            ar = r * alpha
            ag = g * alpha
            ab = b * alpha
            row_start = y * w * 3
            row_end = row_start + w * 3
            for i in range(row_start, row_end, 3):
                buf[i] = int(buf[i] * inv + ar)
                buf[i + 1] = int(buf[i + 1] * inv + ag)
                buf[i + 2] = int(buf[i + 2] * inv + ab)

    def draw_rounded_rect(self, x0, y0, x1, y1, radius, fill_rgb, fill_alpha, border_rgb=None, border_alpha=0.0):
        ix0 = max(0, int(math.floor(x0)))
        iy0 = max(0, int(math.floor(y0)))
        ix1 = min(self.width - 1, int(math.ceil(x1)))
        iy1 = min(self.height - 1, int(math.ceil(y1)))
        fr, fg, fb = fill_rgb
        br, bg, bb = border_rgb if border_rgb else (0, 0, 0)
        r = float(radius)

        inner_x0 = x0 + r
        inner_x1 = x1 - r
        inner_y0 = y0 + r
        inner_y1 = y1 - r

        for y in range(iy0, iy1 + 1):
            # Fast-path middle flat rows where no corner rounding applies
            in_flat_y = inner_y0 <= y <= inner_y1
            if in_flat_y:
                # Left border + fill + right border
                for x in range(ix0, ix1 + 1):
                    edge_dist = min(x - x0, x1 - x)
                    if edge_dist < 0:
                        continue
                    cov = min(1.0, edge_dist + 0.5)
                    if fill_alpha > 0:
                        self.blend_pixel(x, y, fr, fg, fb, fill_alpha * cov)
                    if border_rgb and border_alpha > 0 and edge_dist <= 1.2:
                        bcov = max(0.0, min(1.0, 1.2 - edge_dist))
                        self.blend_pixel(x, y, br, bg, bb, border_alpha * bcov)
                continue

            cy = inner_y0 if y < inner_y0 else inner_y1
            dy = y - cy
            for x in range(ix0, ix1 + 1):
                if inner_x0 <= x <= inner_x1:
                    dist = abs(dy) - r
                else:
                    cx = inner_x0 if x < inner_x0 else inner_x1
                    dist = math.hypot(x - cx, dy) - r

                if dist > 0.8:
                    continue
                cov = max(0.0, min(1.0, 0.5 - dist))
                if fill_alpha > 0 and cov > 0:
                    self.blend_pixel(x, y, fr, fg, fb, fill_alpha * cov)
                if border_rgb and border_alpha > 0 and -1.4 <= dist <= 0.8:
                    bcov = max(0.0, min(1.0, 1.0 - abs(dist + 0.3)))
                    self.blend_pixel(x, y, br, bg, bb, border_alpha * bcov)

    def draw_circle(self, cx, cy, radius, rgb, alpha=1.0):
        r = float(radius)
        ix0 = max(0, int(math.floor(cx - r - 1.5)))
        iy0 = max(0, int(math.floor(cy - r - 1.5)))
        ix1 = min(self.width - 1, int(math.ceil(cx + r + 1.5)))
        iy1 = min(self.height - 1, int(math.ceil(cy + r + 1.5)))
        cr, cg, cb = rgb
        for y in range(iy0, iy1 + 1):
            dy = y - cy
            dy2 = dy * dy
            for x in range(ix0, ix1 + 1):
                dx = x - cx
                dist = math.sqrt(dx * dx + dy2) - r
                if dist <= 0.6:
                    cov = 1.0 if dist <= -0.6 else max(0.0, min(1.0, (0.6 - dist) / 1.2))
                    self.blend_pixel(x, y, cr, cg, cb, alpha * cov)

    def draw_capsule(self, x0, y0, x1, y1, radius, rgb, alpha=1.0):
        """Draw an antialiased thick line segment with rounded endcaps."""
        r = float(radius)
        min_x = max(0, int(math.floor(min(x0, x1) - r - 1.5)))
        min_y = max(0, int(math.floor(min(y0, y1) - r - 1.5)))
        max_x = min(self.width - 1, int(math.ceil(max(x0, x1) + r + 1.5)))
        max_y = min(self.height - 1, int(math.ceil(max(y0, y1) + r + 1.5)))
        if min_x > max_x or min_y > max_y:
            return

        vx = x1 - x0
        vy = y1 - y0
        len_sq = vx * vx + vy * vy
        cr, cg, cb = rgb

        if len_sq < 1e-6:
            self.draw_circle(x0, y0, r, rgb, alpha)
            return

        inv_len_sq = 1.0 / len_sq
        outer = r + 0.65
        outer_sq = outer * outer
        inner = max(0.0, r - 0.65)

        for y in range(min_y, max_y + 1):
            wy = y - y0
            for x in range(min_x, max_x + 1):
                wx = x - x0
                t = (wx * vx + wy * vy) * inv_len_sq
                if t <= 0.0:
                    dx, dy = wx, wy
                elif t >= 1.0:
                    dx, dy = x - x1, y - y1
                else:
                    dx = wx - t * vx
                    dy = wy - t * vy
                d2 = dx * dx + dy * dy
                if d2 >= outer_sq:
                    continue
                d = math.sqrt(d2)
                if d <= inner:
                    cov = 1.0
                else:
                    cov = max(0.0, min(1.0, (outer - d) / max(0.001, outer - inner)))
                self.blend_pixel(x, y, cr, cg, cb, alpha * cov)


# --- Clean Geometric Vector Stroke Font ---
# Coordinates in normalized [0..1] width x [0..1] height (0=top, 1=bottom).
# Each glyph maps to (advance_ratio, [polyline, ...]).

_GLYPHS = {
    " ": (0.38, []),
    "A": (0.72, [[(0.08, 1.0), (0.36, 0.05), (0.64, 1.0)], [(0.19, 0.68), (0.53, 0.68)]]),
    "B": (0.68, [[(0.10, 0.05), (0.10, 1.0)], [(0.10, 0.05), (0.44, 0.05), (0.56, 0.14), (0.56, 0.36), (0.44, 0.48), (0.10, 0.48)], [(0.44, 0.48), (0.59, 0.60), (0.59, 0.86), (0.46, 1.0), (0.10, 1.0)]]),
    "C": (0.70, [[(0.60, 0.22), (0.48, 0.06), (0.28, 0.06), (0.12, 0.24), (0.10, 0.52), (0.12, 0.80), (0.28, 0.99), (0.48, 0.99), (0.60, 0.84)]]),
    "D": (0.72, [[(0.10, 0.05), (0.10, 1.0), (0.40, 1.0), (0.58, 0.84), (0.62, 0.52), (0.58, 0.22), (0.40, 0.05), (0.10, 0.05)]]),
    "E": (0.64, [[(0.56, 0.05), (0.10, 0.05), (0.10, 1.0), (0.56, 1.0)], [(0.10, 0.50), (0.48, 0.50)]]),
    "F": (0.60, [[(0.54, 0.05), (0.10, 0.05), (0.10, 1.0)], [(0.10, 0.52), (0.46, 0.52)]]),
    "G": (0.74, [[(0.62, 0.22), (0.48, 0.06), (0.28, 0.06), (0.12, 0.24), (0.10, 0.52), (0.12, 0.80), (0.28, 0.99), (0.50, 0.99), (0.62, 0.82), (0.62, 0.54), (0.38, 0.54)]]),
    "H": (0.70, [[(0.10, 0.05), (0.10, 1.0)], [(0.60, 0.05), (0.60, 1.0)], [(0.10, 0.52), (0.60, 0.52)]]),
    "I": (0.34, [[(0.17, 0.05), (0.17, 1.0)]]),
    "J": (0.56, [[(0.46, 0.05), (0.46, 0.78), (0.36, 0.99), (0.20, 0.99), (0.08, 0.84)]]),
    "K": (0.68, [[(0.10, 0.05), (0.10, 1.0)], [(0.58, 0.05), (0.12, 0.55), (0.60, 1.0)]]),
    "L": (0.58, [[(0.10, 0.05), (0.10, 1.0), (0.52, 1.0)]]),
    "M": (0.84, [[(0.10, 1.0), (0.10, 0.05), (0.42, 0.66), (0.74, 0.05), (0.74, 1.0)]]),
    "N": (0.72, [[(0.10, 1.0), (0.10, 0.05), (0.62, 1.0), (0.62, 0.05)]]),
    "O": (0.74, [[(0.37, 0.05), (0.56, 0.14), (0.64, 0.52), (0.56, 0.90), (0.37, 1.0), (0.18, 0.90), (0.10, 0.52), (0.18, 0.14), (0.37, 0.05)]]),
    "P": (0.66, [[(0.10, 1.0), (0.10, 0.05), (0.44, 0.05), (0.58, 0.16), (0.58, 0.42), (0.44, 0.54), (0.10, 0.54)]]),
    "Q": (0.76, [[(0.37, 0.05), (0.56, 0.14), (0.64, 0.52), (0.56, 0.90), (0.37, 1.0), (0.18, 0.90), (0.10, 0.52), (0.18, 0.14), (0.37, 0.05)], [(0.44, 0.76), (0.66, 1.04)]]),
    "R": (0.68, [[(0.10, 1.0), (0.10, 0.05), (0.44, 0.05), (0.58, 0.16), (0.58, 0.40), (0.44, 0.52), (0.10, 0.52)], [(0.38, 0.52), (0.60, 1.0)]]),
    "S": (0.64, [[(0.54, 0.20), (0.42, 0.05), (0.22, 0.05), (0.10, 0.18), (0.10, 0.36), (0.24, 0.48), (0.46, 0.56), (0.56, 0.70), (0.56, 0.86), (0.42, 1.0), (0.20, 1.0), (0.08, 0.86)]]),
    "T": (0.64, [[(0.06, 0.05), (0.58, 0.05)], [(0.32, 0.05), (0.32, 1.0)]]),
    "U": (0.70, [[(0.10, 0.05), (0.10, 0.76), (0.22, 0.98), (0.48, 0.98), (0.60, 0.76), (0.60, 0.05)]]),
    "V": (0.68, [[(0.08, 0.05), (0.34, 1.0), (0.60, 0.05)]]),
    "W": (0.90, [[(0.08, 0.05), (0.24, 1.0), (0.45, 0.35), (0.66, 1.0), (0.82, 0.05)]]),
    "X": (0.66, [[(0.10, 0.05), (0.56, 1.0)], [(0.56, 0.05), (0.10, 1.0)]]),
    "Y": (0.66, [[(0.08, 0.05), (0.33, 0.52), (0.58, 0.05)], [(0.33, 0.52), (0.33, 1.0)]]),
    "Z": (0.64, [[(0.08, 0.05), (0.56, 0.05), (0.08, 1.0), (0.56, 1.0)]]),
    "a": (0.60, [[(0.12, 0.42), (0.26, 0.32), (0.44, 0.34), (0.50, 0.48), (0.50, 1.0)], [(0.50, 0.62), (0.22, 0.62), (0.10, 0.74), (0.10, 0.90), (0.22, 1.0), (0.42, 1.0), (0.50, 0.88)]]),
    "b": (0.62, [[(0.10, 0.04), (0.10, 1.0)], [(0.10, 0.50), (0.24, 0.33), (0.42, 0.33), (0.54, 0.48), (0.54, 0.84), (0.42, 1.0), (0.24, 1.0), (0.10, 0.84)]]),
    "c": (0.56, [[(0.48, 0.45), (0.36, 0.33), (0.20, 0.33), (0.09, 0.48), (0.09, 0.84), (0.20, 1.0), (0.36, 1.0), (0.48, 0.88)]]),
    "d": (0.62, [[(0.52, 0.04), (0.52, 1.0)], [(0.52, 0.50), (0.38, 0.33), (0.20, 0.33), (0.08, 0.48), (0.08, 0.84), (0.20, 1.0), (0.38, 1.0), (0.52, 0.84)]]),
    "e": (0.58, [[(0.09, 0.64), (0.50, 0.64), (0.50, 0.48), (0.38, 0.33), (0.22, 0.33), (0.09, 0.48), (0.09, 0.84), (0.22, 1.0), (0.40, 1.0), (0.49, 0.90)]]),
    "f": (0.40, [[(0.36, 0.06), (0.22, 0.06), (0.16, 0.18), (0.16, 1.0)], [(0.05, 0.38), (0.34, 0.38)]]),
    "g": (0.62, [[(0.52, 0.34), (0.52, 1.12), (0.40, 1.26), (0.20, 1.26), (0.10, 1.16)], [(0.52, 0.50), (0.38, 0.33), (0.20, 0.33), (0.08, 0.48), (0.08, 0.82), (0.20, 0.98), (0.38, 0.98), (0.52, 0.82)]]),
    "h": (0.60, [[(0.10, 0.04), (0.10, 1.0)], [(0.10, 0.52), (0.24, 0.34), (0.42, 0.34), (0.50, 0.48), (0.50, 1.0)]]),
    "i": (0.28, [[(0.14, 0.35), (0.14, 1.0)], [(0.14, 0.12), (0.14, 0.15)]]),
    "j": (0.32, [[(0.20, 0.35), (0.20, 1.12), (0.12, 1.24), (0.04, 1.24)], [(0.20, 0.12), (0.20, 0.15)]]),
    "k": (0.56, [[(0.10, 0.04), (0.10, 1.0)], [(0.48, 0.35), (0.12, 0.70), (0.50, 1.0)]]),
    "l": (0.28, [[(0.14, 0.04), (0.14, 1.0)]]),
    "m": (0.86, [[(0.10, 0.34), (0.10, 1.0)], [(0.10, 0.50), (0.22, 0.34), (0.36, 0.34), (0.44, 0.48), (0.44, 1.0)], [(0.44, 0.50), (0.56, 0.34), (0.70, 0.34), (0.78, 0.48), (0.78, 1.0)]]),
    "n": (0.60, [[(0.10, 0.34), (0.10, 1.0)], [(0.10, 0.52), (0.24, 0.34), (0.42, 0.34), (0.50, 0.48), (0.50, 1.0)]]),
    "o": (0.62, [[(0.31, 0.33), (0.46, 0.40), (0.52, 0.66), (0.46, 0.92), (0.31, 1.0), (0.16, 0.92), (0.10, 0.66), (0.16, 0.40), (0.31, 0.33)]]),
    "p": (0.62, [[(0.10, 0.34), (0.10, 1.25)], [(0.10, 0.50), (0.24, 0.33), (0.42, 0.33), (0.54, 0.48), (0.54, 0.84), (0.42, 1.0), (0.24, 1.0), (0.10, 0.84)]]),
    "q": (0.62, [[(0.52, 0.34), (0.52, 1.25)], [(0.52, 0.50), (0.38, 0.33), (0.20, 0.33), (0.08, 0.48), (0.08, 0.84), (0.20, 1.0), (0.38, 1.0), (0.52, 0.84)]]),
    "r": (0.40, [[(0.10, 0.34), (0.10, 1.0)], [(0.10, 0.54), (0.22, 0.35), (0.35, 0.35)]]),
    "s": (0.52, [[(0.44, 0.44), (0.34, 0.33), (0.18, 0.33), (0.09, 0.44), (0.10, 0.56), (0.22, 0.64), (0.38, 0.70), (0.45, 0.82), (0.38, 0.98), (0.20, 1.0), (0.08, 0.90)]]),
    "t": (0.40, [[(0.18, 0.14), (0.18, 0.88), (0.26, 1.0), (0.35, 1.0)], [(0.06, 0.38), (0.34, 0.38)]]),
    "u": (0.60, [[(0.10, 0.34), (0.10, 0.84), (0.20, 1.0), (0.38, 1.0), (0.50, 0.84)], [(0.50, 0.34), (0.50, 1.0)]]),
    "v": (0.56, [[(0.08, 0.35), (0.28, 1.0), (0.48, 0.35)]]),
    "w": (0.80, [[(0.07, 0.35), (0.22, 1.0), (0.40, 0.48), (0.58, 1.0), (0.73, 0.35)]]),
    "x": (0.54, [[(0.08, 0.35), (0.46, 1.0)], [(0.46, 0.35), (0.08, 1.0)]]),
    "y": (0.56, [[(0.08, 0.35), (0.28, 0.98)], [(0.48, 0.35), (0.20, 1.24), (0.10, 1.26)]]),
    "z": (0.52, [[(0.08, 0.35), (0.44, 0.35), (0.08, 1.0), (0.44, 1.0)]]),
    "0": (0.64, [[(0.32, 0.05), (0.48, 0.15), (0.54, 0.52), (0.48, 0.90), (0.32, 1.0), (0.16, 0.90), (0.10, 0.52), (0.16, 0.15), (0.32, 0.05)]]),
    "1": (0.48, [[(0.14, 0.22), (0.28, 0.06), (0.28, 1.0)], [(0.12, 1.0), (0.42, 1.0)]]),
    "2": (0.62, [[(0.10, 0.24), (0.20, 0.06), (0.42, 0.06), (0.52, 0.20), (0.50, 0.40), (0.10, 1.0), (0.54, 1.0)]]),
    "3": (0.62, [[(0.10, 0.18), (0.22, 0.05), (0.42, 0.05), (0.52, 0.18), (0.52, 0.36), (0.38, 0.49), (0.24, 0.49)], [(0.38, 0.49), (0.54, 0.64), (0.54, 0.86), (0.42, 1.0), (0.20, 1.0), (0.09, 0.88)]]),
    "4": (0.64, [[(0.46, 1.0), (0.46, 0.05), (0.08, 0.70), (0.56, 0.70)]]),
    "5": (0.62, [[(0.50, 0.05), (0.14, 0.05), (0.12, 0.46), (0.26, 0.38), (0.42, 0.40), (0.54, 0.56), (0.54, 0.84), (0.40, 1.0), (0.20, 1.0), (0.09, 0.88)]]),
    "6": (0.62, [[(0.48, 0.14), (0.36, 0.05), (0.20, 0.10), (0.10, 0.36), (0.10, 0.82), (0.22, 1.0), (0.42, 1.0), (0.54, 0.84), (0.54, 0.60), (0.42, 0.46), (0.22, 0.46), (0.10, 0.60)]]),
    "7": (0.58, [[(0.08, 0.05), (0.52, 0.05), (0.22, 1.0)]]),
    "8": (0.62, [[(0.31, 0.48), (0.46, 0.38), (0.49, 0.20), (0.38, 0.05), (0.24, 0.05), (0.13, 0.20), (0.16, 0.38), (0.31, 0.48), (0.50, 0.62), (0.52, 0.84), (0.40, 1.0), (0.22, 1.0), (0.10, 0.84), (0.12, 0.62), (0.31, 0.48)]]),
    "9": (0.62, [[(0.14, 0.90), (0.26, 1.0), (0.42, 0.94), (0.52, 0.68), (0.52, 0.24), (0.40, 0.05), (0.20, 0.05), (0.09, 0.22), (0.09, 0.44), (0.20, 0.56), (0.40, 0.56), (0.52, 0.44)]]),
    ".": (0.26, [[(0.13, 0.94), (0.13, 0.97)]]),
    ",": (0.28, [[(0.15, 0.92), (0.10, 1.12)]]),
    ":": (0.28, [[(0.14, 0.38), (0.14, 0.41)], [(0.14, 0.88), (0.14, 0.91)]]),
    "-": (0.44, [[(0.08, 0.58), (0.36, 0.58)]]),
    "+": (0.56, [[(0.28, 0.26), (0.28, 0.82)], [(0.06, 0.54), (0.50, 0.54)]]),
    "/": (0.46, [[(0.08, 1.02), (0.38, 0.04)]]),
    "(": (0.34, [[(0.26, 0.04), (0.12, 0.34), (0.12, 0.72), (0.26, 1.04)]]),
    ")": (0.34, [[(0.08, 0.04), (0.22, 0.34), (0.22, 0.72), (0.08, 1.04)]]),
    "'": (0.24, [[(0.12, 0.06), (0.12, 0.26)]]),
    "&": (0.72, [[(0.58, 1.0), (0.16, 0.38), (0.18, 0.14), (0.34, 0.06), (0.46, 0.16), (0.44, 0.34), (0.12, 0.64), (0.12, 0.86), (0.28, 1.0), (0.48, 0.92), (0.60, 0.66)]]),
    "→": (0.76, [[(0.08, 0.56), (0.66, 0.56)], [(0.48, 0.36), (0.66, 0.56), (0.48, 0.76)]]),
    "↑": (0.54, [[(0.27, 0.94), (0.27, 0.12)], [(0.10, 0.32), (0.27, 0.12), (0.44, 0.32)]]),
    "·": (0.34, [[(0.17, 0.54), (0.17, 0.57)]]),
}


def _glyph_for(ch):
    if ch in _GLYPHS:
        return _GLYPHS[ch]
    if ch in ("–", "—"):
        return _GLYPHS["-"]
    if ch == "➔":
        return _GLYPHS["→"]
    return _GLYPHS.get(ch.upper(), _GLYPHS[" "])


def measure_text(text, height_px, tracking=0.06):
    total = 0.0
    for ch in text:
        adv, _ = _glyph_for(ch)
        total += (adv + tracking) * height_px
    return max(0.0, total - tracking * height_px) if text else 0.0


def truncate_text(text, height_px, max_width_px, tracking=0.06):
    if measure_text(text, height_px, tracking) <= max_width_px:
        return text
    ellipsis = "..."
    ell_w = measure_text(ellipsis, height_px, tracking)
    out = []
    used = 0.0
    for ch in text:
        adv, _ = _glyph_for(ch)
        step = (adv + tracking) * height_px
        if used + step + ell_w > max_width_px:
            break
        out.append(ch)
        used += step
    return "".join(out).rstrip() + ellipsis


def draw_text(canvas, x, y, text, height_px, rgb, stroke_radius=None, alpha=1.0, tracking=0.06):
    if not text:
        return
    r = stroke_radius if stroke_radius is not None else max(1.0, height_px * 0.072)
    cursor_x = float(x)
    for ch in text:
        adv, strokes = _glyph_for(ch)
        for poly in strokes:
            if len(poly) == 1:
                px, py = poly[0]
                canvas.draw_circle(cursor_x + px * height_px, y + py * height_px, r * 1.15, rgb, alpha)
            elif len(poly) == 2 and poly[0][0] == poly[1][0] and abs(poly[0][1] - poly[1][1]) < 0.05:
                px, py = poly[0]
                canvas.draw_circle(cursor_x + px * height_px, y + py * height_px, r * 1.15, rgb, alpha)
            else:
                for i in range(len(poly) - 1):
                    x0 = cursor_x + poly[i][0] * height_px
                    y0 = y + poly[i][1] * height_px
                    x1 = cursor_x + poly[i + 1][0] * height_px
                    y1 = y + poly[i + 1][1] * height_px
                    canvas.draw_capsule(x0, y0, x1, y1, r, rgb, alpha)
        cursor_x += (adv + tracking) * height_px


def _draw_pin(canvas, cx, cy, fill_rgb):
    # Subtle drop shadow
    canvas.draw_circle(cx, cy + 3, 15.0, (0, 0, 0), 0.38)
    # Crisp white outer ring
    canvas.draw_circle(cx, cy, 13.0, (255, 255, 255), 0.98)
    # Vibrant core
    canvas.draw_circle(cx, cy, 9.2, fill_rgb, 1.0)
    # Tiny specular center dot
    canvas.draw_circle(cx, cy, 3.0, (255, 255, 255), 0.92)


def render_route_preview_png(
    *,
    name,
    start_lat,
    start_lon,
    end_lat,
    end_lon,
    start_point_name="",
    end_point_name="",
    waypoints=None,
    segments=None,
    total_length_meters=None,
    elevation_gain_meters=None,
    fetch_tiles=True,
):
    """Render a 1200x630 Open Graph / iMessage PNG preview of a bike route."""
    width = PREVIEW_WIDTH
    height = PREVIEW_HEIGHT
    canvas = Canvas(width, height, bg=(11, 18, 25))

    waypoints = waypoints or []
    segments = segments or []

    all_points = [(float(start_lat), float(start_lon)), (float(end_lat), float(end_lon))]
    for wp in waypoints:
        if isinstance(wp, dict) and wp.get("lat") is not None and wp.get("lon") is not None:
            all_points.append((float(wp["lat"]), float(wp["lon"])))
    for seg in segments:
        for pt in seg.get("coords") or []:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                all_points.append((float(pt[0]), float(pt[1])))

    zoom, world_left, world_top = _choose_zoom_and_center(all_points, width, height)

    # 1. Composite real CartoDB Dark Matter basemap tiles (with graceful offline fallback)
    tiles_drawn = 0
    if fetch_tiles:
        tx0 = int(math.floor(world_left / TILE_SIZE))
        ty0 = int(math.floor(world_top / TILE_SIZE))
        tx1 = int(math.floor((world_left + width - 1) / TILE_SIZE))
        ty1 = int(math.floor((world_top + height - 1) / TILE_SIZE))
        tile_coords = [(zoom, tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]
        if len(tile_coords) <= 36:
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda t: (t, _fetch_basemap_tile_rgb(*t)), tile_coords))
            for (_, tx, ty), rgb in results:
                if rgb is not None:
                    dst_x = int(round(tx * TILE_SIZE - world_left))
                    dst_y = int(round(ty * TILE_SIZE - world_top))
                    canvas.blit_rgb(rgb, TILE_SIZE, TILE_SIZE, dst_x, dst_y)
                    tiles_drawn += 1

    if tiles_drawn == 0:
        canvas.draw_fallback_grid()

    def project(lat, lon):
        wx, wy = _lat_lon_to_world_px(lat, lon, zoom)
        return wx - world_left, wy - world_top

    # 2. Prepare projected route polylines (fallback to straight/waypoint line if no segments)
    projected_segments = []
    for seg in segments:
        coords = seg.get("coords") or []
        if len(coords) < 2:
            continue
        pts = [project(pt[0], pt[1]) for pt in coords]
        seg_rgb = _segment_rgb(seg)
        projected_segments.append((pts, seg_rgb))

    if not projected_segments:
        fallback_pts = [project(start_lat, start_lon)]
        for wp in waypoints:
            if isinstance(wp, dict) and wp.get("lat") is not None and wp.get("lon") is not None:
                fallback_pts.append(project(float(wp["lat"]), float(wp["lon"])))
        fallback_pts.append(project(end_lat, end_lon))
        projected_segments.append((fallback_pts, DEFAULT_ROUTE_RGB))

    # Pass A: Soft mint glow halo
    for pts, seg_rgb in projected_segments:
        for i in range(len(pts) - 1):
            canvas.draw_capsule(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], 9.5, seg_rgb, 0.22)

    # Pass B: Crisp dark casing
    for pts, _ in projected_segments:
        for i in range(len(pts) - 1):
            canvas.draw_capsule(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], 5.8, (6, 12, 18), 0.92)

    # Pass C: Vibrant infrastructure-colored inner route line
    for pts, seg_rgb in projected_segments:
        for i in range(len(pts) - 1):
            canvas.draw_capsule(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], 3.5, seg_rgb, 1.0)

    # 3. Waypoint, Start, and Destination pins
    for wp in waypoints:
        if isinstance(wp, dict) and wp.get("lat") is not None and wp.get("lon") is not None:
            wx, wy = project(float(wp["lat"]), float(wp["lon"]))
            if wp.get("kind") == "via":
                canvas.draw_circle(wx, wy, 5.5, (6, 12, 18), 0.95)
                canvas.draw_circle(wx, wy, 3.8, (255, 255, 255), 1.0)
            else:
                canvas.draw_circle(wx, wy, 7.5, (255, 255, 255), 0.95)
                canvas.draw_circle(wx, wy, 5.0, (255, 179, 0), 1.0)

    sx, sy = project(start_lat, start_lon)
    ex, ey = project(end_lat, end_lon)
    _draw_pin(canvas, sx, sy, (0, 230, 118))
    _draw_pin(canvas, ex, ey, (255, 59, 92))

    # 4. Subtle bottom gradient scrim for readability
    canvas.draw_bottom_gradient(410, rgb=(7, 13, 19), max_alpha=0.82)

    # 5. Top-left Brand Badge ("COLORADO BIKE MAP")
    brand_text = "COLORADO BIKE MAP"
    brand_h = 15
    brand_w = measure_text(brand_text, brand_h, tracking=0.14)
    pill_x0, pill_y0 = 32, 28
    pill_x1 = pill_x0 + 42 + brand_w + 20
    pill_y1 = pill_y0 + 40
    canvas.draw_rounded_rect(
        pill_x0, pill_y0, pill_x1, pill_y1,
        radius=20,
        fill_rgb=(10, 18, 26),
        fill_alpha=0.86,
        border_rgb=(100, 255, 218),
        border_alpha=0.38,
    )
    canvas.draw_circle(pill_x0 + 21, (pill_y0 + pill_y1) * 0.5, 5.5, (0, 230, 118), 1.0)
    draw_text(canvas, pill_x0 + 36, pill_y0 + 12.5, brand_text, brand_h, (236, 253, 245), stroke_radius=1.35, tracking=0.14)

    # 6. Bottom Frosted Info Card
    card_x0, card_y0, card_x1, card_y1 = 32, 480, width - 32, height - 30
    canvas.draw_rounded_rect(
        card_x0, card_y0, card_x1, card_y1,
        radius=18,
        fill_rgb=(11, 18, 26),
        fill_alpha=0.90,
        border_rgb=(255, 255, 255),
        border_alpha=0.14,
    )

    # Right-side metrics
    metrics = []
    if isinstance(total_length_meters, (int, float)) and math.isfinite(total_length_meters) and total_length_meters > 0:
        miles = total_length_meters / 1609.34
        minutes = max(1, int(round(miles * 5.0)))
        metrics.append((f"{miles:.1f} mi", "DISTANCE", (100, 255, 218)))
        metrics.append((f"{minutes} min", "EST. TIME", (241, 245, 249)))
    if isinstance(elevation_gain_meters, (int, float)) and math.isfinite(elevation_gain_meters) and elevation_gain_meters > 1.0:
        feet = int(round(elevation_gain_meters * 3.28084))
        metrics.append((f"↑ {feet} ft", "ASCENT", (56, 189, 248)))

    val_h = 26
    lbl_h = 11
    metric_gap = 36
    metric_widths = [max(measure_text(v, val_h), measure_text(l, lbl_h, tracking=0.12)) for v, l, _ in metrics]
    total_metrics_w = sum(metric_widths) + metric_gap * max(0, len(metrics) - 1)
    metrics_right_edge = card_x1 - 30
    metrics_left_edge = metrics_right_edge - total_metrics_w

    if metrics:
        # Subtle vertical divider between title and stats
        div_x = int(metrics_left_edge - 26)
        for dy in range(card_y0 + 22, card_y1 - 22):
            canvas.blend_pixel(div_x, dy, 255, 255, 255, 0.14)

        cursor_x = metrics_left_edge
        for (val_text, lbl_text, val_rgb), mw in zip(metrics, metric_widths):
            draw_text(canvas, cursor_x, card_y0 + 28, val_text, val_h, val_rgb, stroke_radius=2.1)
            draw_text(canvas, cursor_x, card_y0 + 68, lbl_text, lbl_h, (148, 163, 184), stroke_radius=1.05, tracking=0.12)
            cursor_x += mw + metric_gap

    # Left-side Title + Endpoints
    text_x = card_x0 + 28
    max_title_w = (metrics_left_edge - 54 - text_x) if metrics else (card_x1 - 28 - text_x)
    max_title_w = max(240, max_title_w)

    title_str = truncate_text((name or "Shared Bike Route").strip() or "Shared Bike Route", 28, max_title_w)
    draw_text(canvas, text_x, card_y0 + 24, title_str, 28, (248, 250, 252), stroke_radius=2.2)

    left_label = (start_point_name or f"{float(start_lat):.4f}, {float(start_lon):.4f}").strip()
    right_label = (end_point_name or f"{float(end_lat):.4f}, {float(end_lon):.4f}").strip()
    subtitle_raw = f"{left_label} → {right_label}"
    subtitle_str = truncate_text(subtitle_raw, 16, max_title_w)
    draw_text(canvas, text_x, card_y0 + 70, subtitle_str, 16, (148, 163, 184), stroke_radius=1.35)

    return encode_png_rgb(width, height, canvas.buf)
