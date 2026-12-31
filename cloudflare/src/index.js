/**
 * Colorado Bike Map — Cloudflare Free-Tier Edge Worker.
 *
 * Serves:
 *   - Static web frontend via Workers Static Assets ([assets] in wrangler.toml)
 *   - Canonical MapLibre styles: GET /map-styles/{dark,daylight}.json
 *   - Immutable PMTiles v3 vector tiles & TileJSON from R2:
 *       GET /tiles/<version>/bike-routes/tilejson.json
 *       GET /tiles/<version>/bike-routes/<z>/<x>/<y>.pbf
 *   - Edge health/version probe: GET /edge-health
 *
 * Origin bypass (defense-in-depth):
 *   - Cloudflare zone routes bypass this Worker for /api/*, /pb/*, /a/*, /internal/*
 *   - If invoked directly, /internal/* and /pb/_* fail closed with 404;
 *     /api/*, /pb/*, /a/* forward transparently to the origin.
 */

import { R2PMTilesArchive } from "./pmtiles.js";
import { STYLE_TEMPLATES } from "./styles.generated.js";

const DEFAULT_BASEMAP_TILEJSON_URL = "https://tiles.openfreemap.org/planet";
const IMMUTABLE_TILE_CACHE_CONTROL = "public, max-age=31536000, immutable";
const STYLE_CACHE_CONTROL = "public, max-age=300, stale-while-revalidate=86400";
const MVT_CONTENT_TYPE = "application/vnd.mapbox-vector-tile";
const BIKE_ROUTES_ATTRIBUTION =
  "Official bike network data &copy; City of Boulder, City &amp; County of Broomfield, " +
  "Boulder County, DRCOG";
const ROAD_PAVEMENT_ATTRIBUTION =
  "Road pavement &amp; lane markings &copy; DRCOG Regional Planimetrics (2024), OpenStreetMap contributors";
const BASEMAP_ATTRIBUTION =
  '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors ' +
  '&copy; <a href="https://openmaptiles.org/">OpenMapTiles</a>';

const SECURITY_HEADERS = {
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
};

const TILESETS = {
  "bike-routes": {
    id: "bike-routes",
    r2Dir: "bike-routes",
    envVar: "ACTIVE_TILE_VERSION",
    versionPattern: /^br-[a-f0-9]{10}$/,
    name: "Colorado Bike Map Official Bike Routes",
    description:
      "Official Front Range multi-use paths, protected bike lanes, bike lanes, and designated bike routes",
    attribution: BIKE_ROUTES_ATTRIBUTION,
    defaultCenterZoom: 12,
  },
  "road-pavement": {
    id: "road-pavement",
    r2Dir: "road-pavement",
    envVar: "ACTIVE_PAVEMENT_TILE_VERSION",
    versionPattern: /^rp-[a-f0-9]{10}$/,
    name: "Colorado Bike Map Road Pavement & Markings",
    description:
      "DRCOG 2024 surveyed curb-to-curb road pavement, medians, and high-zoom road markings",
    attribution: ROAD_PAVEMENT_ATTRIBUTION,
    defaultCenterZoom: 15,
  },
  basemap: {
    id: "basemap",
    r2Dir: "basemap",
    envVar: "ACTIVE_BASEMAP_TILE_VERSION",
    versionPattern: /^bm-[a-f0-9]{10}$/,
    name: "Colorado Bike Map Basemap",
    description: "Self-hosted OpenMapTiles-compatible vector basemap for Colorado",
    attribution: BASEMAP_ATTRIBUTION,
    defaultCenterZoom: 11,
  },
};

