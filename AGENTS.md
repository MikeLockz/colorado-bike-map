# Agent Memory: Colorado Bike Map

Use this file as the first stop in fresh chats. It captures durable context from prior Colorado Bike Map chats plus the current repo state.

## Project Identity

- Repo/workspace: `/Users/mbp/Development/colorado-bike-map`.
- GitHub repo: `MikeLockz/colorado-bike-map`.
- Product: Colorado casual cycling router (Front Range / Boulder / Broomfield) for comfortable routes, safe crossings, playground/loop routing, navigation history, and iOS/web clients.
- Public production host: `https://bike.lockdev.com`.
- There is a Codex project/thread cluster for this repo. In fresh Codex chats, use `list_threads` with query `boulder` and `read_thread` for recent project memory before relying only on this file.

## Codex Project History

- Recent Codex project threads include:
  - `Align route history and settings`
  - `Fix history route detail UI`
  - `Add home location settings`
  - `Fix route history metrics`
  - `Investigate route metrics mismatch`
  - `Test iOS route navigation`
  - `Plan route history CRUD`
  - `Plan route weights CRUD sync`
- Shared product IA decision: web and iOS should align on primary destinations `Plan`, `Routes`, `History`, and `Settings`; debug tools must be isolated from normal UI and shown only through debug/simulator affordances.
- Web IA was refactored so `Plan`, `Routes`, `History`, `Settings`, and debug are separate surfaces. History `View on Map` returns to `Plan`; debug street inspection is gated behind debug mode.
- iOS History route detail flow was fixed so `View on Map` can show the map while keeping `History` active in the bottom tab, and the map banner button is `Back`, returning to the route detail. History list shows start/end coordinates; route detail preview uses a non-interactive map instead of a placeholder.
- Home location was added as authenticated per-user settings via `/api/settings/home` backed by PocketBase `user_configs`. Both web and iOS have Home settings/editing flows.
- Home route semantics were debated and changed: Home shortcut should usually mean route from current location to Home, not from Home. Later route planner controls added Home as the middle icon in both start and destination rows, so check current code before assuming exact semantics.
- A CORS/stale-container issue happened locally: source had correct CORS headers, but the running Docker backend was stale. Rebuild/recreate backend if browser preflight errors show missing `Authorization` or missing newer endpoints.
- Flask debug reloader is now supported. Double graph initialization is gated using `WERKZEUG_RUN_MAIN == "true"`, starting the initialization thread only in the active serving child. Graphs are cached in `GRAPH_CACHE_DIR` as gzipped pickles to avoid building on restart.
- A server route metric investigation found route `pfp2a86n43myb4q` had clean GeoJSON/planned distance but 69,341 ticks across 27.65 h, accumulating 209.93 mi from a stale active session near the destination. The bug class is session lifecycle/GPS jitter, not route geometry.

## Architecture

- Backend: Flask app in `backend/app.py`, Python 3.11 in Docker, Rust PyO3 / NetworkX routing graph, cached Front Range OSM/GIS JSON files, and stdlib PMTiles v3 tile/style server (`backend/pmtiles_reader.py`, `backend/map_tiles.py`).
- Web frontend: static MapLibre GL JS 5.x app (vendored in `frontend/vendor/`) with Service Worker caching (`frontend/sw.js`), served by nginx in Docker or `python -m http.server` locally.
- iOS app: Swift/SwiftUI project under `ios/ColoradoBikeMap/` using MapLibre Native 6.x (`MapLibreMapView.swift`, `OfflineMapManager.swift`); simulator defaults to `http://localhost:8081`, device/prod defaults to `https://bike.lockdev.com`.
- Persistence/auth/config: PocketBase `ghcr.io/muchobien/pocketbase:0.39.1`, local data in `./pb_data`, schema in `pb_migrations/`.
- Local Docker services: `pocketbase` on `8090`, Flask backend on `3001`, nginx frontend on `8081`.
- nginx proxies `/api/`, `/map-styles/`, and `/tiles/` to `colorado-bike-map-backend:3001` and `/pb/` to `pocketbase:8090/`.

## Deployment Notes

- Production has **two targets** behind `https://bike.lockdev.com`:
  - **Cloudflare Edge (`colorado-bike-map-edge` Worker + R2 `colorado-bike-map-tiles`)**: serves static web assets (`frontend/`), canonical MapLibre styles (`/map-styles/{dark,daylight}.json`), immutable PMTiles vector tiles (`/tiles/<version>/bike-routes/*`), and `/edge-health`.
  - **Apps host (`lockdev-apps`, VM 110, LAN `192.168.1.46`, Tailscale `100.97.153.78`)**: serves `/api/*`, `/pb/*`, `/a/*` (via Cloudflare Worker bypass routes -> Tunnel -> Traefik -> VM 110), plus acts as origin fallback.
