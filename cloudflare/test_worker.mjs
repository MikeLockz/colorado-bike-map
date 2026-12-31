import test from "node:test";
import assert from "node:assert/strict";
import { gzipSync } from "node:zlib";

import worker, { resetIsolateCaches, etagMatches } from "./src/index.js";
import {
  PMTILES_HEADER_SIZE,
  COMPRESSION_GZIP,
  TILE_TYPE_MVT,
  zxyToTileId,
  parseHeader,
  decodeDirectory,
} from "./src/pmtiles.js";

function encodeVarint(val) {
  let n = BigInt(val);
  const out = [];
  while (true) {
    let byte = Number(n & 0x7fn);
    n >>= 7n;
    if (n > 0n) {
      out.push(byte | 0x80);
    } else {
      out.push(byte);
      break;
    }
  }
  return out;
}

/**
 * Build a minimal valid PMTiles v3 binary archive with a single gzipped MVT tile at (12, 850, 1551).
 */
function buildSyntheticPMTiles() {
  const tileId = zxyToTileId(12, 850, 1551);
  const tilePayload = gzipSync(Buffer.from("synthetic-mvt-boulder-tile"));

  const dirBytes = Uint8Array.from([
    ...encodeVarint(1), // numEntries = 1
    ...encodeVarint(tileId), // delta tileId
    ...encodeVarint(1), // runLength = 1
    ...encodeVarint(tilePayload.length), // length
    ...encodeVarint(1), // rawOffset = offset + 1 (offset = 0)
  ]);
  const rootDirGz = gzipSync(dirBytes);

  const metadata = {
    vector_layers: [
      {
        id: "bike_routes",
        minzoom: 8,
        maxzoom: 14,
        fields: { route_category: "String", FACILITYTYPE: "String", name: "String" },
      },
    ],
  };
  const metaGz = gzipSync(Buffer.from(JSON.stringify(metadata)));

  const rootDirOffset = PMTILES_HEADER_SIZE;
  const jsonMetadataOffset = rootDirOffset + rootDirGz.length;
  const leafDirsOffset = jsonMetadataOffset + metaGz.length;
  const tileDataOffset = leafDirsOffset;

  const header = Buffer.alloc(PMTILES_HEADER_SIZE);
  header.write("PMTiles", 0, "ascii");
  header[7] = 3;
  header.writeBigUInt64LE(BigInt(rootDirOffset), 8);
  header.writeBigUInt64LE(BigInt(rootDirGz.length), 16);
  header.writeBigUInt64LE(BigInt(jsonMetadataOffset), 24);
  header.writeBigUInt64LE(BigInt(metaGz.length), 32);
  header.writeBigUInt64LE(BigInt(leafDirsOffset), 40);
  header.writeBigUInt64LE(0n, 48);
  header.writeBigUInt64LE(BigInt(tileDataOffset), 56);
  header.writeBigUInt64LE(BigInt(tilePayload.length), 64);
  header.writeBigUInt64LE(1n, 72);
  header.writeBigUInt64LE(1n, 80);
  header.writeBigUInt64LE(1n, 88);
  header[96] = 1; // clustered
  header[97] = COMPRESSION_GZIP;
  header[98] = COMPRESSION_GZIP;
  header[99] = TILE_TYPE_MVT;
  header[100] = 8; // minZoom
  header[101] = 14; // maxZoom
  header.writeInt32LE(Math.round(-105.3 * 1e7), 102);
  header.writeInt32LE(Math.round(39.85 * 1e7), 106);
  header.writeInt32LE(Math.round(-104.98 * 1e7), 110);
  header.writeInt32LE(Math.round(40.105 * 1e7), 114);
  header[118] = 11;
  header.writeInt32LE(Math.round(-105.14 * 1e7), 119);
  header.writeInt32LE(Math.round(39.98 * 1e7), 123);

  return {
    bytes: new Uint8Array(Buffer.concat([header, rootDirGz, metaGz, tilePayload])),
    tilePayload: new Uint8Array(tilePayload),
  };
}

