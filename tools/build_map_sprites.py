#!/usr/bin/env python3
"""Build self-hosted MapLibre sprite sheets (1x and 2x) merging OpenFreeMap's
base ``ofm`` icons with razor-sharp Apple-Maps-style SDF turn-lane arrow icons.

Outputs:
  frontend/map-sprites/cbm.png
  frontend/map-sprites/cbm.json
  frontend/map-sprites/cbm@2x.png
  frontend/map-sprites/cbm@2x.json

Requires headless Google Chrome (for Canvas 2D compositing & PNG export).
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import socketserver
import subprocess
import threading
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(REPO_ROOT, "frontend", "map-sprites")
OFM_SPRITE_BASE = "https://tiles.openfreemap.org/sprites/ofm_f384/ofm"

CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

ARROW_NAMES = [
    "turn_through",
    "turn_left",
    "turn_right",
    "turn_through_left",
    "turn_through_right",
    "turn_left_right",
    "turn_left_through_right",
    "turn_slight_left",
    "turn_slight_right",
    "turn_through_slight_left",
    "turn_through_slight_right",
    "turn_reverse",
    "turn_left_reverse",
]


def _fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


BUILDER_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"></head><body>
<script>
const post = (p, b) => fetch(p, {method: 'POST', body: JSON.stringify(b)}).catch(() => {});

// Exact O(n) Felzenszwalb-Huttenlocher 1D squared Euclidean distance transform
function edt1d(f, n, v, z, d) {
  let k = 0;
  v[0] = 0;
  z[0] = -1e20;
  z[1] = 1e20;
  for (let q = 1; q < n; q++) {
    let s = ((f[q] + q * q) - (f[v[k]] + v[k] * v[k])) / (2 * q - 2 * v[k]);
    while (s <= z[k]) {
      k--;
      s = ((f[q] + q * q) - (f[v[k]] + v[k] * v[k])) / (2 * q - 2 * v[k]);
    }
    k++;
    v[k] = q;
    z[k] = s;
    z[k + 1] = 1e20;
  }
  k = 0;
  for (let q = 0; q < n; q++) {
    while (z[k + 1] < q) k++;
    const dx = q - v[k];
    d[q] = dx * dx + f[v[k]];
  }
}

function edt2d(grid, w, h) {
  const maxDim = Math.max(w, h);
  const f = new Float64Array(maxDim);
  const d = new Float64Array(maxDim);
  const v = new Int32Array(maxDim);
  const z = new Float64Array(maxDim + 1);

  for (let x = 0; x < w; x++) {
    for (let y = 0; y < h; y++) f[y] = grid[y * w + x];
    edt1d(f, h, v, z, d);
    for (let y = 0; y < h; y++) grid[y * w + x] = d[y];
  }
  for (let y = 0; y < h; y++) {
    const off = y * w;
    for (let x = 0; x < w; x++) f[x] = grid[off + x];
    edt1d(f, w, v, z, d);
    for (let x = 0; x < w; x++) grid[off + x] = Math.sqrt(d[x]);
  }
}

// Draw a filled Apple-Maps / MUTCD style turn arrow in normalized 100x132 space (pointing UP = North)
function drawArrowShape(ctx, name) {
  ctx.fillStyle = '#ffffff';
  ctx.strokeStyle = '#ffffff';
  ctx.lineCap = 'butt';
  ctx.lineJoin = 'round';

  // Filled triangular arrowhead at tip (tipX, tipY) pointing along angle rad (0 = UP, +CW)
  function drawHead(tipX, tipY, angleRad, len, halfW) {
    ctx.save();
    ctx.translate(tipX, tipY);
    ctx.rotate(angleRad);
    ctx.beginPath();
    ctx.moveTo(0, 0);
    ctx.lineTo(-halfW, len);
    ctx.lineTo(halfW, len);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  const W = 12.5; // crisp bold shaft width in 100x132 units
  const HEAD_L = 23.0;
  const HEAD_HW = 16.5;
  const SUB_L = 20.0;
  const SUB_HW = 14.5;

  function drawStraightStem(x, yBot, yTop, w = W) {
    ctx.fillRect(x - w / 2, yTop, w, yBot - yTop);
  }

  // Smooth 90-deg curved turn arm from vertical stem at (x0, yJoin) turning horizontally to (xEnd, yTurn)
  function drawTurn90(x0, yJoin, dir, r, xTip, headL, headHW, w = W) {
    // dir = -1 for left, +1 for right
    const cx = x0 + dir * r;
    const cy = yJoin;
    const yTurn = cy - r;
    ctx.lineWidth = w;
    ctx.beginPath();
    if (dir < 0) {
      // Turning left: arc from angle 0 (rightmost of circle at x0) CCW to -PI/2 (top of circle)
      ctx.arc(cx, cy, r, 0, -Math.PI / 2, true);
    } else {
      // Turning right: arc from angle PI (leftmost of circle at x0) CW to -PI/2 (top of circle)
      ctx.arc(cx, cy, r, Math.PI, -Math.PI / 2, false);
    }
    const shaftEnd = xTip - dir * (headL * 0.72);
    ctx.lineTo(shaftEnd, yTurn);
    ctx.stroke();
    drawHead(xTip, yTurn, dir < 0 ? -Math.PI / 2 : Math.PI / 2, headL, headHW);
  }

  function drawSlight(x0, yJoin, dir, angleDeg, len, headL, headHW, w = W) {
    const rad = (dir * angleDeg * Math.PI) / 180;
    const dx = Math.sin(rad);
    const dy = -Math.cos(rad);
    const tipX = x0 + dx * len;
    const tipY = yJoin + dy * len;
    const shaftEndX = x0 + dx * (len - headL * 0.72);
    const shaftEndY = yJoin + dy * (len - headL * 0.72);
    ctx.lineWidth = w;
    ctx.beginPath();
    ctx.moveTo(x0, yJoin + 2);
    ctx.quadraticCurveTo(x0, yJoin - 10, shaftEndX, shaftEndY);
    ctx.stroke();
    drawHead(tipX, tipY, rad, headL, headHW);
  }

  if (name === 'turn_through') {
    drawStraightStem(50, 118, 30, W);
    drawHead(50, 14, 0, HEAD_L, HEAD_HW);
  } else if (name === 'turn_left') {
    drawStraightStem(62, 118, 60, W);
    drawTurn90(62, 62, -1, 20, 14, HEAD_L, HEAD_HW, W);
  } else if (name === 'turn_right') {
    drawStraightStem(38, 118, 60, W);
    drawTurn90(38, 62, +1, 20, 86, HEAD_L, HEAD_HW, W);
  } else if (name === 'turn_through_left') {
    drawStraightStem(63, 118, 30, W * 0.92);
    drawHead(63, 14, 0, SUB_L, SUB_HW);
    drawTurn90(63, 74, -1, 18, 12, SUB_L, SUB_HW, W * 0.90);
  } else if (name === 'turn_through_right') {
    drawStraightStem(37, 118, 30, W * 0.92);
    drawHead(37, 14, 0, SUB_L, SUB_HW);
    drawTurn90(37, 74, +1, 18, 88, SUB_L, SUB_HW, W * 0.90);
  } else if (name === 'turn_left_right') {
    drawStraightStem(50, 118, 64, W * 0.92);
    drawTurn90(50, 66, -1, 16, 10, SUB_L, SUB_HW, W * 0.88);
    drawTurn90(50, 66, +1, 16, 90, SUB_L, SUB_HW, W * 0.88);
  } else if (name === 'turn_left_through_right') {
    drawStraightStem(50, 118, 30, W * 0.88);
    drawHead(50, 14, 0, SUB_L * 0.92, SUB_HW * 0.92);
    drawTurn90(50, 74, -1, 15, 9, SUB_L * 0.90, SUB_HW * 0.90, W * 0.84);
    drawTurn90(50, 74, +1, 15, 91, SUB_L * 0.90, SUB_HW * 0.90, W * 0.84);
  } else if (name === 'turn_slight_left') {
    drawStraightStem(58, 118, 70, W);
    drawSlight(58, 72, -1, 35, 62, HEAD_L, HEAD_HW, W);
  } else if (name === 'turn_slight_right') {
    drawStraightStem(42, 118, 70, W);
    drawSlight(42, 72, +1, 35, 62, HEAD_L, HEAD_HW, W);
  } else if (name === 'turn_through_slight_left') {
    drawStraightStem(62, 118, 30, W * 0.92);
    drawHead(62, 14, 0, SUB_L, SUB_HW);
    drawSlight(62, 78, -1, 38, 56, SUB_L, SUB_HW, W * 0.88);
  } else if (name === 'turn_through_slight_right') {
    drawStraightStem(38, 118, 30, W * 0.92);
    drawHead(38, 14, 0, SUB_L, SUB_HW);
    drawSlight(38, 78, +1, 38, 56, SUB_L, SUB_HW, W * 0.88);
  } else if (name === 'turn_reverse') {
    // Crisp U-turn to the left
    const w = W * 0.92;
    ctx.lineWidth = w;
    drawStraightStem(66, 118, 48, w);
    ctx.beginPath();
    ctx.arc(48, 48, 18, 0, Math.PI, true);
    ctx.lineTo(30, 80);
    ctx.stroke();
    drawHead(30, 96, Math.PI, SUB_L, SUB_HW);
  } else if (name === 'turn_left_reverse') {
    const w = W * 0.86;
    ctx.lineWidth = w;
    drawStraightStem(68, 118, 46, w);
    drawTurn90(68, 66, -1, 16, 10, SUB_L * 0.92, SUB_HW * 0.92, w);
    ctx.beginPath();
    ctx.arc(52, 44, 16, 0, Math.PI, true);
    ctx.lineTo(36, 86);
    ctx.stroke();
    drawHead(36, 102, Math.PI, SUB_L * 0.88, SUB_HW * 0.88);
  }
}

function renderArrowSDFCanvas(name, outW, outH, radiusPx) {
  // Supersample 2x for ultra-smooth anti-aliased edge distance
  const ss = 2;
  const sw = outW * ss;
  const sh = outH * ss;
  const src = document.createElement('canvas');
  src.width = sw;
  src.height = sh;
  const sctx = src.getContext('2d');
  sctx.clearRect(0, 0, sw, sh);
  sctx.save();
  // Leave SDF margin around the 100x132 shape so distance field never clips
  const pad = radiusPx * ss;
  const innerW = sw - 2 * pad;
  const innerH = sh - 2 * pad;
  const scale = Math.min(innerW / 100, innerH / 132);
  sctx.translate((sw - 100 * scale) / 2, (sh - 132 * scale) / 2);
  sctx.scale(scale, scale);
  drawArrowShape(sctx, name);
  sctx.restore();

  const img = sctx.getImageData(0, 0, sw, sh).data;
  const INF = 1e20;
  const gridOuter = new Float64Array(sw * sh);
  const gridInner = new Float64Array(sw * sh);
  for (let i = 0; i < sw * sh; i++) {
    const a = img[i * 4 + 3] / 255;
    if (a === 1) {
      gridOuter[i] = 0;
      gridInner[i] = INF;
    } else if (a === 0) {
      gridOuter[i] = INF;
      gridInner[i] = 0;
    } else {
      const d = 0.5 - a;
      gridOuter[i] = d > 0 ? d * d : 0;
      gridInner[i] = d < 0 ? d * d : 0;
    }
  }
  edt2d(gridOuter, sw, sh);
  edt2d(gridInner, sw, sh);

  // Downsample SDF to outW x outH; MapLibre SDF convention: 0.75 = on edge, radius = 8*pixelRatio
  const out = document.createElement('canvas');
  out.width = outW;
  out.height = outH;
  const octx = out.getContext('2d');
  const oimg = octx.createImageData(outW, outH);
  const cutoff = 0.25;
  const radiusSS = radiusPx * ss;
  for (let y = 0; y < outH; y++) {
    for (let x = 0; x < outW; x++) {
      let distSum = 0;
      for (let dy = 0; dy < ss; dy++) {
        for (let dx = 0; dx < ss; dx++) {
          const idx = (y * ss + dy) * sw + (x * ss + dx);
          distSum += gridOuter[idx] - gridInner[idx];
        }
      }
      const dist = distSum / (ss * ss);
      const val = Math.max(0, Math.min(255, Math.round(255 * (1 - cutoff - dist / radiusSS))));
      const p = (y * outW + x) * 4;
      oimg.data[p] = 255;
      oimg.data[p + 1] = 255;
      oimg.data[p + 2] = 255;
      oimg.data[p + 3] = val;
    }
  }
  octx.putImageData(oimg, 0, 0);
  return out;
}

function loadImg(url) {
  return new Promise((res, rej) => {
    const img = new Image();
    img.onload = () => res(img);
    img.onerror = rej;
    img.src = url;
  });
}

async function buildScale(scale, arrowNames) {
  const suffix = scale === 2 ? '@2x' : '';
  const baseJson = await (await fetch(`/ofm${suffix}.json`)).json();
  const baseImg = await loadImg(`/ofm${suffix}.png`);

  const iconW = 48 * scale;
  const iconH = 60 * scale;
  const radius = 8 * scale;
  const cols = Math.max(1, Math.floor(baseImg.width / iconW));
  const rows = Math.ceil(arrowNames.length / cols);

  const outW = Math.max(baseImg.width, cols * iconW);
  const outH = baseImg.height + rows * iconH;

  const canvas = document.createElement('canvas');
  canvas.width = outW;
  canvas.height = outH;
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, outW, outH);
  ctx.drawImage(baseImg, 0, 0);

  const mergedJson = {...baseJson};
  arrowNames.forEach((name, idx) => {
    const col = idx % cols;
    const row = Math.floor(idx / cols);
    const x = col * iconW;
    const y = baseImg.height + row * iconH;
    const sdfCanvas = renderArrowSDFCanvas(name, iconW, iconH, radius);
    ctx.drawImage(sdfCanvas, x, y);
    mergedJson[name] = {
      width: iconW,
      height: iconH,
      x: x,
      y: y,
      pixelRatio: scale,
      sdf: true
    };
  });

  // Also generate a dark-background visual preview sheet of all 13 arrows (at 2x)
  let previewPng = null;
  if (scale === 2) {
    const prev = document.createElement('canvas');
    prev.width = arrowNames.length * 76;
    prev.height = 104;
    const pctx = prev.getContext('2d');
    pctx.fillStyle = '#1a1e26';
    pctx.fillRect(0, 0, prev.width, prev.height);
    arrowNames.forEach((name, idx) => {
      pctx.save();
      pctx.translate(idx * 76 + 13, 8);
      pctx.scale(0.50, 0.50);
      drawArrowShape(pctx, name);
      pctx.restore();
      pctx.fillStyle = '#94a3b8';
      pctx.font = '8px monospace';
      pctx.textAlign = 'center';
      pctx.fillText(name.replace('turn_', ''), idx * 76 + 38, 92);
    });
    previewPng = prev.toDataURL('image/png');
  }

  return {
    suffix,
    png: canvas.toDataURL('image/png'),
    json: mergedJson,
    previewPng
  };
}

async function main() {
  const names = ARROW_NAMES_JSON;
  const r1 = await buildScale(1, names);
  const r2 = await buildScale(2, names);
  await post('/save', {r1, r2});
}
main().catch(e => post('/err', {err: String(e)}));
</script>
</body></html>"""


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    assets = {}
    for suffix in (".json", ".png", "@2x.json", "@2x.png"):
        assets[f"/ofm{suffix}"] = _fetch_bytes(f"{OFM_SPRITE_BASE}{suffix}")

    html = BUILDER_HTML.replace("ARROW_NAMES_JSON", json.dumps(ARROW_NAMES)).encode("utf-8")
    done_evt = threading.Event()
    result_err = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if self.path in assets:
                data = assets[self.path]
                ctype = "application/json" if self.path.endswith(".json") else "image/png"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n))
            if self.path == "/err":
                result_err.append(payload.get("err"))
                done_evt.set()
            elif self.path == "/save":
                for rec in (payload["r1"], payload["r2"]):
                    suf = rec["suffix"]
                    png_raw = base64.b64decode(rec["png"].split(",", 1)[1])
                    with open(os.path.join(OUT_DIR, f"cbm{suf}.png"), "wb") as f:
                        f.write(png_raw)
                    with open(os.path.join(OUT_DIR, f"cbm{suf}.json"), "w", encoding="utf-8") as f:
                        json.dump(rec["json"], f, separators=(",", ":"), sort_keys=True)
                    print(
                        f"Wrote frontend/map-sprites/cbm{suf}.png ({len(png_raw)/1024:.1f} KiB) "
                        f"+ cbm{suf}.json ({len(rec['json'])} icons)"
                    )
                    if rec.get("previewPng"):
                        prev_raw = base64.b64decode(rec["previewPng"].split(",", 1)[1])
                        with open("/tmp/arrow_sprites_preview.png", "wb") as f:
                            f.write(prev_raw)
                done_evt.set()
            self.send_response(200)
            self.end_headers()

    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    proc = subprocess.Popen(
        [
            CHROME_BIN,
            "--headless=new",
            "--disable-gpu-sandbox",
            "--window-size=400,200",
            f"http://127.0.0.1:{port}/",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not done_evt.wait(timeout=30):
            raise RuntimeError("Timed out building sprite sheets in headless Chrome")
        if result_err:
            raise RuntimeError(f"Sprite builder failed: {result_err[0]}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
        httpd.shutdown()


if __name__ == "__main__":
    main()