- CI/CD workflows: `.github/workflows/checks.yml`, `.github/workflows/release.yml`, `.github/workflows/deploy-apps.yml`, `.github/workflows/deploy-cloudflare-edge.yml`, `.github/workflows/service-access-policy.yml`.
- **Merging to `main` does NOT auto-deploy** either Cloudflare Edge or `lockdev-apps`. After merging, always run `python3 tools/ship.py deploy` (and check drift anytime with `python3 tools/ship.py status`).
- Production releases publish digest-pinned images to `ghcr.io/mikelockz/colorado-bike-map-{backend,frontend,pocketbase}` and deploy via `deploy-colorado-bike-map@100.97.153.78` (`tag:colorado-bike-map-deploy`, environment `colorado-bike-map-production`).
- `deploy-cloudflare-edge.yml` requires `CLOUDFLARE_API_TOKEN` in the `colorado-bike-map-production` GitHub environment; locally, `cloudflare/deploy.py --apply` (invoked by `tools/ship.py deploy`) automatically falls back to Wrangler OAuth (`npx --yes wrangler@4 r2 object put --remote` + `wrangler@4 deploy`) so no API token is required on a developer Mac.

## Local Run Commands

- Recommended local start: `./start.sh`; uses `./venv/bin/python3`, writes `backend.log` and `frontend.log`, opens `http://localhost:8081`.
- Manual backend: `./venv/bin/python3 backend/app.py` or `python backend/app.py` after activating venv.
- Manual frontend: `./venv/bin/python3 -m http.server 8081 --directory frontend`.
- Production-style Docker stack: `docker compose up -d --build` (reload disabled).
- Local Docker development with backend hot reload: `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`.
- PocketBase health through backend: `curl http://localhost:3001/api/pocketbase-status`.
- Full proxied app locally: `http://localhost:8081`; direct backend: `http://localhost:3001`; PocketBase admin/API: `http://localhost:8090`.

## Xcode, Simulator, And iPhone Runs

- Xcode project: `ios/ColoradoBikeMap/ColoradoBikeMap.xcodeproj`.
- Scheme: `ColoradoBikeMap`.
- Open in Xcode: `open ios/ColoradoBikeMap/ColoradoBikeMap.xcodeproj`.
- Before running the iOS simulator against local services, start the local web/backend stack with `./start.sh` or `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`.
- Simulator API base URL is compiled as `http://localhost:8081`, so simulator builds should hit the local nginx proxy directly.
- Physical iPhone/device API base URL is compiled as `https://bike.lockdev.com`; a real phone will not use Mac `localhost` unless the code's base URL is overridden or changed.
- List available simulators: `xcrun simctl list devices available`.
- Always use the `iPhone 17 Pro` simulator for iOS simulator builds and tests unless the user explicitly asks for a different simulator. Verify availability with `simctl` if needed.
- Current known available simulator names include `iPhone 16`, `iPhone 16 Pro`, `iPhone 16 Pro Max`, and a booted `iPhone 17 Pro`. If a note says `iphone60`, treat it as likely shorthand/typo for the `iPhone 16` simulator and verify with `simctl`.
- Quick one-command build, install, and launch on `iPhone 17 Pro` Simulator:
  ```bash
  python3 tools/ship.py ios-sim
  ```
- Build for iPhone 17 Pro simulator (pass `SDK_STAT_CACHE_ENABLE=NO` to avoid `clang-stat-cache` hangs on the WatchSimulator SDK in non-interactive shells):
  ```bash
  xcodebuild -project ios/ColoradoBikeMap/ColoradoBikeMap.xcodeproj -scheme ColoradoBikeMap -configuration Debug -destination 'platform=iOS Simulator,name=iPhone 17 Pro' SDK_STAT_CACHE_ENABLE=NO build
  ```
- Run unit tests on simulator (`-parallel-testing-enabled NO` runs directly on the booted simulator without cloning):
  ```bash
  xcodebuild test -project ios/ColoradoBikeMap/ColoradoBikeMap.xcodeproj -scheme ColoradoBikeMap -configuration Debug -destination 'platform=iOS Simulator,name=iPhone 17 Pro' -only-testing:ColoradoBikeMapTests -parallel-testing-enabled NO CODE_SIGNING_ALLOWED=NO SDK_STAT_CACHE_ENABLE=NO
  ```