function createMockR2(initialObjects = {}) {
  const store = new Map(Object.entries(initialObjects));
  let rangeReads = 0;
  return {
    get rangeReads() {
      return rangeReads;
    },
    async get(key, options) {
      const data = store.get(key);
      if (!data) return null;
      let slice = data;
      if (options?.range) {
        rangeReads += 1;
        const start = options.range.offset ?? 0;
        const end =
          options.range.length !== undefined ? start + options.range.length : data.byteLength;
        slice = data.subarray(start, Math.min(end, data.byteLength));
      }
      return {
        async arrayBuffer() {
          return slice.buffer.slice(slice.byteOffset, slice.byteOffset + slice.byteLength);
        },
        async json() {
          return JSON.parse(new TextDecoder().decode(slice));
        },
      };
    },
  };
}

test("zxyToTileId matches PMTiles v3 Hilbert curve values", () => {
  assert.equal(zxyToTileId(0, 0, 0), 0n);
  assert.equal(zxyToTileId(1, 0, 0), 1n);
  assert.equal(zxyToTileId(1, 0, 1), 2n);
  assert.equal(zxyToTileId(1, 1, 1), 3n);
  assert.equal(zxyToTileId(1, 1, 0), 4n);
  // High zoom > 15 verifies BigInt avoids 32-bit shift overflow
  assert.ok(zxyToTileId(18, 54400, 99264) > 0n);
  assert.throws(() => zxyToTileId(1, 2, 0));
});

test("synthetic PMTiles v3 header and directory decode cleanly", () => {
  const { bytes } = buildSyntheticPMTiles();
  const header = parseHeader(bytes.subarray(0, PMTILES_HEADER_SIZE));
  assert.equal(header.specVersion, 3);
  assert.equal(header.minZoom, 8);
  assert.equal(header.maxZoom, 14);
  assert.equal(header.tileType, TILE_TYPE_MVT);
  assert.equal(decodeDirectory(new Uint8Array(0)).length, 0);
});

test("etagMatches handles weak ETags and wildcards", () => {
  assert.equal(etagMatches('W/"abc"', '"abc"'), true);
  assert.equal(etagMatches("*", '"abc"'), true);
  assert.equal(etagMatches('"other"', '"abc"'), false);
});

