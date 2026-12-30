// Service Worker for Colorado Bike Map vector tiles & canonical map styles.
// - Cache-first for immutable /tiles/ (content-hashed PMTiles vector tiles & TileJSON)
// - Stale-while-revalidate for /map-styles/
// - Opportunistic browsing cache for OpenFreeMap vector tiles, fonts, and sprites
//   (no automated bulk prefetching)

const TILES_CACHE = "cbm-tiles-v1";
const STYLES_CACHE = "cbm-styles-v3";
const BASEMAP_CACHE = "cbm-basemap-v1";
const VALID_CACHES = new Set([TILES_CACHE, STYLES_CACHE, BASEMAP_CACHE]);
const MAX_BASEMAP_ENTRIES = 600;

self.addEventListener("install", (event) => {
    event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        caches
            .keys()
            .then((keys) =>
                Promise.all(
                    keys
                        .filter((key) => !VALID_CACHES.has(key))
                        .map((key) => caches.delete(key))
                )
            )
            .then(() => self.clients.claim())
    );
});

async function trimCache(cacheName, maxEntries) {
    try {
        const cache = await caches.open(cacheName);
        const keys = await cache.keys();
        if (keys.length <= maxEntries) return;
        const removeCount = keys.length - maxEntries;
        for (let i = 0; i < removeCount; i++) {
            await cache.delete(keys[i]);
        }
    } catch (_) {
        // Ignore cache trimming errors
    }
}

async function cacheFirstImmutable(request, cacheName) {
    const cache = await caches.open(cacheName);
    const cached = await cache.match(request);
    if (cached) return cached;

    const response = await fetch(request);
    if (response && (response.status === 200 || response.status === 204)) {
        try {
            await cache.put(request, response.clone());
        } catch (_) {
            // Quota or opaque response errors should never fail tile serving
        }
    }
    return response;
}

async function networkFirst(request, cacheName, timeoutMs = 4000) {
    const cache = await caches.open(cacheName);
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
    try {
        const fetchOpts = { cache: "no-cache" };
        if (controller) fetchOpts.signal = controller.signal;
        const response = await fetch(request, fetchOpts);
        if (response && response.status === 200) {
            try {
                await cache.put(request, response.clone());
            } catch (_) {
                // Ignore quota errors
            }
            return response;
        }
        const cached = await cache.match(request);
        if (cached) return cached;
        return response;
    } catch (err) {
        const cached = await cache.match(request);
        if (cached) return cached;
        throw err;
    } finally {
        if (timer) clearTimeout(timer);
    }
}

async function staleWhileRevalidate(request, cacheName, maxEntries = 0) {
    const cache = await caches.open(cacheName);
    const cached = await cache.match(request);

    const networkPromise = fetch(request)
        .then(async (response) => {
            if (response && (response.status === 200 || response.status === 204)) {
                try {
                    await cache.put(request, response.clone());
                    if (maxEntries > 0) {
                        trimCache(cacheName, maxEntries);
                    }
                } catch (_) {
                    // Ignore quota errors
                }
            }
            return response;
        })
        .catch((err) => {
            if (cached) return cached;
            throw err;
        });

    return cached || networkPromise;
}

function isOpenFreeMapAsset(url) {
    if (url.hostname !== "tiles.openfreemap.org") return false;
    return (
        url.pathname.startsWith("/planet") ||
        url.pathname.startsWith("/fonts/") ||
        url.pathname.startsWith("/sprites/") ||
        url.pathname.endsWith(".pbf") ||
        url.pathname.endsWith(".png") ||
        url.pathname.endsWith(".json")
    );
}

self.addEventListener("fetch", (event) => {
    const request = event.request;
    if (request.method !== "GET") return;

    const url = new URL(request.url);

    // Same-origin immutable vector tiles & TileJSON
    if (url.origin === self.location.origin && url.pathname.startsWith("/tiles/")) {
        event.respondWith(cacheFirstImmutable(request, TILES_CACHE));
        return;
    }

    // Same-origin canonical MapLibre styles (network-first so deploys pick up new tile versions immediately)
    if (url.origin === self.location.origin && url.pathname.startsWith("/map-styles/")) {
        event.respondWith(networkFirst(request, STYLES_CACHE));
        return;
    }

    // Opportunistic browsing cache for OpenFreeMap basemap tiles, fonts & sprites
    if (isOpenFreeMapAsset(url)) {
        event.respondWith(staleWhileRevalidate(request, BASEMAP_CACHE, MAX_BASEMAP_ENTRIES));
    }
});