- If the named simulator is unavailable, use a listed device UUID:
  ```bash
  xcodebuild -project ios/ColoradoBikeMap/ColoradoBikeMap.xcodeproj -scheme ColoradoBikeMap -configuration Debug -destination 'platform=iOS Simulator,id=<SIMULATOR-UUID>' SDK_STAT_CACHE_ENABLE=NO build
  ```
- For a physical iPhone, use Xcode's device picker (`⌘R`), signing team settings, and the `ColoradoBikeMap` scheme. Check that `https://bike.lockdev.com/api/config` and `https://bike.lockdev.com/edge-health` are reachable from the phone before debugging app code.
- **When a physical iPhone rebuild IS vs IS NOT needed**:
  - **Style/tile/backend-only deploys** (new PMTiles, `backend/map_styles/*.json`, Cloudflare Edge, routing weights): **no Xcode rebuild needed**. On launch, foreground, and theme switch, iOS probes `HEAD /map-styles/{dark,daylight}.json`, invalidates MapLibre's ambient cache (`invalidateAmbientCache`), reloads with `?v=<etag>`, and flags downloaded offline packs in **Settings → Offline Maps** when an update is available (with a manual **Refresh Map Styles & Cache** button).
  - **Swift / `ios/` changes** (e.g., new `MapLibreMapView.bikeRouteLayerIDs` or UI updates): rebuild and install once via Xcode (`⌘R`). `python3 tools/ship.py status` compares DerivedData build timestamps against the latest `ios/` commit to flag stale builds.

## Routing Engine Notes

- `backend/app.py` owns graph construction, routing endpoints, config fallback, PocketBase proxy calls, and navigation metrics.
- Cached data files:
  - `backend/boulder_osm_data.json`
  - `backend/boulder_playground_data.json`
  - `backend/boulder_bike_stress_data.json`
  - `backend/boulder_bike_offstreet_data.json`
- On cache miss, backend may fetch from Overpass/Boulder Open Data. Do not assume network fetches are cheap or stable.
- Core endpoint: `POST /api/route` with start/end/waypoints/weights. Routing returns GeoJSON and segment metadata.
- Important debug endpoint: `GET /api/inspect-edge?lat=...&lon=...`.
- Weight formula from tools guide: edge cost = length * base multiplier * facility modifier * stress modifier * off-street modifier * e-bike modifier.
- When changing default route weights, keep defaults in sync across `backend/app.py`, `frontend/app.js`, `frontend/index.html`, and PocketBase seed/migration config if applicable.
- Multi-region routing is strict: `find_region_for_coordinate` has no fallback, and `/api/route` validates start, destination, and every waypoint against one graph.
- Broomfield caches are `backend/broomfield_osm_data.json` and `backend/broomfield_bike_offstreet_data.json`. Refresh Trails with `./venv/bin/python3 backend/sync_gis_data.py --broomfield`.
- Web region overrides use `sessionStorage`; iOS region overrides are in-memory on `MapViewModel`. Do not persist either manual selection across a fresh app session.

## PocketBase Data Model

- `pb_migrations/1780629673_init_configs.js`: `global_configs` and `user_configs`, seeded weights/presets.
- `pb_migrations/1780629674_navigation_system.js`: `navigation_routes` and `navigation_ticks`.
- Later migrations add route tuning profiles, navigation metadata, and display metrics.
- Auth validation in Flask uses PocketBase `users/auth-refresh` with `Authorization: Bearer <token>`.
- Authenticated iOS/web features use PocketBase token from local storage/UserDefaults. Anonymous navigation history can fall back to route IDs.

## Production Database Access

- Production PocketBase runs in the `pocketbase` Docker container on `root@100.127.44.82`.
- The live SQLite file is bind-mounted at `/root/lockdev-home/data/pocketbase/data.db` on the host and `/pb_data/data.db` inside the container.
- The server may not have the `sqlite3` CLI installed. Use Python's sqlite module over SSH for read-only inspection:
  ```bash
  ssh -o BatchMode=yes root@100.127.44.82 'python3 - <<'"'"'PY'"'"'
  import sqlite3
  con = sqlite3.connect("/root/lockdev-home/data/pocketbase/data.db")
  con.row_factory = sqlite3.Row
  for row in con.execute("select id, started_at, status, total_length_meters, actual_distance_meters from navigation_routes order by started_at desc limit 10"):
      print(dict(row))
  PY'
  ```