test("map styles, tilejson, vector tiles, health, and fail-closed paths", async () => {
  resetIsolateCaches();
  const version = "br-9a4756e9e3";
  const { bytes, tilePayload } = buildSyntheticPMTiles();
  const r2 = createMockR2({
    [`bike-routes/${version}.pmtiles`]: bytes,
    "bike-routes/active.json": new TextEncoder().encode(JSON.stringify({ version })),
  });
  const env = {
    BIKE_TILES: r2,
    ACTIVE_TILE_VERSION: version,
    BASEMAP_TILEJSON_URL: "https://tiles.openfreemap.org/planet",
    PUBLIC_ORIGIN: "https://bike.lockdev.com",
    ASSETS: {
      async fetch(req) {
        return new Response("<html>ok</html>", {
          status: 200,
          headers: { "Content-Type": "text/html" },
        });
      },
    },
  };

  // 1. Canonical dark & daylight styles
  for (const theme of ["dark", "daylight"]) {
    const resp = await worker.fetch(new Request(`https://bike.lockdev.com/map-styles/${theme}.json`), env);
    assert.equal(resp.status, 200);
    assert.equal(resp.headers.get("X-Bike-Edge"), "cloudflare-worker");
    assert.ok((resp.headers.get("Cache-Control") || "").includes("stale-while-revalidate"));
    const style = await resp.json();
    assert.equal(style.version, 8);
    assert.equal(
      style.sources["bike-routes"].url,
      `https://bike.lockdev.com/tiles/${version}/bike-routes/tilejson.json?fmt=mvt`,
    );
    assert.equal(style.sources.openmaptiles.url, "https://tiles.openfreemap.org/planet");
    assert.equal(style.sprite, "https://bike.lockdev.com/map-sprites/cbm");

    // 304 ETag check
    const etag = resp.headers.get("ETag");
    const resp304 = await worker.fetch(
      new Request(`https://bike.lockdev.com/map-styles/${theme}.json`, {
        headers: { "If-None-Match": etag },
      }),
      env,
    );
    assert.equal(resp304.status, 304);
  }

  // Unknown style -> 404
  const badStyle = await worker.fetch(new Request("https://bike.lockdev.com/map-styles/neon.json"), env);
  assert.equal(badStyle.status, 404);

  // 2. TileJSON
  const tjResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/tilejson.json`),
    env,
  );
  assert.equal(tjResp.status, 200);
  assert.ok((tjResp.headers.get("Cache-Control") || "").includes("immutable"));
  const tj = await tjResp.json();
  assert.equal(tj.tilejson, "3.0.0");
  assert.equal(tj.tiles[0], `https://bike.lockdev.com/tiles/${version}/bike-routes/{z}/{x}/{y}.pbf?fmt=mvt`);

  // Unknown tile version -> 404
  const badVer = await worker.fetch(
    new Request("https://bike.lockdev.com/tiles/br-0000000000/bike-routes/tilejson.json"),
    env,
  );
  assert.equal(badVer.status, 404);

  // 3. Vector tile hit (200 uncompressed MVT so Cloudflare Edge handles wire compression cleanly)
  const tileResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/12/850/1551.pbf?fmt=mvt`),
    env,
  );
  assert.equal(tileResp.status, 200);
  assert.equal(tileResp.headers.get("Content-Type"), "application/vnd.mapbox-vector-tile");
  assert.equal(tileResp.headers.get("Content-Encoding"), null);
  assert.ok((tileResp.headers.get("Cache-Control") || "").includes("immutable"));
  const decodedTile = new Uint8Array(await tileResp.arrayBuffer());
  assert.notEqual(decodedTile[0], 0x1f);
  assert.equal(new TextDecoder().decode(decodedTile), "synthetic-mvt-boulder-tile");

  // Vector tile 304 ETag match
  const tile304 = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/12/850/1551.pbf`, {
      headers: { "If-None-Match": tileResp.headers.get("ETag") },
    }),
    env,
  );
  assert.equal(tile304.status, 304);

  // Empty tile -> 204
  const emptyResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/12/0/0.pbf`),
    env,
  );
  assert.equal(emptyResp.status, 204);

  // Out-of-bounds tile -> 404
  const oobResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/1/99/0.pbf`),
    env,
  );
  assert.equal(oobResp.status, 404);

  // 4. Edge health endpoint
  const healthResp = await worker.fetch(new Request("https://bike.lockdev.com/edge-health"), env);
  assert.equal(healthResp.status, 200);
  const health = await healthResp.json();
  assert.equal(health.status, "ok");
  assert.equal(health.active_version, version);
  assert.equal(health.r2_available, true);

  // 5. Fail-closed internal & PocketBase admin paths
  for (const blocked of ["/internal/metrics", "/internal/analytics-summary", "/pb/_/"]) {
    const r = await worker.fetch(new Request(`https://bike.lockdev.com${blocked}`), env);
    assert.equal(r.status, 404, `Expected 404 for ${blocked}`);
  }

  // 6. Static asset fallback adds security headers
  const rootResp = await worker.fetch(new Request("https://bike.lockdev.com/"), env);
  assert.equal(rootResp.status, 200);
  assert.equal(rootResp.headers.get("X-Content-Type-Options"), "nosniff");
  assert.equal(rootResp.headers.get("X-Bike-Edge"), "cloudflare-assets");
});