const STYLE_PATH_RE = /^\/map-styles\/([a-z0-9_-]+)\.json$/;
const TILEJSON_PATH_RE = /^\/tiles\/([^/]+)\/(bike-routes|road-pavement|basemap)\/tilejson\.json$/;
const TILE_PBF_PATH_RE = /^\/tiles\/([^/]+)\/(bike-routes|road-pavement|basemap)\/(\d+)\/(\d+)\/(\d+)\.pbf$/;
const SHARE_TOKEN_RE = /^[A-Za-z0-9_-]{8,64}$/;
const LAT_LON_PAIR_RE = /^-?\d+(?:\.\d+)?,-?\d+(?:\.\d+)?$/;
const OG_BLOCK_RE = /<!--\s*OG_TAGS_START\s*-->[\s\S]*?<!--\s*OG_TAGS_END\s*-->/;

// In-isolate caches (bounded, per-version archive readers + short TTL active pointers).
const archiveCache = new Map();
const activePointerCache = new Map();

export function resetIsolateCaches() {
  archiveCache.clear();
  activePointerCache.clear();
}

function getDefaultCache() {
  try {
    return globalThis.caches?.default ?? null;
  } catch {
    return null;
  }
}

function normalizeEtagToken(token) {
  const cleaned = (token || "").trim();
  if (cleaned.startsWith("W/") || cleaned.startsWith("w/")) {
    return cleaned.slice(2).trim();
  }
  return cleaned;
}

export function etagMatches(headerValue, etag) {
  if (!headerValue || !etag) return false;
  const target = normalizeEtagToken(etag);
  for (const part of headerValue.split(",")) {
    const candidate = part.trim();
    if (candidate === "*" || normalizeEtagToken(candidate) === target) {
      return true;
    }
  }
  return false;
}

async function shortSha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("")
    .slice(0, 24);
}

export function resolvePublicOrigin(request, env) {
  const reqUrl = new URL(request.url);
  if (reqUrl.hostname === "bike.lockdev.com") {
    return "https://bike.lockdev.com";
  }
  const configured = (env?.PUBLIC_ORIGIN || "").trim().replace(/\/+$/, "");
  if (configured && reqUrl.hostname.endsWith(".workers.dev")) {
    return `${reqUrl.protocol}//${reqUrl.host}`;
  }
  return `${reqUrl.protocol}//${reqUrl.host}`;
}

export async function resolveActiveTileVersion(env, tilesetId = "bike-routes") {
  const cfg = TILESETS[tilesetId];
  if (!cfg) return null;
  const now = Date.now();
  const cached = activePointerCache.get(tilesetId);
  if (cached && now < cached.expiresAt) {
    return cached.version;
  }

  let version = (env?.[cfg.envVar] || "").trim() || null;
  if (version && !cfg.versionPattern.test(version)) {
    version = null;
  }
  if (env?.BIKE_TILES) {
    try {
      const pointerObj = await env.BIKE_TILES.get(`${cfg.r2Dir}/active.json`);
      if (pointerObj) {
        const parsed = await pointerObj.json();
        const candidate = (parsed?.version || "").trim();
        if (cfg.versionPattern.test(candidate)) {
          version = candidate;
        }
      }
    } catch {
      // Fall back to configured env var if active.json is unreadable.
    }
  }

  activePointerCache.set(tilesetId, {
    version,
    expiresAt: now + 30_000,
  });
  return version;
}

function getArchiveForVersion(env, version, tilesetId = "bike-routes") {
  const cfg = TILESETS[tilesetId];
  if (!cfg || !env?.BIKE_TILES || !cfg.versionPattern.test(version)) return null;
  const key = `${cfg.r2Dir}/${version}.pmtiles`;
  let archive = archiveCache.get(key);
  if (!archive) {
    if (archiveCache.size > 12) archiveCache.clear();
    archive = new R2PMTilesArchive(env.BIKE_TILES, key);
    archiveCache.set(key, archive);
  }
  return archive;
}

function jsonResponse(payload, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...SECURITY_HEADERS,
      ...extraHeaders,
    },
  });
}