- Useful production container check:
  ```bash
  ssh -o BatchMode=yes root@100.127.44.82 'docker ps --format "{{.Names}} {{.Image}} {{.Ports}}" | grep -E "boulder|pocketbase"'
  ```
- Do not write to the production DB casually. For route metric investigations, first compare `navigation_routes.total_length_meters`, stored `route_geojson` length, and summed `navigation_ticks` distance before deciding whether a record needs repair.

## Navigation And Sync

- Main navigation endpoints:
  - `POST /api/navigation/start`
  - `POST /api/navigation/<route_id>/tick`
  - `POST /api/navigation/<route_id>/end`
  - `GET /api/navigation/history`
  - `GET/PATCH/DELETE /api/navigation/<route_id>`
  - `POST /api/navigation/sync` for iOS local-to-cloud sync.
- Metrics logic prefers tick-derived actual distance/duration, but completed routes with too little tick distance fall back to planned route length for display.
- Navigation metric filtering is mirrored across Flask, web, and iOS. Keep the shared constants aligned: 75 m max GPS accuracy, 65 m stationary radius, 45 min idle auto-end, and 15 m/s max plausible step speed.
- iOS `SyncService` syncs unsynced SwiftData routes and route tuning profiles when `pocketbase_token` and `logged_in_user_id` exist.

## Tests And Diagnostics

- Backend navigation flow smoke test: `./venv/bin/python3 backend/test_navigation_flow.py`; it intentionally targets `http://localhost:8081/api` to verify nginx proxy mapping too.
- Route analysis: `./venv/bin/python3 tools/analyze_route.py <start_lat> <start_lon> <end_lat> <end_lon>`.
- Useful route regression scripts:
  - `./venv/bin/python3 tools/test_detour.py`
  - `./venv/bin/python3 tools/test_routing_stress.py`
  - `./venv/bin/python3 tools/test_matching.py`
  - `./venv/bin/python3 tools/test_iris_route.py`
  - `./venv/bin/python3 tools/test_loops.py`
- If routing behavior is odd, inspect the segment classification first: OSM tags, `facility_type`, `bikestress`, `offstreet_type`, and final multiplier.

## Checking Server Readiness & Graph Status

During backend startup or rebuilds, the server takes time to initialize and construct the routing graph from OSM and GIS datasets. During this window, routing calls like `/api/route` will fail or return incomplete data. Use the following endpoints to check readiness:

- **Health Check (`/api/health`)**:
  - Returns **`503 Service Unavailable`** when the graph is building, has encountered an error, or is uninitialized. The payload includes the status and graph details (e.g., `{"status": "building", "graph": {...}}`).
  - Returns **`200 OK`** once the graph is fully constructed and ready for routing queries (e.g., `{"status": "ok", "graph": {...}}`).
  - *Best Use*: In `docker-compose` healthchecks or simple polling scripts.
  - *Bash Polling Example*:
    ```bash
    echo "Waiting for routing graph to be ready..."
    until curl -s -f http://localhost:8081/api/health > /dev/null; do
        echo -n "."
        sleep 2
    done
    echo " Ready!"
    ```

- **Graph Status (`/api/graph-status`)**:
  - Always returns **`200 OK`**, but the JSON response body contains the state in the `"status"` field (`"building"`, `"ready"`, or `"error"`).
  - *Best Use*: Polling loops that need to handle graph build failures (state `"error"`) explicitly without dealing with HTTP 503 response codes.
  - *Bash Polling Example*:
    ```bash
    while true; do
        status=$(curl -s http://localhost:8081/api/graph-status | grep -o '"status":"[^"]*"' | head -n 1 | cut -d'"' -f4)
        if [ "$status" = "ready" ]; then
            echo "Routing graph is ready!"
            break
        elif [ "$status" = "error" ]; then
            echo "Graph build failed! Please check backend logs."
            exit 1
        else
            echo "Graph status: $status. Waiting..."
            sleep 2
        fi
    done
    ```

## Editing Guardrails

