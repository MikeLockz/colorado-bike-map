# Boulder Bike Router - Investigation & Analysis Tools

This directory contains a suite of CLI tools and test scripts used to build, inspect, fetch data for, and verify the routing engine.

---

## 1. Routing and Analysis Tools

### [analyze_route.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/analyze_route.py)
* **Purpose:** Trace and print a detailed segment-by-segment breakdown of the shortest route between two coordinates.
* **When to use:** Use this to debug routing decisions, check final edge costs/multipliers, and verify safe crossings.
* **Usage:**
  ```bash
  ./venv/bin/python3 tools/analyze_route.py <start_lat> <start_lon> <end_lat> <end_lon>
  ```
  Example:
  ```bash
  ./venv/bin/python3 tools/analyze_route.py 40.028446 -105.281088 40.038755 -105.264027
  ```

### [check_local_path.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/check_local_path.py)
* **Purpose:** A lightweight, self-contained pathfinding sanity check that builds a NetworkX graph directly from `backend/boulder_osm_data.json` without loading full GIS overlays or importing backend modules.
* **When to use:** Use this to verify simple graph connectivity and snapping between Cedar Ave and North Boulder Park.

---

## 2. Data Fetching and Syncing Scripts

### [fetch_offstreet.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/fetch_offstreet.py)
* **Purpose:** Fetches the latest off-street paths data from the Boulder Open Data Portal and updates `backend/boulder_bike_offstreet_data.json`.

### [fetch_stress.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/fetch_stress.py)
* **Purpose:** Fetches on-street bikestress GIS datasets from the Boulder Open Data Portal and updates `backend/boulder_bike_stress_data.json`.

### [fetch_playgrounds.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/fetch_playgrounds.py)
* **Purpose:** Fetches the playground locations dataset from the Boulder Open Data Portal and saves it locally.

---

## 3. Graph Node and Edge Inspectors

### [inspect_graph_nodes.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/inspect_graph_nodes.py)
* **Purpose:** Inspects node neighbors, edges, and shortest paths in `G_connected` (specifically target crossing nodes and side1/side2 splits).

### [inspect_crossing_tags.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/inspect_crossing_tags.py)
* **Purpose:** Analyzes OSM crossing node tags (signals, crossing types) in the cached data.

### [inspect_broadway_crossing.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/inspect_broadway_crossing.py)
* **Purpose:** Debugging tool that prints nodes and edges near Broadway crossings.

### [inspect_iris_crossing.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/inspect_iris_crossing.py)
* **Purpose:** Debugging tool that prints nodes and ways near the Iris Ave path crossing.

### [inspect_cedar_geom.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/inspect_cedar_geom.py)
* **Purpose:** Inspects matched stress levels and classifications specifically around Cedar Ave.

### [inspect_park_footways.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/inspect_park_footways.py)
* **Purpose:** Inspects footway segments and tags near North Boulder Park.

### [inspect_stress.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/inspect_stress.py)
* **Purpose:** Debugs the spatial snapping index for bikestress attributes at a target coordinate.

### [get_park_ways.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/get_park_ways.py)
* **Purpose:** Prints coordinates and tags of OSM ways matched near the park boundary.

### [find_all_broadway_ways.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/find_all_broadway_ways.py)
* **Purpose:** Searches the OSM cache and lists all ways named "Broadway".

### [find_close_footways.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/find_close_footways.py)
* **Purpose:** Locates footway segments matching close snapping parameters.

### [get_cache_bbox.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/get_cache_bbox.py)
* **Purpose:** Prints the bounding box coordinates contained inside `boulder_osm_data.json`.

### [count_highways.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/count_highways.py)
* **Purpose:** Prints a counter table of OSM `highway=*` tag occurrences in the cache dataset.

### [search_cache_elements.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/search_cache_elements.py)
* **Purpose:** Simple regex search for tags/attributes inside the OSM cache.

### [search_raw_node.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/search_raw_node.py)
* **Purpose:** Searches for a specific node ID coordinate in the raw cache.

---

## 4. Automated Testing and Verification

### [test_inspect.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_inspect.py)
* **Purpose:** Automated test checking the backend `/api/inspect-edge` endpoint (sends requests and asserts the JSON payload structure).
* **Usage:**
  ```bash
  ./venv/bin/python3 tools/test_inspect.py
  ```

### [test_routing_stress.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_routing_stress.py)
* **Purpose:** Asserts that custom multipliers for low stress, high stress, multi-use paths, and e-bike restrictions behave correctly.
* **Usage:**
  ```bash
  ./venv/bin/python3 tools/test_routing_stress.py
  ```

### [test_detour.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_detour.py)
* **Purpose:** Tests the API detour logic by requesting routes with custom weights (comparing unsafe crossing multiplier = 1.0 vs default).
* **Usage:**
  ```bash
  ./venv/bin/python3 tools/test_detour.py
  ```

### [test_iris_route.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_iris_route.py)
* **Purpose:** Validates safe crossing routing across Iris Ave.
* **Usage:**
  ```bash
  ./venv/bin/python3 tools/test_iris_route.py
  ```

### [test_split_graph.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_split_graph.py)
* **Purpose:** Tests 4+ lane splitting logic on the graph.