async function handleMapStyle(request, env, ctx, theme) {
  const template = STYLE_TEMPLATES[theme];
  if (!template) {
    return jsonResponse({ error: "unknown_map_style", theme }, 404, {
      "X-Bike-Edge": "cloudflare-worker",
    });
  }

  const origin = resolvePublicOrigin(request, env);
  const activeVersion = (await resolveActiveTileVersion(env, "bike-routes")) || "unavailable";
  const activePavementVersion = (await resolveActiveTileVersion(env, "road-pavement")) || "unavailable";
  const activeBasemapVersion = await resolveActiveTileVersion(env, "basemap");
  const explicitBasemapUrl = (env?.BASEMAP_TILEJSON_URL || "").trim();
  const basemapUrl =
    explicitBasemapUrl ||
    (activeBasemapVersion
      ? `${origin}/tiles/${activeBasemapVersion}/basemap/tilejson.json?fmt=mvt`
      : DEFAULT_BASEMAP_TILEJSON_URL);
  const bikeRoutesTileJsonUrl = `${origin}/tiles/${activeVersion}/bike-routes/tilejson.json?fmt=mvt`;
  const roadPavementTileJsonUrl = `${origin}/tiles/${activePavementVersion}/road-pavement/tilejson.json?fmt=mvt`;

  const style = structuredClone(template);
  if (style.sources?.openmaptiles) {
    style.sources.openmaptiles.url = basemapUrl;
  }
  if (style.sources?.["bike-routes"]) {
    style.sources["bike-routes"].url = bikeRoutesTileJsonUrl;
  }
  if (style.sources?.["road-pavement"]) {
    style.sources["road-pavement"].url = roadPavementTileJsonUrl;
  }
  if (style.sprite === "{{SPRITE_URL}}") {
    style.sprite = `${origin}/map-sprites/cbm`;
  }

  const payload = JSON.stringify(style);
  const etag = `"${await shortSha256Hex(payload)}"`;
  const headers = {
    "Content-Type": "application/json; charset=utf-8",
    ETag: etag,
    "Cache-Control": STYLE_CACHE_CONTROL,
    Vary: "Host, Accept-Encoding",
    "X-Bike-Edge": "cloudflare-worker",
    "X-Bike-Tile-Version": activeVersion,
    "X-Road-Pavement-Tile-Version": activePavementVersion,
    "X-Basemap-Tile-Version": activeBasemapVersion || "external",
    ...SECURITY_HEADERS,
  };

  if (etagMatches(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, { status: 304, headers });
  }
  if (request.method === "HEAD") {
    return new Response(null, { status: 200, headers });
  }
  return new Response(payload, { status: 200, headers });
}

async function handleTileJson(request, env, ctx, version, tilesetId = "bike-routes") {
  const cfg = TILESETS[tilesetId];
  const archive = cfg ? getArchiveForVersion(env, version, tilesetId) : null;
  if (!archive) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const header = await archive.getHeader();
  if (!header) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const metadata = (await archive.getMetadata()) || {};
  const origin = resolvePublicOrigin(request, env);
  const defaultLayers =
    tilesetId === "basemap"
      ? []
      : tilesetId === "road-pavement"
        ? [
            {
              id: "road_pavement",
              description: "DRCOG 2024 surveyed road pavement and medians",
              minzoom: header.minZoom,
              maxzoom: header.maxZoom,
              fields: { pave_kind: "String" },
            },
            {
              id: "road_markings",
              description: "High-zoom lane markings, turn arrows, and intersection markings",
              minzoom: header.minZoom,
              maxzoom: header.maxZoom,
              fields: { mark_kind: "String" },
            },
          ]
        : [
            {
              id: "bike_routes",
              description: "Official Front Range bike network",
              minzoom: header.minZoom,
              maxzoom: header.maxZoom,
              fields: {
                route_category: "String",
                FACILITYTYPE: "String",
                name: "String",
              },
            },
          ];
  const vectorLayers = metadata.vector_layers || defaultLayers;

  const tilejson = {
    tilejson: "3.0.0",
    name: cfg.name,
    description: cfg.description,
    version,
    scheme: "xyz",
    tiles: [`${origin}/tiles/${version}/${cfg.id}/{z}/{x}/{y}.pbf?fmt=mvt`],
    minzoom: header.minZoom,
    maxzoom: header.maxZoom,
    bounds: [header.minLon, header.minLat, header.maxLon, header.maxLat],
    center: [header.centerLon, header.centerLat, Math.min(cfg.defaultCenterZoom, header.maxZoom)],
    attribution: cfg.attribution,
    vector_layers: vectorLayers,
  };

  const payload = JSON.stringify(tilejson);
  const etag = `"${await shortSha256Hex(payload)}"`;
  const headers = {
    "Content-Type": "application/json; charset=utf-8",
    ETag: etag,
    "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
    Vary: "Host, Accept-Encoding",
    "X-Bike-Edge": "cloudflare-r2",
    ...SECURITY_HEADERS,
  };

  if (etagMatches(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, { status: 304, headers });
  }
  if (request.method === "HEAD") {
    return new Response(null, { status: 200, headers });
  }
  return new Response(payload, { status: 200, headers });
}