- There may be local uncommitted Swift/Xcode changes from the user. Check `git status` before edits and do not revert unrelated files.
- Prefer small, targeted edits. Backend changes can affect web, iOS, and deployed Docker behavior.
- After every backend code change, make sure the active local server is actually running the updated code before verification. For local Docker development, use `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build --force-recreate colorado-bike-map-backend`. Verify through `http://localhost:8081/api/...`, because that is the path used by the web app and iOS simulator. If the restart rebuilds routing graphs, wait for `GET /api/health` to return HTTP 200 and confirm every required region is ready.
- Avoid committing generated local state like Xcode `UserInterfaceState.xcuserstate`, `pb_data/`, logs, or local venv files.
- For frontend changes, verify at `http://localhost:8081` when practical.
- For deployment changes, reason through both local `docker-compose.yml` and `compose.production.yml` + `lockdev-infra`.
- **Always commit, open a PR, and merge to `main` after completion and validation**: do not leave finished, validated work sitting uncommitted or stranded on a feature branch. Once tests and verification pass, commit all task changes, push/open a PR, wait for required CI checks to pass, merge to `main`, and (for user-visible web/tile/backend/edge changes) ship with `python3 tools/ship.py deploy` so production stays in sync with `main`.

## Graph Caching & Development Reloader
- Caching interface: [graph_cache.py](file:///Users/mbp/Development/colorado-bike-map/backend/graph_cache.py).
- Cache files: mounted at `/app/.cache/graphs/` in Docker from `${GRAPH_CACHE_HOST_DIR:-./.docker-data/graph-cache}` on the host, or stored in `backend/.graph_cache/` for direct Python runs.
- Gating logic: checks `os.environ.get("WERKZEUG_RUN_MAIN") == "true"` to prevent supervisor/child double initialization of graph building threads.
- GIS data sync: `sync_gis_data.py` proactively invalidates the cached `.graph-cache.pkl` for modified regions.
- Hot reload: use `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`; the base production Compose file never enables reload. Warm cache loads each regional graph in a few seconds. If graph-building logic or defaults change, bump `GRAPH_BUILD_VERSION` in `graph_cache.py`.

## MapLibre & Vector-Tile Pipeline
- **Basemap**: OpenFreeMap OpenMapTiles vector schema (`BASEMAP_TILEJSON_URL`, default `https://tiles.openfreemap.org/planet`) with OpenFreeMap hosted Noto Sans glyphs & sprites. Swapping to a self-hosted Planetiler `basemap.pmtiles` requires only setting `BASEMAP_TILEJSON_URL`.
- **Canonical Styles**: `GET /map-styles/{dark,daylight}.json` served from `backend/map_styles/{dark,daylight}.json` by `backend/map_tiles.py` (and Cloudflare Edge `cloudflare/src/index.js`), dynamically resolving absolute URLs from `X-Forwarded-Proto` + `Host` (required by iOS MapLibre Native) and returning `ETag` + `X-Bike-Tile-Version`. All 12 official bike-route vector layers (`bike-routes-designated`, `bike-routes-lanes-casing`, `bike-routes-lanes`, `bike-routes-protected`, `bike-routes-connectors`, `bike-routes-soft-trails`, `bike-routes-sidepaths`, `bike-routes-paths`, `bike-routes-featured-halo`, `bike-routes-featured`, `bike-routes-featured-labels`, `bike-routes-labels`) are mirrored in `MapLibreMapView.bikeRouteLayerIDs` on iOS; bike line layers sit above roads and below street labels, while bike symbol labels sit above road names and below place labels.
- **Official Bike-Routes Vector Tiles**: `backend/bike-routes.pmtiles` (`z8`–`z15`, source layer `bike_routes` with `route_category`, `path_subtype`, `bike_tier`, `featured_route`, `is_atc`, `is_spur`, `label_name`, `FACILITYTYPE`, `name`, etc.) is compiled via `tippecanoe` by `backend/build_tiles.py` (auto-invoked by `backend/sync_gis_data.py`), served by stdlib-only `backend/pmtiles_reader.py` at `/tiles/<version>/bike-routes/{tilejson.json, {z}/{x}/{y}.pbf}` with immutable `Cache-Control`, and packed into the SHA256-verified `backend/data_bundle.json` GitHub release bundle.
- **Web & iOS Offline / Battery**: Web uses `frontend/sw.js` (cache-first for `/tiles/`, stale-while-revalidate for `/map-styles/`, opportunistic basemap caching). iOS configures `MLNNetworkConfiguration` (`httpMaximumConnectionsPerHost = 4`, custom `User-Agent`), offers a one-tap `"Front Range Bike Map"` offline pack (`z8`–`z14` to stay within OpenFreeMap's ≤ 3,000 tiles / ≤ 50 MB policy — live viewing still renders up to `z15+`) in Settings via `OfflineMapManager.swift`, and uses flat 2D (`pitch = 0`), 30 FPS cap, and throttled camera updates (`>= 1s` / `> 3°` / `> 5m`) during active navigation.
- **Cloudflare Free-Tier Edge Offload**: `cloudflare/` packages the `colorado-bike-map-edge` Worker (`src/index.js`, zero-dependency PMTiles v3 R2 reader `src/pmtiles.js`, Workers Static Assets for `frontend/`), synced with `backend/map_styles/*.json` and `backend/data_bundle.json` via `python3 cloudflare/build_styles.py --check` (regenerate with `--write`) and deployed via `python3 cloudflare/deploy.py --apply` (supports both `CLOUDFLARE_API_TOKEN` in CI and local Wrangler OAuth) or `.github/workflows/deploy-cloudflare-edge.yml`. OpenTofu IaC for R2 bucket `colorado-bike-map-tiles`, `bike.lockdev.com/*` Worker route, and `/api/*`, `/pb/*`, `/a/*`, `/internal/*` bypass routes lives in `lockdev-infra/cloudflare/bike-edge.tf`. **Important:** `cloudflare/src/index.js` must serve **uncompressed** MVT bytes (`getTileUncompressed`) without a manual `Content-Encoding: gzip` header so Cloudflare Edge handles wire compression cleanly (passing pre-gzipped bytes into `new Response` without `encodeBody: "manual"` causes Cloudflare to strip `Content-Encoding` while leaving gzip bytes in the body, breaking MapLibre decoding).
- **Repeatable Release, Ship & Drift Check Runbook (`tools/ship.py`)**:
  - **Check drift anytime**: `python3 tools/ship.py status` (use `--strict` for non-zero exit on production drift) inspects git `main`, local `bike-routes.pmtiles` vs `backend/data_bundle.json` & `cloudflare/wrangler.toml`, GitHub data/app releases, live Cloudflare Edge (`/edge-health`), live `lockdev-apps` (`/api/config`), local Docker (`:8081`), and iOS Simulator/device DerivedData freshness vs latest `ios/` commit.
  - **When tiles or map styles change**:
    1. Rebuild tiles (`backend/build_tiles.py`). For tile-only updates (unchanged OSM/GIS JSONs), pack standalone PMTiles override(s) instead of repacking the full `.tar.zst`:
       ```bash
       python3 tools/data_bundle.py pack-tiles --target bike-routes --version <YYYY-MM-DD-vN> --manifest backend/data_bundle.json
       # Also pack road-pavement when pavement polygons or road markings changed:
       python3 tools/data_bundle.py pack-tiles --target road-pavement --version <YYYY-MM-DD-vN> --manifest backend/data_bundle.json
       # Then publish the printed `gh release create ...` command(s)
       ```
       (Use `python3 tools/data_bundle.py pack --tag front-range-data-<YYYY-MM-DD-vN>` only when OSM/GIS/elevation source datasets changed.)
    2. Sync Cloudflare styles & version (`python3 cloudflare/build_styles.py && python3 cloudflare/build_styles.py --check`).
    3. Commit, open PR, wait for CI, and merge to `main`.
  - **Ship pushed `main` to production (both targets + live verification)**:
    ```bash
    python3 tools/ship.py deploy              # Cloudflare Edge (R2 + Worker) + lockdev-apps (release.yml + deploy-apps.yml) + live checks
    python3 tools/ship.py deploy --auto       # Ship Edge, and auto-skip lockdev-apps when only Edge/tiles/styles/docs/iOS changed since last apps deploy
    python3 tools/ship.py deploy --edge-only  # Alias for --skip-apps: deploy Cloudflare Edge only (~20s)
    python3 tools/ship.py deploy --local --sim # Also rebuild local Docker (:8081) and build/install/launch iPhone 17 Pro Simulator
    ```
    `tools/ship.py deploy` deploys Cloudflare Edge from a clean detached `git worktree` of `origin/main` (fetching the SHA-256 verified data bundle if local disk differs), so uncommitted files in your working tree never leak into production.
  - **iOS auto-refresh**: iOS automatically probes `/map-styles/{dark,daylight}.json` (`HEAD`) on launch, foreground, and theme switch, busts MapLibre's ambient cache (`?v=<etag>` + `invalidateAmbientCache`) whenever styles or PMTiles change, flags offline packs in Settings when an update is available, and provides a manual **Refresh Map Styles & Cache** button. Only rebuild in Xcode (`⌘R`) when `ios/` Swift code changes.