test("split road-pavement PMTiles source, TileJSON, tiles, and edge-health", async () => {
  resetIsolateCaches();
  const bikeVer = "br-9a4756e9e3";
  const paveVer = "rp-123456789a";
  const { bytes: bikeBytes } = buildSyntheticPMTiles();
  const { bytes: paveBytes } = buildSyntheticPMTiles();
  const r2 = createMockR2({
    [`bike-routes/${bikeVer}.pmtiles`]: bikeBytes,
    "bike-routes/active.json": new TextEncoder().encode(JSON.stringify({ version: bikeVer })),
    [`road-pavement/${paveVer}.pmtiles`]: paveBytes,
    "road-pavement/active.json": new TextEncoder().encode(JSON.stringify({ version: paveVer })),
  });
  const env = {
    BIKE_TILES: r2,
    ACTIVE_TILE_VERSION: bikeVer,
    ACTIVE_PAVEMENT_TILE_VERSION: paveVer,
    BASEMAP_TILEJSON_URL: "https://tiles.openfreemap.org/planet",
    PUBLIC_ORIGIN: "https://bike.lockdev.com",
  };

  const styleResp = await worker.fetch(new Request("https://bike.lockdev.com/map-styles/dark.json"), env);
  assert.equal(styleResp.status, 200);
  assert.equal(styleResp.headers.get("X-Bike-Tile-Version"), bikeVer);
  assert.equal(styleResp.headers.get("X-Road-Pavement-Tile-Version"), paveVer);
  const style = await styleResp.json();
  assert.equal(
    style.sources["road-pavement"].url,
    `https://bike.lockdev.com/tiles/${paveVer}/road-pavement/tilejson.json?fmt=mvt`,
  );

  const tjResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${paveVer}/road-pavement/tilejson.json`),
    env,
  );
  assert.equal(tjResp.status, 200);
  const tj = await tjResp.json();
  assert.equal(tj.version, paveVer);
  assert.equal(tj.tiles[0], `https://bike.lockdev.com/tiles/${paveVer}/road-pavement/{z}/{x}/{y}.pbf?fmt=mvt`);

  const tileResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${paveVer}/road-pavement/12/850/1551.pbf?fmt=mvt`),
    env,
  );
  assert.equal(tileResp.status, 200);
  assert.equal(tileResp.headers.get("Content-Encoding"), null);
  assert.equal(new TextDecoder().decode(new Uint8Array(await tileResp.arrayBuffer())), "synthetic-mvt-boulder-tile");

  const healthResp = await worker.fetch(new Request("https://bike.lockdev.com/edge-health"), env);
  assert.equal(healthResp.status, 200);
  const health = await healthResp.json();
  assert.equal(health.status, "ok");
  assert.equal(health.active_version, bikeVer);
  assert.equal(health.active_pavement_version, paveVer);
  assert.equal(health.pavement_r2_available, true);
});

test("self-hosted Colorado basemap PMTiles source, TileJSON, tiles, override, and edge-health", async () => {
  resetIsolateCaches();
  const bikeVer = "br-9a4756e9e3";
  const basemapVer = "bm-abcdef1234";
  const { bytes: bikeBytes } = buildSyntheticPMTiles();
  const { bytes: basemapBytes } = buildSyntheticPMTiles();
  const r2 = createMockR2({
    [`bike-routes/${bikeVer}.pmtiles`]: bikeBytes,
    "bike-routes/active.json": new TextEncoder().encode(JSON.stringify({ version: bikeVer })),
    [`basemap/${basemapVer}.pmtiles`]: basemapBytes,
    "basemap/active.json": new TextEncoder().encode(JSON.stringify({ version: basemapVer })),
  });
  const env = {
    BIKE_TILES: r2,
    ACTIVE_TILE_VERSION: bikeVer,
    ACTIVE_BASEMAP_TILE_VERSION: basemapVer,
    PUBLIC_ORIGIN: "https://bike.lockdev.com",
  };

  // Style points openmaptiles at self-hosted basemap when BASEMAP_TILEJSON_URL override is absent
  const styleResp = await worker.fetch(new Request("https://bike.lockdev.com/map-styles/dark.json"), env);
  assert.equal(styleResp.status, 200);
  assert.equal(styleResp.headers.get("X-Basemap-Tile-Version"), basemapVer);
  const style = await styleResp.json();
  assert.equal(
    style.sources.openmaptiles.url,
    `https://bike.lockdev.com/tiles/${basemapVer}/basemap/tilejson.json?fmt=mvt`,
  );

  // Explicit BASEMAP_TILEJSON_URL env var overrides self-hosted basemap
  const overrideResp = await worker.fetch(
    new Request("https://bike.lockdev.com/map-styles/daylight.json"),
    { ...env, BASEMAP_TILEJSON_URL: "https://tiles.openfreemap.org/planet" },
  );
  assert.equal(overrideResp.status, 200);
  const overrideStyle = await overrideResp.json();
  assert.equal(overrideStyle.sources.openmaptiles.url, "https://tiles.openfreemap.org/planet");

  // Basemap TileJSON & uncompressed MVT tile
  const tjResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${basemapVer}/basemap/tilejson.json?fmt=mvt`),
    env,
  );
  assert.equal(tjResp.status, 200);
  assert.ok((tjResp.headers.get("Cache-Control") || "").includes("immutable"));
  const tj = await tjResp.json();
  assert.equal(tj.version, basemapVer);
  assert.equal(tj.tiles[0], `https://bike.lockdev.com/tiles/${basemapVer}/basemap/{z}/{x}/{y}.pbf?fmt=mvt`);

  const tileResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${basemapVer}/basemap/12/850/1551.pbf?fmt=mvt`),
    env,
  );
  assert.equal(tileResp.status, 200);
  assert.equal(tileResp.headers.get("Content-Type"), "application/vnd.mapbox-vector-tile");
  assert.equal(tileResp.headers.get("Content-Encoding"), null);
  assert.equal(new TextDecoder().decode(new Uint8Array(await tileResp.arrayBuffer())), "synthetic-mvt-boulder-tile");

  // Edge health reports basemap availability
  const healthResp = await worker.fetch(new Request("https://bike.lockdev.com/edge-health"), env);
  assert.equal(healthResp.status, 200);
  const health = await healthResp.json();
  assert.equal(health.status, "ok");
  assert.equal(health.active_basemap_version, basemapVer);
  assert.equal(health.basemap_r2_available, true);
  assert.equal(health.basemap_min_zoom, 8);
  assert.equal(health.basemap_max_zoom, 14);
});

test("shared route URLs inject Open Graph and iMessage image preview meta tags", async () => {
  const sampleHtml = [
    "<!DOCTYPE html>",
    "<html><head>",
    "<title>Colorado Bike Map</title>",
    "<!-- OG_TAGS_START -->",
    '<meta property="og:title" content="Colorado Bike Map">',
    "<!-- OG_TAGS_END -->",
    "</head><body>ok</body></html>",
  ].join("\n");

  const env = {
    PUBLIC_ORIGIN: "https://bike.lockdev.com",
    ASSETS: {
      async fetch() {
        return new Response(sampleHtml, {
          status: 200,
          headers: { "Content-Type": "text/html; charset=utf-8" },
        });
      },
    },
    async SHARED_ROUTE_FETCHER(req) {
      assert.equal(req.url, "https://bike.lockdev.com/api/shared-routes/AbCdEf123456");
      return new Response(
        JSON.stringify({
          share_token: "AbCdEf123456",
          name: 'Creek "Morning" Ride',
          start_point_name: "Home",
          end_point_name: "Valmont Bike Park",
          total_length_meters: 6759.2,
          elevation_gain_meters: 44.2,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    },
  };

  // Token-based shared link
  const tokenResp = await worker.fetch(new Request("https://bike.lockdev.com/?share=AbCdEf123456"), env);
  assert.equal(tokenResp.status, 200);
  assert.equal(tokenResp.headers.get("X-Bike-Edge"), "cloudflare-shared-og");
  assert.equal(tokenResp.headers.get("Cache-Control"), "public, max-age=0, must-revalidate");
  const tokenHtml = await tokenResp.text();
  assert.ok(tokenHtml.includes('property="og:image" content="https://bike.lockdev.com/api/shared-routes/AbCdEf123456/preview.png"'));
  assert.ok(tokenHtml.includes('name="twitter:card" content="summary_large_image"'));
  assert.ok(tokenHtml.includes("Creek &quot;Morning&quot; Ride · 4.2 mi — Colorado Bike Map"));
  assert.ok(tokenHtml.includes("Home → Valmont Bike Park · 4.2 mi · ↑ 145 ft"));

  // Stateless fallback link (including $& in route name to verify safe replacement)
  const statelessResp = await worker.fetch(
    new Request("https://bike.lockdev.com/?start=40.015,-105.270&end=40.030,-105.234&name=Quick+%24%26+Ride&sn=Pearl+St&en=Valmont"),
    env,
  );
  assert.equal(statelessResp.status, 200);
  assert.equal(statelessResp.headers.get("X-Bike-Edge"), "cloudflare-shared-og");
  const statelessHtml = await statelessResp.text();
  assert.ok(statelessHtml.includes("https://bike.lockdev.com/api/route-preview.png?start=40.015%2C-105.270&amp;end=40.030%2C-105.234"));
  assert.ok(statelessHtml.includes("<title>Quick $&amp; Ride — Colorado Bike Map</title>"));
  assert.ok(!statelessHtml.includes("<title>Quick <title>"));
});
