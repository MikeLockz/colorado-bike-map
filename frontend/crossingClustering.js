// Zoom-aware screen-space & intersection clustering for route traffic controls
// (stop lights, dedicated bike signals, and unsignalized crosswalks).
// Guarantees zero overlapping icons at every zoom level and keeps multi-node
// intersections collapsed into a single marker until zoomed in closely.
(function (root) {
    const CONFIG = {
        tileSize: 512,
        earthCircumferenceMeters: 40075016.68557849,
        // Screen-space center-to-center spacing (CSS px).
        // Icons are 26px + 2px white border (~30px visual diameter); 38px+ guarantees clear breathing room.
        overviewScreenPx: 46,
        detailScreenPx: 38,
        screenTaperStartZoom: 14.0,
        screenTaperEndZoom: 17.0,
        // Geographic intersection-collapse floor below high zoom: keeps all signal/crosswalk nodes
        // at a wide divided intersection collapsed into one icon until zoomed in closely.
        intersectionFloorMeters: 48.0,
        intersectionTaperStartZoom: 16.5,
        intersectionTaperEndZoom: 18.0,
        // Quantize live zoom updates to quarter-zoom steps to keep panning/pinch-zoom rock-steady.
        zoomQuantizeStep: 0.25,
        maxExpansionZoom: 19.5,
        minSeparableSpanMeters: 1.5
    };

    const TYPE_PRIORITY = {
        bike_signal: 4,
        flashing_beacon: 3,
        stop_light: 2,
        crosswalk: 1
    };

    const SEVERITY_PRIORITY = {
        poor: 5,
        caution: 4,
        fair: 3,
        good: 2,
        great: 1
    };

    const SEVERITY_COLORS = {
        great: "#00e676",
        good: "#84cc16",
        fair: "#facc15",
        caution: "#ff7a00",
        poor: "#ff1744"
    };

    function inferMemberSeverity(member) {
        const raw = String(member?.severity || "").toLowerCase();
        if (SEVERITY_PRIORITY[raw]) return raw;
        const type = member?.crossing_type || "crosswalk";
        const majorCount = Number(member?.major_road_count) || 0;
        const maxSpeed = Number(member?.max_speed_mph) || 0;
        if (type === "crosswalk") {
            return (majorCount >= 1 || maxSpeed >= 35) ? "poor" : "caution";
        }
        if (type === "bike_signal" || type === "flashing_beacon") {
            if (majorCount >= 2) return "caution";
            if (majorCount === 1) return "fair";
            return "great";
        }
        if (majorCount >= 2) return "poor";
        if (majorCount === 1 && maxSpeed >= 40) return "caution";
        if (majorCount === 1) return "fair";
        return "good";
    }

    function summarizeClusterSeverity(members) {
        let worstSeverity = "great";
        let worstPriority = 0;
        let maxMajorRoadCount = 0;
        let maxSpeedMph = 0;
        const roadNameSet = new Set();
        for (const member of members) {
            const sev = inferMemberSeverity(member);
            const prio = SEVERITY_PRIORITY[sev] || 0;
            if (prio > worstPriority) {
                worstPriority = prio;
                worstSeverity = sev;
            }
            const mc = Number(member?.major_road_count) || 0;
            if (mc > maxMajorRoadCount) maxMajorRoadCount = mc;
            const spd = Number(member?.max_speed_mph) || 0;
            if (spd > maxSpeedMph) maxSpeedMph = spd;
            if (Array.isArray(member?.road_names)) {
                for (const name of member.road_names) {
                    if (name) roadNameSet.add(String(name));
                }
            }
        }
        return {
            severity: worstSeverity,
            quality_color: SEVERITY_COLORS[worstSeverity] || SEVERITY_COLORS.fair,
            major_road_count: maxMajorRoadCount,
            max_speed_mph: maxSpeedMph,
            road_names: Array.from(roadNameSet).sort()
        };
    }

    function clamp(value, min, max) {
        return Math.min(max, Math.max(min, value));
    }

    function quantizeZoom(zoom, step = CONFIG.zoomQuantizeStep) {
        if (!Number.isFinite(zoom)) return 14;
        if (!step || step <= 0) return zoom;
        // Floor rather than round so clustering never assumes a higher zoom than MapLibre renders.
        return Math.floor((zoom + 1e-9) / step) * step;
    }

    function metersPerPixelAt(lat, zoom) {
        const clampedLat = clamp(Number(lat) || 0, -85.05112878, 85.05112878);
        const cosLat = Math.cos((clampedLat * Math.PI) / 180);
        const worldSize = CONFIG.tileSize * Math.pow(2, zoom);
        return (CONFIG.earthCircumferenceMeters * cosLat) / worldSize;
    }

    function projectToWorldPixels(lat, lon, zoom) {
        const clampedLat = clamp(Number(lat) || 0, -85.05112878, 85.05112878);
        const sinLat = Math.sin((clampedLat * Math.PI) / 180);
        const worldSize = CONFIG.tileSize * Math.pow(2, zoom);
        const x = ((Number(lon) + 180) / 360) * worldSize;
        const y = (0.5 - Math.log((1 + sinLat) / (1 - sinLat)) / (4 * Math.PI)) * worldSize;
        return { x, y };
    }

    function approxDistanceMeters(a, b) {
        const dy = (b.lat - a.lat) * 111000;
        const dx = (b.lon - a.lon) * 111000 * Math.cos((((a.lat + b.lat) * 0.5) * Math.PI) / 180);
        return Math.hypot(dx, dy);
    }

    function getMinScreenPx(zoom) {
        if (zoom <= CONFIG.screenTaperStartZoom) return CONFIG.overviewScreenPx;
        if (zoom >= CONFIG.screenTaperEndZoom) return CONFIG.detailScreenPx;
        const t = (zoom - CONFIG.screenTaperStartZoom) / (CONFIG.screenTaperEndZoom - CONFIG.screenTaperStartZoom);
        return CONFIG.overviewScreenPx + (CONFIG.detailScreenPx - CONFIG.overviewScreenPx) * t;
    }

    function getIntersectionFloorMeters(zoom) {
        if (zoom <= CONFIG.intersectionTaperStartZoom) return CONFIG.intersectionFloorMeters;
        if (zoom >= CONFIG.intersectionTaperEndZoom) return 0;
        const t = (CONFIG.intersectionTaperEndZoom - zoom) / (CONFIG.intersectionTaperEndZoom - CONFIG.intersectionTaperStartZoom);
        return CONFIG.intersectionFloorMeters * t;
    }

    function getEffectiveClusterThresholdPx(lat, zoom) {
        const screenPx = getMinScreenPx(zoom);
        const floorMeters = getIntersectionFloorMeters(zoom);
        if (floorMeters <= 0) return screenPx;
        const mpp = metersPerPixelAt(lat, zoom);
        const floorPx = mpp > 0 ? floorMeters / mpp : screenPx;
        return Math.max(screenPx, floorPx);
    }

    function memberSortKey(c) {
        const idPart = c.id != null ? String(c.id) : "";
        return `${idPart}|${Number(c.lat).toFixed(6)}|${Number(c.lon).toFixed(6)}`;
    }

    function pickDominantCrossingType(members) {
        const counts = {
            bike_signal: 0,
            stop_light: 0,
            crosswalk: 0
        };
        for (const member of members) {
            const type = member.crossing_type || "crosswalk";
            counts[type] = (counts[type] || 0) + 1;
        }
        let dominantType = "stop_light";
        let bestCount = -1;
        let bestPriority = -1;
        for (const [type, count] of Object.entries(counts)) {
            if (count <= 0) continue;
            const priority = TYPE_PRIORITY[type] || 0;
            if (count > bestCount || (count === bestCount && priority > bestPriority)) {
                dominantType = type;
                bestCount = count;
                bestPriority = priority;
            }
        }
        return { dominantType, counts };
    }

    function computeMaxSpanMeters(members) {
        if (!Array.isArray(members) || members.length <= 1) return 0;
        let maxSpan = 0;
        for (let i = 0; i < members.length; i++) {
            for (let j = i + 1; j < members.length; j++) {
                const d = approxDistanceMeters(members[i], members[j]);
                if (d > maxSpan) maxSpan = d;
            }
        }
        return maxSpan;
    }

    function clusterCrossings(crossings, zoom, options = {}) {
        if (!Array.isArray(crossings) || crossings.length === 0) return [];
        const effectiveZoom = options.quantize ? quantizeZoom(zoom) : Number(zoom);
        const safeZoom = Number.isFinite(effectiveZoom) ? effectiveZoom : 14;

        const valid = crossings
            .filter(c => c && Number.isFinite(Number(c.lat)) && Number.isFinite(Number(c.lon)))
            .map(c => ({
                ...c,
                lat: Number(c.lat),
                lon: Number(c.lon)
            }))
            .sort((a, b) => memberSortKey(a).localeCompare(memberSortKey(b)));

        if (valid.length === 0) return [];

        let latSumAll = 0;
        for (const c of valid) latSumAll += c.lat;
        const meanLat = latSumAll / valid.length;
        const thresholdPx = Number.isFinite(options.thresholdPx)
            ? options.thresholdPx
            : getEffectiveClusterThresholdPx(meanLat, safeZoom);
        const thresholdSq = thresholdPx * thresholdPx;

        // Exact closest-pair agglomerative centroid clustering with per-cluster nearest-neighbor cache.
        // Terminates only when every pair of cluster centroids is >= thresholdPx apart (zero overlap).
        const nodes = valid.map((c, idx) => {
            const pt = projectToWorldPixels(c.lat, c.lon, safeZoom);
            return {
                active: true,
                id: idx,
                members: [c],
                sumX: pt.x,
                sumY: pt.y,
                sumLat: c.lat,
                sumLon: c.lon,
                x: pt.x,
                y: pt.y,
                nnIdx: -1,
                nnDistSq: Infinity
            };
        });

        function recomputeNearest(i) {
            const a = nodes[i];
            let bestIdx = -1;
            let bestDistSq = Infinity;
            for (let j = 0; j < nodes.length; j++) {
                if (j === i || !nodes[j].active) continue;
                const b = nodes[j];
                const dx = a.x - b.x;
                const dy = a.y - b.y;
                const dSq = dx * dx + dy * dy;
                if (dSq < bestDistSq) {
                    bestDistSq = dSq;
                    bestIdx = j;
                }
            }
            a.nnIdx = bestIdx;
            a.nnDistSq = bestDistSq;
        }

        for (let i = 0; i < nodes.length; i++) {
            recomputeNearest(i);
        }

        while (true) {
            let bestI = -1;
            let bestJ = -1;
            let bestDistSq = Infinity;

            for (let i = 0; i < nodes.length; i++) {
                const a = nodes[i];
                if (!a.active || a.nnIdx < 0) continue;
                if (a.nnDistSq < bestDistSq) {
                    bestDistSq = a.nnDistSq;
                    bestI = i;
                    bestJ = a.nnIdx;
                }
            }

            if (bestI < 0 || bestDistSq >= thresholdSq) break;

            // Keep lower index as target for determinism
            const keepIdx = Math.min(bestI, bestJ);
            const dropIdx = Math.max(bestI, bestJ);
            const keep = nodes[keepIdx];
            const drop = nodes[dropIdx];

            for (const member of drop.members) {
                keep.members.push(member);
            }
            keep.sumX += drop.sumX;
            keep.sumY += drop.sumY;
            keep.sumLat += drop.sumLat;
            keep.sumLon += drop.sumLon;
            const n = keep.members.length;
            keep.x = keep.sumX / n;
            keep.y = keep.sumY / n;
            drop.active = false;
            drop.nnIdx = -1;
            drop.nnDistSq = Infinity;

            recomputeNearest(keepIdx);

            for (let k = 0; k < nodes.length; k++) {
                if (k === keepIdx || !nodes[k].active) continue;
                const other = nodes[k];
                if (other.nnIdx === keepIdx || other.nnIdx === dropIdx) {
                    recomputeNearest(k);
                } else {
                    const dx = other.x - keep.x;
                    const dy = other.y - keep.y;
                    const dSq = dx * dx + dy * dy;
                    if (dSq < other.nnDistSq) {
                        other.nnDistSq = dSq;
                        other.nnIdx = keepIdx;
                    }
                }
            }
        }

        const clusters = [];
        for (const node of nodes) {
            if (!node.active) continue;
            const members = node.members.slice().sort((a, b) => {
                const pa = TYPE_PRIORITY[a.crossing_type] || 0;
                const pb = TYPE_PRIORITY[b.crossing_type] || 0;
                if (pb !== pa) return pb - pa;
                return memberSortKey(a).localeCompare(memberSortKey(b));
            });
            const count = members.length;
            const lat = node.sumLat / count;
            const lon = node.sumLon / count;
            const { dominantType, counts } = pickDominantCrossingType(members);
            const sevSummary = summarizeClusterSeverity(members);
            const idList = members.map(memberSortKey).sort();
            clusters.push({
                id: idList.join(","),
                lat,
                lon,
                count,
                isCluster: count > 1,
                crossing_type: dominantType,
                severity: sevSummary.severity,
                quality_color: sevSummary.quality_color,
                major_road_count: sevSummary.major_road_count,
                max_speed_mph: sevSummary.max_speed_mph,
                road_names: sevSummary.road_names,
                counts,
                maxSpanMeters: computeMaxSpanMeters(members),
                members
            });
        }

        clusters.sort((a, b) => a.id.localeCompare(b.id));
        return clusters;
    }

    function computeClustersSignature(clusters) {
        if (!Array.isArray(clusters) || clusters.length === 0) return "";
        return clusters.map(c => c.id).join("|");
    }

    function computeExpansionZoom(members, currentZoom, maxZoom = CONFIG.maxExpansionZoom) {
        if (!Array.isArray(members) || members.length <= 1) return null;
        if (computeMaxSpanMeters(members) < CONFIG.minSeparableSpanMeters) return null;
        const safeCurrent = Number.isFinite(Number(currentZoom)) ? Number(currentZoom) : 14;
        const startZoom = Math.min(maxZoom, Math.max(12, Math.ceil((safeCurrent + 0.25) * 4) / 4));
        for (let z = startZoom; z <= maxZoom + 1e-6; z += 0.25) {
            const result = clusterCrossings(members, z, { quantize: false });
            if (result.length > 1) {
                return Math.min(maxZoom, Math.round((z + 0.25) * 4) / 4);
            }
        }
        return null;
    }

    const api = {
        CONFIG,
        TYPE_PRIORITY,
        SEVERITY_PRIORITY,
        SEVERITY_COLORS,
        inferMemberSeverity,
        summarizeClusterSeverity,
        quantizeZoom,
        metersPerPixelAt,
        projectToWorldPixels,
        getMinScreenPx,
        getIntersectionFloorMeters,
        getEffectiveClusterThresholdPx,
        pickDominantCrossingType,
        clusterCrossings,
        computeClustersSignature,
        computeExpansionZoom
    };

    if (typeof root !== "undefined" && root) {
        root.CrossingClustering = api;
    }
    if (typeof module !== "undefined" && module.exports) {
        module.exports = api;
    }
})(typeof window !== "undefined" ? window : globalThis);