async function handleVectorTile(request, env, ctx, version, tilesetId, zStr, xStr, yStr) {
  const z = Number.parseInt(zStr, 10);
  const x = Number.parseInt(xStr, 10);
  const y = Number.parseInt(yStr, 10);

  if (z < 0 || z > 22) {
    return jsonResponse({ error: "invalid_tile_coordinates" }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }
  const dim = 1 << z;
  if (x < 0 || y < 0 || x >= dim || y >= dim) {
    return jsonResponse({ error: "invalid_tile_coordinates" }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const archive = getArchiveForVersion(env, version, tilesetId);
  if (!archive) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const etag = `"${version}-${z}-${x}-${y}"`;
  const baseHeaders = {
    ETag: etag,
    "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
    "X-Bike-Edge": "cloudflare-r2",
    ...SECURITY_HEADERS,
  };

  if (etagMatches(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, { status: 304, headers: baseHeaders });
  }

  const cache = getDefaultCache();
  const cacheKey = request.method === "GET" ? new Request(request.url, { method: "GET" }) : null;
  if (cache && cacheKey) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      return cached;
    }
  }

  const header = await archive.getHeader();
  if (!header) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  // Serve uncompressed MVT bytes and let Cloudflare Edge negotiate wire compression
  // (gzip/br) automatically. Returning pre-gzipped bytes with manual Content-Encoding
  // in Workers without encodeBody:"manual" causes workerd/CDN to strip Content-Encoding
  // while leaving gzip bytes in the body, breaking MapLibre protobuf decoding.
  const tileBytes = await archive.getTileUncompressed(z, x, y);
  let resp;
  if (!tileBytes) {
    resp = new Response(null, { status: 204, headers: baseHeaders });
  } else if (request.method === "HEAD") {
    resp = new Response(null, {
      status: 200,
      headers: {
        ...baseHeaders,
        "Content-Type": MVT_CONTENT_TYPE,
        "Content-Length": String(tileBytes.byteLength),
      },
    });
  } else {
    resp = new Response(tileBytes, {
      status: 200,
      headers: {
        ...baseHeaders,
        "Content-Type": MVT_CONTENT_TYPE,
      },
    });
  }

  if (cache && cacheKey && (resp.status === 200 || resp.status === 204)) {
    const putPromise = cache.put(cacheKey, resp.clone());
    if (ctx?.waitUntil) {
      ctx.waitUntil(putPromise);
    } else {
      await putPromise;
    }
  }
  return resp;
}

function escapeHtmlAttr(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function buildSharedRouteOgTags({ title, description, imageUrl, canonicalUrl }) {
  const safeTitle = escapeHtmlAttr(title);
  const safeDesc = escapeHtmlAttr(description);
  const safeImg = escapeHtmlAttr(imageUrl);
  const safeUrl = escapeHtmlAttr(canonicalUrl);
  return [
    "<!-- OG_TAGS_START -->",
    `    <meta property="og:type" content="website">`,
    `    <meta property="og:site_name" content="Colorado Bike Map">`,
    `    <meta property="og:title" content="${safeTitle}">`,
    `    <meta property="og:description" content="${safeDesc}">`,
    `    <meta property="og:url" content="${safeUrl}">`,
    `    <meta property="og:image" content="${safeImg}">`,
    `    <meta property="og:image:type" content="image/png">`,
    `    <meta property="og:image:width" content="1200">`,
    `    <meta property="og:image:height" content="630">`,
    `    <meta name="twitter:card" content="summary_large_image">`,
    `    <meta name="twitter:title" content="${safeTitle}">`,
    `    <meta name="twitter:description" content="${safeDesc}">`,
    `    <meta name="twitter:image" content="${safeImg}">`,
    "    <!-- OG_TAGS_END -->",
  ].join("\n");
}

function injectOpenGraphTags(html, ogMeta) {
  const ogBlock = buildSharedRouteOgTags(ogMeta);
  const safeTitle = escapeHtmlAttr(ogMeta.title);
  let updated = html.replace(/<title>[\s\S]*?<\/title>/i, () => `<title>${safeTitle}</title>`);
  if (OG_BLOCK_RE.test(updated)) {
    return updated.replace(OG_BLOCK_RE, () => ogBlock);
  }
  if (updated.includes("</head>")) {
    return updated.replace("</head>", () => `    ${ogBlock}\n</head>`);
  }
  return `${ogBlock}\n${updated}`;
}

async function resolveSharedRouteOgMeta(request, env, url) {
  const origin = resolvePublicOrigin(request, env);
  const shareToken = (url.searchParams.get("share") || "").trim();

  if (shareToken && SHARE_TOKEN_RE.test(shareToken)) {
    const encodedToken = encodeURIComponent(shareToken);
    const imageUrl = `${origin}/api/shared-routes/${encodedToken}/preview.png`;
    const canonicalUrl = `${origin}/?share=${encodedToken}`;
    let title = "Shared Bike Route — Colorado Bike Map";
    let description = "View this low-stress bike route on Colorado Bike Map.";

    try {
      const fetcher = typeof env?.SHARED_ROUTE_FETCHER === "function" ? env.SHARED_ROUTE_FETCHER : fetch;
      const metaReq = new Request(`${origin}/api/shared-routes/${encodedToken}`, {
        method: "GET",
        headers: { Accept: "application/json" },
        signal: typeof AbortSignal?.timeout === "function" ? AbortSignal.timeout(2500) : undefined,
      });
      const metaResp = await fetcher(metaReq);
      if (metaResp && metaResp.ok) {
        const route = await metaResp.json();
        const routeName = String(route?.name || "Shared Bike Route").trim() || "Shared Bike Route";
        const meters = Number(route?.total_length_meters);
        const milesText = Number.isFinite(meters) && meters > 0 ? `${(meters / 1609.34).toFixed(1)} mi` : "";
        const elevMeters = Number(route?.elevation_gain_meters);
        const elevText = Number.isFinite(elevMeters) && elevMeters > 1 ? `↑ ${Math.round(elevMeters * 3.28084)} ft` : "";
        const startLabel = String(route?.start_point_name || "").trim();
        const endLabel = String(route?.end_point_name || "").trim();

        title = milesText
          ? `${routeName} · ${milesText} — Colorado Bike Map`
          : `${routeName} — Colorado Bike Map`;

        const parts = [];
        if (startLabel && endLabel) {
          parts.push(`${startLabel} → ${endLabel}`);
        }
        if (milesText) parts.push(milesText);
        if (elevText) parts.push(elevText);
        description = parts.length > 0
          ? `${parts.join(" · ")} — View on Colorado Bike Map`
          : "View this low-stress bike route on Colorado Bike Map.";
      }
    } catch {
      // Fall back cleanly to generic title/description while still serving the preview PNG URL
    }

    return { title, description, imageUrl, canonicalUrl };
  }

  const startParam = (url.searchParams.get("start") || "").trim();
  const endParam = (url.searchParams.get("end") || "").trim();
  if (LAT_LON_PAIR_RE.test(startParam) && LAT_LON_PAIR_RE.test(endParam)) {
    const routeName = String(url.searchParams.get("name") || "").trim().slice(0, 160);
    const startLabel = String(url.searchParams.get("sn") || "").trim().slice(0, 200);
    const endLabel = String(url.searchParams.get("en") || "").trim().slice(0, 200);
    const wpParam = String(url.searchParams.get("wp") || "").trim();
    const regionParam = String(url.searchParams.get("region") || "").trim().slice(0, 64);
    const weightsParam = String(url.searchParams.get("w") || "").trim().slice(0, 400);

    const previewParams = new URLSearchParams({ start: startParam, end: endParam });
    if (routeName) previewParams.set("name", routeName);
    if (startLabel) previewParams.set("sn", startLabel);
    if (endLabel) previewParams.set("en", endLabel);
    if (wpParam) previewParams.set("wp", wpParam);
    if (regionParam) previewParams.set("region", regionParam);
    if (weightsParam) previewParams.set("w", weightsParam);

    const displayName = routeName || (startLabel && endLabel ? `${startLabel} to ${endLabel}` : (endLabel || "Shared Bike Route"));
    const title = `${displayName} — Colorado Bike Map`;
    const description = startLabel && endLabel
      ? `${startLabel} → ${endLabel} — View this low-stress bike route on Colorado Bike Map.`
      : "View this low-stress bike route on Colorado Bike Map.";

    return {
      title,
      description,
      imageUrl: `${origin}/api/route-preview.png?${previewParams.toString()}`,
      canonicalUrl: `${origin}/?${previewParams.toString()}`,
    };
  }

  return null;
}

async function handleRootWithSharedPreview(request, env, url) {
  const ogMeta = await resolveSharedRouteOgMeta(request, env, url);
  const assetReq = new Request(new URL("/", url.origin), {
    method: "GET",
    headers: request.headers,
  });
  const assetResp = await env.ASSETS.fetch(assetReq);

  if (!ogMeta || !assetResp.ok) {
    const fallbackResp = new Response(request.method === "HEAD" ? null : assetResp.body, assetResp);
    for (const [k, v] of Object.entries(SECURITY_HEADERS)) {
      fallbackResp.headers.set(k, v);
    }
    fallbackResp.headers.set("X-Bike-Edge", "cloudflare-assets");
    return fallbackResp;
  }

  const html = await assetResp.text();
  const renderedHtml = injectOpenGraphTags(html, ogMeta);
  const headers = new Headers(assetResp.headers);
  headers.delete("Content-Length");
  headers.delete("ETag");
  headers.set("Content-Type", "text/html; charset=utf-8");
  headers.set("Cache-Control", "public, max-age=0, must-revalidate");
  for (const [k, v] of Object.entries(SECURITY_HEADERS)) {
    headers.set(k, v);
  }
  headers.set("X-Bike-Edge", "cloudflare-shared-og");

  return new Response(request.method === "HEAD" ? null : renderedHtml, {
    status: 200,
    headers,
  });
}

async function handleEdgeHealth(request, env) {
  const activeVersion = await resolveActiveTileVersion(env, "bike-routes");
  const activePavementVersion = await resolveActiveTileVersion(env, "road-pavement");
  const activeBasemapVersion = await resolveActiveTileVersion(env, "basemap");
  let r2Available = false;
  let minZoom = null;
  let maxZoom = null;
  let pavementR2Available = false;
  let basemapR2Available = false;
  let basemapMinZoom = null;
  let basemapMaxZoom = null;

  if (activeVersion && env?.BIKE_TILES) {
    const archive = getArchiveForVersion(env, activeVersion, "bike-routes");
    const header = archive ? await archive.getHeader() : null;
    if (header) {
      r2Available = true;
      minZoom = header.minZoom;
      maxZoom = header.maxZoom;
    }
  }

  if (activePavementVersion && env?.BIKE_TILES) {
    const paveArchive = getArchiveForVersion(env, activePavementVersion, "road-pavement");
    const paveHeader = paveArchive ? await paveArchive.getHeader() : null;
    if (paveHeader) {
      pavementR2Available = true;
    }
  }

  if (activeBasemapVersion && env?.BIKE_TILES) {
    const basemapArchive = getArchiveForVersion(env, activeBasemapVersion, "basemap");
    const basemapHeader = basemapArchive ? await basemapArchive.getHeader() : null;
    if (basemapHeader) {
      basemapR2Available = true;
      basemapMinZoom = basemapHeader.minZoom;
      basemapMaxZoom = basemapHeader.maxZoom;
    }
  }

  const healthy =
    r2Available &&
    (!activePavementVersion || pavementR2Available) &&
    (!activeBasemapVersion || basemapR2Available);
  const status = healthy ? 200 : 503;
  return jsonResponse(
    {
      status: healthy ? "ok" : "degraded",
      edge: "cloudflare-worker",
      active_version: activeVersion,
      r2_available: r2Available,
      active_pavement_version: activePavementVersion,
      pavement_r2_available: pavementR2Available,
      active_basemap_version: activeBasemapVersion,
      basemap_r2_available: basemapR2Available,
      basemap_min_zoom: basemapMinZoom,
      basemap_max_zoom: basemapMaxZoom,
      min_zoom: minZoom,
      max_zoom: maxZoom,
      styles: Object.keys(STYLE_TEMPLATES),
    },
    status,
    {
      "Cache-Control": "no-store",
      "X-Bike-Edge": "cloudflare-worker",
    },
  );
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    // Defense-in-depth: never expose internal metrics/analytics or PocketBase admin.
    if (path.startsWith("/internal/") || path === "/internal" || path.startsWith("/pb/_")) {
      return new Response("Not Found", {
        status: 404,
        headers: { ...SECURITY_HEADERS, "X-Bike-Edge": "cloudflare-worker" },
      });
    }

    // Dynamic API, PocketBase auth/settings, and first-party Umami proxy stay on origin.
    // Normally bypassed completely via Cloudflare disabled Worker routes.
    if (path.startsWith("/api/") || path.startsWith("/pb/") || path.startsWith("/a/")) {
      return fetch(request);
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return jsonResponse({ error: "method_not_allowed" }, 405, {
        Allow: "GET, HEAD",
        "X-Bike-Edge": "cloudflare-worker",
      });
    }

    if (path === "/edge-health") {
      return handleEdgeHealth(request, env);
    }

    const styleMatch = path.match(STYLE_PATH_RE);
    if (styleMatch) {
      return handleMapStyle(request, env, ctx, styleMatch[1]);
    }

    const tileJsonMatch = path.match(TILEJSON_PATH_RE);
    if (tileJsonMatch) {
      return handleTileJson(request, env, ctx, tileJsonMatch[1], tileJsonMatch[2]);
    }

    const tilePbfMatch = path.match(TILE_PBF_PATH_RE);
    if (tilePbfMatch) {
      return handleVectorTile(
        request,
        env,
        ctx,
        tilePbfMatch[1],
        tilePbfMatch[2],
        tilePbfMatch[3],
        tilePbfMatch[4],
        tilePbfMatch[5],
      );
    }

    if (env?.ASSETS) {
      if ((path === "/" || path === "/index.html") && (url.searchParams.has("share") || (url.searchParams.has("start") && url.searchParams.has("end")))) {
        return handleRootWithSharedPreview(request, env, url);
      }
      const assetResp = await env.ASSETS.fetch(request);
      const out = new Response(assetResp.body, assetResp);
      for (const [k, v] of Object.entries(SECURITY_HEADERS)) {
        out.headers.set(k, v);
      }
      out.headers.set("X-Bike-Edge", "cloudflare-assets");
      return out;
    }

    return new Response("Not Found", { status: 404, headers: SECURITY_HEADERS });
  },
};