### [test_general_split.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_general_split.py)
* **Purpose:** Tests generic splitting of graph edges.

### [test_loops.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_loops.py)
* **Purpose:** Validates that the built graph contains no unreachable components or routing loops.

### [test_matching.py](file:///Users/mbp/.gemini/antigravity/scratch/boulder-bike-router/tools/test_matching.py)
* **Purpose:** Runs alignment snapping tests between OSM roads and Boulder GIS Stress data, computing overall matching rates.

---

## 5. Production Load Testing

### [load_test.py](load_test.py)
* **Purpose:** Zero-dependency (Python 3 stdlib only) stepped concurrency load tester designed to run on-demand from a developer machine on LAN/Tailnet against production (`https://bike.lockdev.com`) or local (`http://localhost:8081`).
* **Safety:** Runs a `/api/health` pre-flight check, enforces a circuit breaker (aborts further steps if error rate > 5% or p95 > 15s), and tags all requests with `X-Client-Session-Id: loadtest-...` (printing the optional PocketBase SQLite cleanup snippet after non-local runs).
* **Usage:**
  ```bash
  # Direct to lockdev-apps VM 110 over LAN (bypasses Cloudflare/VPS per-IP 429 rate limits) + auto-cleanup
  python3 tools/load_test.py --target prod-direct --cleanup-prod

  # Through public Cloudflare/VPS edge (tests edge WAF + per-IP rate limiting)
  python3 tools/load_test.py --target prod

  # Direct over Tailscale when away from home LAN
  python3 tools/load_test.py --target prod --connect-to 100.97.153.78

  # Short routes only (isolates HTTP + PocketBase analytics write overhead)
  python3 tools/load_test.py --target prod-direct --profile route-short --steps 1,2,4,8,16 --duration 15 --cleanup-prod

  # Long cross-corridor & multi-waypoint loops (maximizes Rust A* CPU load)
  python3 tools/load_test.py --target prod-direct --profile route-long --steps 1,2,4,8 --duration 20 --cleanup-prod

  # Mixed realistic traffic and save JSON report for before/after comparisons
  python3 tools/load_test.py --target prod-direct --profile mixed --json-out /tmp/prod_load_report.json --cleanup-prod

  # Target local Docker stack
  python3 tools/load_test.py --target local --steps 1,4,8 --duration 10
  ```

---

## 6. Release, Deployment & Drift Verification

### [ship.py](ship.py)
* **Purpose:** Single repeatable CLI to inspect drift across git, data bundle, Cloudflare Edge, `lockdev-apps`, local Docker, and iOS builds, and to ship pushed `main` to both Cloudflare Edge (from a clean detached worktree) and `lockdev-apps` with end-to-end live verification.
* **Usage:**
  ```bash
  # Check sync/drift across every layer (add --strict to fail on prod drift)
  python3 tools/ship.py status

  # Ship pushed main -> Cloudflare Edge (R2 + Worker) + lockdev-apps (release.yml + deploy-apps.yml) + verify live
  python3 tools/ship.py deploy

  # Smart auto-deploy: ship Edge and auto-skip lockdev-apps when only tiles/styles/web/docs/iOS changed (~20s)
  python3 tools/ship.py deploy --auto

  # Deploy Cloudflare Edge only (alias for --skip-apps)
  python3 tools/ship.py deploy --edge-only

  # Also refresh local Docker (:8081) and build/install/launch iPhone 17 Pro Simulator
  python3 tools/ship.py deploy --local --sim

  # Quick standalone build + install + launch on iPhone 17 Pro Simulator
  python3 tools/ship.py ios-sim
  ```
* **Notes:** Uses `CLOUDFLARE_API_TOKEN` in CI or falls back automatically to local Wrangler OAuth (`cloudflare/deploy.py --apply`), with automatic 20s Cloudflare propagation retries during live verification. `status` distinguishes non-runtime/tile-only lag on `prod apps host` from runtime drift when Cloudflare Edge is live on `HEAD`. iOS auto-refreshes live styles and tiles on launch/foreground via `HEAD /map-styles/{dark,daylight}.json` (`ETag`), so Xcode (`⌘R`) is only needed when Swift code under `ios/` changes.

### [data_bundle.py](data_bundle.py)
* **Purpose:** Packs, verifies, and fetches the SHA-256 verified Front Range OSM/GIS/elevation/PMTiles data bundle (`backend/data_bundle.json`) via GitHub Releases, including fast standalone `bike-routes.pmtiles` overrides (`pack-tiles`).
* **Usage:**
  ```bash
  # Fast tile-only update: pack standalone ~2.3 MiB bike-routes.pmtiles override without repacking the base .tar.zst
  python3 tools/data_bundle.py pack-tiles --version 2026-12-28-v8 --manifest backend/data_bundle.json

  # Full dataset update: pack slimmed OSM/GIS/elevation/PMTiles into a new .tar.zst bundle
  python3 tools/data_bundle.py pack --tag front-range-data-2026-12-28-v6 --manifest backend/data_bundle.json

  # Fetch and verify the manifest's bundle into backend/ (skips base .tar.zst download if only standalone PMTiles changed)
  python3 tools/data_bundle.py fetch --manifest backend/data_bundle.json --dest backend
  ```
