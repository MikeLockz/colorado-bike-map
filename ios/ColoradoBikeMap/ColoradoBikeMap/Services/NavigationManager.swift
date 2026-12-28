import Foundation
import CoreLocation
import AVFoundation
import UIKit
import SwiftData

/// Represents a single maneuver instruction during active navigation.
struct Maneuver: Identifiable, Equatable {
    let id = UUID()
    let instruction: String
    let shortInstruction: String
    let distanceFromStart: Double      // Meters
    let triggerCoordinate: CLLocationCoordinate2D?
    let iconName: String               // SF Symbol name e.g. "arrow.turn.up.right"
    let distanceToNext: Double         // Meters
    let isStopArrival: Bool
    let stopNumber: Int?
    let legIndex: Int

    init(
        instruction: String,
        shortInstruction: String,
        distanceFromStart: Double,
        triggerCoordinate: CLLocationCoordinate2D?,
        iconName: String,
        distanceToNext: Double,
        isStopArrival: Bool = false,
        stopNumber: Int? = nil,
        legIndex: Int = 0
    ) {
        self.instruction = instruction
        self.shortInstruction = shortInstruction
        self.distanceFromStart = distanceFromStart
        self.triggerCoordinate = triggerCoordinate
        self.iconName = iconName
        self.distanceToNext = distanceToNext
        self.isStopArrival = isStopArrival
        self.stopNumber = stopNumber
        self.legIndex = legIndex
    }

    static func == (lhs: Maneuver, rhs: Maneuver) -> Bool {
        lhs.id == rhs.id
    }
}

/// Summary of the next upcoming named stop during active navigation.
struct NextStopSummary: Equatable {
    let remainingWaypointIndex: Int
    let stopNumber: Int
    let name: String
    let distanceMeters: Double
    let etaMinutes: Int
    let distanceString: String
}

/// Row model for the active navigation Trip Stops sheet (remaining named stops + final destination).
struct ActiveNavStopItem: Identifiable, Equatable {
    let id: String
    let visibleIndex: Int
    let remainingWaypointIndex: Int?
    let stopNumber: Int?
    let name: String
    let coordinate: CLLocationCoordinate2D
    let distanceMeters: Double
    let etaMinutes: Int
    let distanceString: String
    let isDestination: Bool
}

/// Manages active route turn guidance, voice announcements, and navigation banners.
@MainActor
@Observable
class NavigationManager: NSObject, @preconcurrency AVSpeechSynthesizerDelegate {
    var isActive: Bool = false
    var isMuted: Bool = false
    var currentManeuverIndex: Int = 0
    var maneuvers: [Maneuver] = []
    
    // Bottom bar stats
    var remainingDistanceString: String = "-- mi"
    var etaString: String = "-- min"
    var currentBannerManeuver: Maneuver?
    var distanceToNextManeuverString: String = ""

    // Multi-stop active navigation state
    var waypoints: [RouteWaypoint] = []
    var legs: [RouteLeg] = []
    var activeLegIndex: Int = 0
    var destinationCoordinate: CLLocationCoordinate2D? = nil
    var destinationName: String = "Destination"
    var nextStopSummary: NextStopSummary? = nil
    var remainingStopItems: [ActiveNavStopItem] = []
    var isUpdatingStops: Bool = false
    var stopActionError: String? = nil
    var onRouteModified: ((RouteResponse, [RouteWaypoint], CLLocationCoordinate2D?, String?) -> Void)?
    /// Injectable route fetcher for deterministic unit testing; defaults to `APIService.fetchRoute`.
    var routeFetcher: ((RouteRequest) async throws -> RouteResponse)?

    var remainingWaypoints: [RouteWaypoint] {
        guard activeLegIndex < waypoints.count else { return [] }
        return Array(waypoints[activeLegIndex...])
    }

    var remainingNamedStopCount: Int {
        remainingWaypoints.filter { $0.kind == .stop }.count
    }

    var remainingViaCount: Int {
        remainingWaypoints.filter { $0.kind == .via }.count
    }

    private var distanceToNextManeuverMeters: Double? = nil
    private var isOffRoute: Bool = false
    private var offRouteCount: Int = 0
    private var isRerouting: Bool = false
    private var rerouteWeights: [String: Double] = [:]
    private var rerouteOffsets: [String: Double]? = nil
    private var routeRegion: String = "boulder"
    var routeCoords: [CLLocationCoordinate2D] = []
    var segments: [RouteSegment] = []
    private var cumulativeCoordDistances: [Double] = []
    private var legCoordRanges: [(startIdx: Int, endIdx: Int)] = []
    private var legCumulativeEndMeters: [Double] = []
    private var lastKnownTraversedMeters: Double = 0.0
    private var lastKnownLocation: CLLocation? = nil
    private var announcedStopLegs = Set<Int>()
    private let speechSynthesizer = AVSpeechSynthesizer()
    private var currentUtterance: AVSpeechUtterance?
    
    // Telemetry properties
    private var activeRouteId: String? = nil
    private var lastLoggedLocation: CLLocation? = nil
    private var lastLoggedTime: Date? = nil
    private let apiService = APIService()
    
    // Local persistence properties
    private var modelContext: ModelContext? = nil
    private var localTicksCache: [NavigationTickRequest] = []
    private var localStartRequest: NavigationStartRequest? = nil
    private var routeGeojsonString: String? = nil
    private var startedAtString: String? = nil
    private var idleAnchorLocation: CLLocation? = nil
    
    // Proximity triggers to prevent repeating announcements
    private var announcedPre = Set<Int>()
    private var announcedConfirm = Set<Int>()
    
    private let preAnnounceDistance: Double = 200.0 // meters (~650 ft)
    private let confirmDistance: Double = 30.0     // meters (~100 ft)
    private let passedManeuverDistance: Double = 20.0
    private let stopArrivalRadiusMeters: Double = 45.0
    private let casualSpeedMps = 4.47              // 10 mph in meters/second

    override init() {
        super.init()
        speechSynthesizer.delegate = self
    }

    private var isSyncActive: Bool {
        let hasToken = AuthSessionStore.shared.isAuthenticated
        let isSyncEnabled = UserDefaults.standard.object(forKey: "cloud_sync_enabled") as? Bool ?? true
        return hasToken && isSyncEnabled
    }

    func start(
        segments: [RouteSegment],
        modelContext: ModelContext,
        region: String = "boulder",
        startNearName: String? = nil,
        endNearName: String? = nil,
        destinationName: String? = nil,
        weights: [String: Double] = [:],
        offsets: [String: Double]? = nil,
        waypoints: [RouteWaypoint] = [],
        legs: [RouteLeg] = [],
        destinationCoordinate: CLLocationCoordinate2D? = nil,
        onRouteModified: ((RouteResponse, [RouteWaypoint], CLLocationCoordinate2D?, String?) -> Void)? = nil
    ) {
        guard !segments.isEmpty else { return }

        self.modelContext = modelContext
        self.waypoints = Array(waypoints.prefix(MapViewModel.maxWaypoints))
        self.legs = legs
        self.activeLegIndex = 0
        self.announcedStopLegs.removeAll()
        self.stopActionError = nil
        self.isUpdatingStops = false
        self.onRouteModified = onRouteModified

        let resolvedDestinationName = destinationName?.trimmingCharacters(in: .whitespacesAndNewlines)
        let endPointName: String
        if let resolvedDestinationName, !resolvedDestinationName.isEmpty {
            endPointName = resolvedDestinationName
        } else {
            endPointName = segments.last?.name ?? "Destination"
        }
        self.destinationName = endPointName

        rebuildRouteGeometry(segments: segments, legs: legs, waypoints: self.waypoints)
        self.destinationCoordinate = destinationCoordinate ?? routeCoords.last
        self.currentManeuverIndex = 0
        self.announcedPre.removeAll()
        self.announcedConfirm.removeAll()
        self.isActive = true
        self.rerouteWeights = weights
        self.rerouteOffsets = offsets
        self.routeRegion = region
        self.offRouteCount = 0
        self.isRerouting = false
        self.lastKnownTraversedMeters = 0.0
        self.lastKnownLocation = nil
        
        let now = Date()
        let isoFormatter = ISO8601DateFormatter()
        self.startedAtString = isoFormatter.string(from: now)
        self.activeRouteId = UUID().uuidString
        
        // Prevent screen sleep during navigation
        Task { @MainActor in
            UIApplication.shared.isIdleTimerDisabled = true
        }
        
        speak("Starting navigation to destination. Stay safe.")
        updateOverlay(distanceFromStart: 0)
        refreshStopSummaries(traversedMeters: 0)
        sendWatchSnapshot(force: true)
        
        // Setup battery monitoring
        Task { @MainActor in
            UIDevice.current.isBatteryMonitoringEnabled = true
        }
        
        // Prepare start request
        let startLat = segments.first?.coords.first?.first ?? 0.0
        let startLon = segments.first?.coords.first?.last ?? 0.0
        
        let lastSegment = segments.last
        let lastCoord = lastSegment?.coords.last
        let endLat = self.destinationCoordinate?.latitude ?? lastCoord?.first ?? 0.0
        let endLon = self.destinationCoordinate?.longitude ?? lastCoord?.last ?? 0.0
        
        let totalLength = segments.reduce(0.0) { $0 + $1.length }
        let estTime = totalLength / casualSpeedMps
        
        let features = segments.map { seg -> GeoJSONFeature in
            let geoJSONCoordinates = seg.coords.map { [$0[1], $0[0]] }
            let geometry = GeoJSONGeometry(type: "LineString", coordinates: [geoJSONCoordinates])
            let props = [
                "name": seg.name,
                "type": seg.type,
                "length": String(seg.length)
            ]
            return GeoJSONFeature(type: "Feature", geometry: geometry, properties: props)
        }
        let geojson = GeoJSONFeatureCollection(type: "FeatureCollection", features: features)
        
        let startReq = NavigationStartRequest(
            region: region,
            displayName: nil,
            notes: nil,
            startLat: startLat,
            startLon: startLon,
            endLat: endLat,
            endLon: endLon,
            startPointName: "Start Point",
            endPointName: endPointName,
            startNearName: Self.persistableNearName(startNearName),
            endNearName: Self.persistableNearName(endNearName),
            routeGeojson: geojson,
            totalLengthMeters: totalLength,
            totalEstimatedTimeSeconds: estTime,
            deviceType: "ios",
            weights: weights,
            waypoints: self.waypoints.isEmpty ? nil : self.waypoints
        )
        
        self.localStartRequest = startReq
        self.localTicksCache.removeAll()
        self.idleAnchorLocation = CLLocation(latitude: startLat, longitude: startLon)
        
        // Save GeoJSON string representation
        let encoder = JSONEncoder()
        if let geojsonData = try? encoder.encode(geojson),
           let geojsonStr = String(data: geojsonData, encoding: .utf8) {
            self.routeGeojsonString = geojsonStr
        }
        
        if isSyncActive {
            Task {
                do {
                    let rId = try await apiService.startNavigation(request: startReq)
                    await MainActor.run {
                        self.activeRouteId = rId
                        self.lastLoggedTime = Date()
                        print("[NavigationManager] Telemetry route started remotely: \(rId)")
                    }
                } catch {
                    print("[NavigationManager] Failed to start telemetry route remotely: \(error.localizedDescription)")
                    if case APIError.unauthorized = error {
                        NotificationCenter.default.post(name: NSNotification.Name("AuthenticationExpired"), object: nil)
                    }
                    // Fall back to local ID if API fails
                    await MainActor.run {
                        self.activeRouteId = UUID().uuidString
                        self.lastLoggedTime = Date()
                    }
                }
            }
        } else {
            self.lastLoggedTime = Date()
            print("[NavigationManager] Navigation session starting locally (Cloud Sync is disabled or guest).")
        }
        Task {
            await apiService.sendRouteAnalyticsEvent(RouteAnalyticsEventRequest(
                eventType: "navigation_started",
                routeType: "dynamic",
                routeId: activeRouteId,
                startLat: startLat,
                startLon: startLon,
                endLat: endLat,
                endLon: endLon,
                waypointCount: self.waypoints.count,
                totalLengthMeters: totalLength,
                totalWeight: nil,
                segmentCount: segments.count,
                startPointName: "Start Point",
                endPointName: endPointName,
                weights: weights,
                offsets: offsets,
                source: "ios",
                clientSessionId: apiService.analyticsSessionId,
                metadata: [
                    "sync_active": String(isSyncActive),
                    "total_estimated_time_seconds": String(estTime)
                ]
            ))
        }
    }

    func stop() {
        isActive = false
        distanceToNextManeuverMeters = nil
        isOffRoute = false
        offRouteCount = 0
        isRerouting = false
        currentBannerManeuver = nil
        
        // Re-enable screen sleep
        Task { @MainActor in
            UIApplication.shared.isIdleTimerDisabled = false
        }
        
        speak("Navigation ended.")
        
        guard let rId = activeRouteId else {
            sendWatchSnapshot(
                status: .ended,
                instruction: "Navigation ended",
                iconName: "xmark.circle",
                force: true
            )
            return
        }
        
        let now = Date()
        let isoFormatter = ISO8601DateFormatter()
        let endedAtStr = isoFormatter.string(from: now)
        
        var status = "cancelled"
        var finalLat: Double? = nil
        var finalLon: Double? = nil
        
        if let currentLoc = lastLoggedLocation {
            finalLat = currentLoc.coordinate.latitude
            finalLon = currentLoc.coordinate.longitude
            if let dest = routeCoords.last {
                let destLoc = CLLocation(latitude: dest.latitude, longitude: dest.longitude)
                let dist = currentLoc.distance(from: destLoc)
                if dist <= 50.0 {
                    status = "completed"
                }
            }
        }
        
        // 1. Calculate actual distance and duration locally with the shared filter.
        let metricSummary = NavigationMetricFilter.summarize(localTicksCache)
        let actualDistance = metricSummary.distanceMeters
        let actualDuration = metricSummary.durationSeconds

        let avgSpeed = actualDuration > 0 ? (actualDistance / actualDuration) : 0.0
        
        // 2. Save locally to SwiftData
        if let startReq = localStartRequest, let context = modelContext {
            let currentUserId = AuthSessionStore.shared.userId
            let localRoute = LocalRoute(
                id: rId,
                serverId: isSyncActive ? rId : nil,
                displayName: startReq.displayName,
                notes: startReq.notes,
                startPointName: startReq.startPointName,
                endPointName: startReq.endPointName,
                startNearName: startReq.startNearName,
                endNearName: startReq.endNearName,
                startLat: startReq.startLat,
                startLon: startReq.startLon,
                endLat: startReq.endLat,
                endLon: startReq.endLon,
                region: startReq.region,
                totalLengthMeters: startReq.totalLengthMeters,
                totalEstimatedTimeSeconds: startReq.totalEstimatedTimeSeconds,
                status: status,
                startedAt: startedAtString ?? endedAtStr,
                endedAt: endedAtStr,
                endedLat: finalLat,
                endedLon: finalLon,
                actualDistanceMeters: actualDistance,
                actualDurationSeconds: actualDuration,
                averageSpeed: avgSpeed,
                deviceType: "ios",
                weights: startReq.weights,
                userId: currentUserId,
                synced: false, // Save as unsynced initially so background endNavigation can run/retry safely
                routeGeojson: routeGeojsonString
            )
            
            // Insert ticks associated with the route
            for (idx, t) in localTicksCache.enumerated() {
                let tickModel = LocalNavigationTick(
                    id: "\(rId)-\(idx)",
                    lat: t.lat,
                    lon: t.lon,
                    speed: t.speed,
                    direction: t.direction,
                    accuracy: t.accuracy,
                    altitude: t.altitude,
                    timestamp: t.timestamp,
                    batteryLevel: t.batteryLevel,
                    route: localRoute
                )
                context.insert(tickModel)
            }
            
            do {
                context.insert(localRoute)
                try context.save()
                print("[NavigationManager] Session successfully saved locally to SwiftData: \(rId)")
            } catch {
                print("[NavigationManager] SwiftData save error: \(error.localizedDescription)")
            }
        }
        
        // 3. Close the telemetry session on the server if sync is active
        // Fire the notification immediately so the UI transitions without waiting for the network
        NotificationCenter.default.post(name: NSNotification.Name("TelemetryRouteEnded"), object: rId)

        if isSyncActive {
            let endReq = NavigationEndRequest(
                status: status,
                endedLat: finalLat,
                endedLon: finalLon,
                endedAt: endedAtStr,
                ticks: localTicksCache
            )
            
            Task {
                do {
                    try await apiService.endNavigation(routeId: rId, request: endReq)
                    print("[NavigationManager] Telemetry route closed remotely successfully.")

                    // Mark as synced locally
                    await MainActor.run {
                        if let context = modelContext {
                            let descriptor = FetchDescriptor<LocalRoute>()
                            if let localRoute = try? context.fetch(descriptor).first(where: { $0.id == rId }) {
                                localRoute.synced = true
                                try? context.save()
                                print("[NavigationManager] Marked route \(rId) as synced locally.")
                            }
                        }
                    }
                } catch {
                    print("[NavigationManager] Failed to end telemetry route remotely: \(error.localizedDescription). Leaving unsynced for future sync retry.")
                    if case APIError.unauthorized = error {
                        NotificationCenter.default.post(name: NSNotification.Name("AuthenticationExpired"), object: nil)
                    }
                }
            }
        }

        if let startReq = localStartRequest {
            Task {
                await apiService.sendRouteAnalyticsEvent(RouteAnalyticsEventRequest(
                    eventType: "navigation_ended",
                    routeType: "dynamic",
                    routeId: rId,
                    startLat: startReq.startLat,
                    startLon: startReq.startLon,
                    endLat: startReq.endLat,
                    endLon: startReq.endLon,
                    waypointCount: self.waypoints.count,
                    totalLengthMeters: startReq.totalLengthMeters,
                    totalWeight: nil,
                    segmentCount: segments.count,
                    startPointName: startReq.startPointName,
                    endPointName: startReq.endPointName,
                    weights: startReq.weights,
                    offsets: rerouteOffsets,
                    source: "ios",
                    clientSessionId: apiService.analyticsSessionId,
                    metadata: [
                        "status": status,
                        "actual_distance_meters": String(actualDistance),
                        "actual_duration_seconds": String(actualDuration),
                        "tick_count": String(localTicksCache.count),
                        "sync_active": String(isSyncActive)
                    ]
                ))
            }
        }

        sendWatchSnapshot(
            status: status == "completed" ? .arrived : .ended,
            instruction: status == "completed" ? "Arrived at destination" : "Navigation ended",
            iconName: status == "completed" ? "mappin.and.ellipse" : "xmark.circle",
            force: true
        )
        
        // Cleanup local states
        activeRouteId = nil
        lastLoggedLocation = nil
        lastLoggedTime = nil
        localStartRequest = nil
        routeGeojsonString = nil
        startedAtString = nil
        localTicksCache.removeAll()
        idleAnchorLocation = nil
        maneuvers.removeAll()
        routeCoords.removeAll()
        segments.removeAll()
        waypoints.removeAll()
        legs.removeAll()
        activeLegIndex = 0
        destinationCoordinate = nil
        destinationName = "Destination"
        nextStopSummary = nil
        remainingStopItems.removeAll()
        isUpdatingStops = false
        stopActionError = nil
        cumulativeCoordDistances.removeAll()
        legCoordRanges.removeAll()
        legCumulativeEndMeters.removeAll()
        lastKnownTraversedMeters = 0.0
        lastKnownLocation = nil
        announcedStopLegs.removeAll()
        onRouteModified = nil
        distanceToNextManeuverMeters = nil
        isOffRoute = false
    }

    func toggleMute() {
        isMuted.toggle()
        if !isMuted {
            speak("Voice guidance unmuted.")
        }
    }

    /// Primary navigation tick invoked when GPS location updates.
    func updateLocation(_ location: CLLocation) {
        guard isActive, !routeCoords.isEmpty else { return }
        lastKnownLocation = location

        // Project onto active leg window (prevents out-and-back early jumps)
        let userCoord = location.coordinate
        let (traversedMeters, minDistance) = snapToActiveRoute(userCoord)
        lastKnownTraversedMeters = traversedMeters

        // Off-route detection with debounce
        isOffRoute = minDistance > 50.0
        if isOffRoute {
            offRouteCount += 1
            if offRouteCount >= 4 && !isRerouting && !isUpdatingStops {
                triggerReroute(from: location)
            }
        } else {
            offRouteCount = 0
        }

        // Advance active leg when rider reaches a waypoint or passes the leg boundary
        advanceActiveLegIfNeeded(location: location, traversedMeters: traversedMeters)

        // Calculate progress along route
        let totalMeters = max(calculateTotalRouteDistance(), cumulativeCoordDistances.last ?? 0.0)
        let remainingMeters = max(0.0, totalMeters - traversedMeters)
        
        // Update remaining stats
        let miles = remainingMeters / 1609.34
        remainingDistanceString = String(format: "%.1f mi", miles)
        
        let remainingMinutes = Int(ceil(remainingMeters / casualSpeedMps / 60.0))
        etaString = "\(remainingMinutes) min"

        // Update upcoming stop summary & Trip Stops list
        refreshStopSummaries(traversedMeters: traversedMeters)

        // Check route progress to maneuvers
        checkManeuversProgress(traversedMeters: traversedMeters)
        sendWatchSnapshot()

        if shouldEndForIdle(location) {
            speak("Navigation ended after a long idle stop.")
            stop()
            return
        }
        
        // Log telemetry tick
        logLocationTick(location)
    }

    private func advanceActiveLegIfNeeded(location: CLLocation, traversedMeters: Double) {
        while activeLegIndex < waypoints.count {
            let wp = waypoints[activeLegIndex]
            let wpLoc = CLLocation(latitude: wp.lat, longitude: wp.lon)
            let distToWp = location.distance(from: wpLoc)
            let legEnd = activeLegIndex < legCumulativeEndMeters.count
                ? legCumulativeEndMeters[activeLegIndex]
                : Double.infinity

            if distToWp <= stopArrivalRadiusMeters || traversedMeters >= legEnd + passedManeuverDistance {
                let passedIdx = activeLegIndex
                activeLegIndex += 1
                if wp.kind == .stop && !announcedStopLegs.contains(passedIdx) {
                    announcedStopLegs.insert(passedIdx)
                    let label = wp.name.trimmingCharacters(in: .whitespacesAndNewlines)
                    let stopTitle = label.isEmpty ? "stop" : label
                    let nextTitle = nextTargetLabelAfterCurrentLeg()
                    speak("Arrived at \(stopTitle). Continuing to \(nextTitle).")
                }
            } else {
                break
            }
        }
    }

    private func nextTargetLabelAfterCurrentLeg() -> String {
        for wp in remainingWaypoints where wp.kind == .stop {
            let trimmed = wp.name.trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? "next stop" : trimmed
        }
        let dest = destinationName.trimmingCharacters(in: .whitespacesAndNewlines)
        return dest.isEmpty ? "destination" : dest
    }

    private func refreshStopSummaries(traversedMeters: Double) {
        let totalMeters = max(calculateTotalRouteDistance(), cumulativeCoordDistances.last ?? 0.0)
        var items: [ActiveNavStopItem] = []
        var nextStop: NextStopSummary? = nil
        var displayStopNumber = 0

        for (remIdx, wp) in remainingWaypoints.enumerated() where wp.kind == .stop {
            displayStopNumber += 1
            let absoluteLegIdx = activeLegIndex + remIdx
            let targetMeters = absoluteLegIdx < legCumulativeEndMeters.count
                ? legCumulativeEndMeters[absoluteLegIdx]
                : totalMeters
            let dist = max(0.0, targetMeters - traversedMeters)
            let mins = max(1, Int(ceil(dist / casualSpeedMps / 60.0)))
            let distStr = formatDistanceShort(dist)
            let trimmed = wp.name.trimmingCharacters(in: .whitespacesAndNewlines)
            let label = trimmed.isEmpty ? "Stop \(displayStopNumber)" : trimmed

            if nextStop == nil {
                nextStop = NextStopSummary(
                    remainingWaypointIndex: remIdx,
                    stopNumber: displayStopNumber,
                    name: label,
                    distanceMeters: dist,
                    etaMinutes: mins,
                    distanceString: distStr
                )
            }

            items.append(ActiveNavStopItem(
                id: "stop-\(remIdx)-\(wp.lat)-\(wp.lon)",
                visibleIndex: items.count,
                remainingWaypointIndex: remIdx,
                stopNumber: displayStopNumber,
                name: label,
                coordinate: wp.coordinate,
                distanceMeters: dist,
                etaMinutes: mins,
                distanceString: distStr,
                isDestination: false
            ))
        }

        if let destCoord = destinationCoordinate ?? routeCoords.last {
            let dist = max(0.0, totalMeters - traversedMeters)
            let mins = max(1, Int(ceil(dist / casualSpeedMps / 60.0)))
            let destLabel = destinationName.trimmingCharacters(in: .whitespacesAndNewlines)
            items.append(ActiveNavStopItem(
                id: "dest-\(destCoord.latitude)-\(destCoord.longitude)",
                visibleIndex: items.count,
                remainingWaypointIndex: nil,
                stopNumber: nil,
                name: destLabel.isEmpty ? "Destination" : destLabel,
                coordinate: destCoord,
                distanceMeters: dist,
                etaMinutes: mins,
                distanceString: formatDistanceShort(dist),
                isDestination: true
            ))
        }

        nextStopSummary = nextStop
        remainingStopItems = items
    }

    private func shouldEndForIdle(_ location: CLLocation) -> Bool {
        guard location.horizontalAccuracy <= NavigationMetricFilter.maxAccuracyMeters else {
            return false
        }

        guard let anchor = idleAnchorLocation else {
            idleAnchorLocation = location
            return false
        }

        if location.distance(from: anchor) > NavigationMetricFilter.stationaryRadiusMeters {
            idleAnchorLocation = location
            return false
        }

        return NavigationMetricFilter.shouldAutoEndForIdle(anchor: anchor, current: location)
    }

    private func checkManeuversProgress(traversedMeters: Double) {
        guard currentManeuverIndex < maneuvers.count else { return }

        let lastIndex = maneuvers.count - 1
        while currentManeuverIndex < lastIndex,
              traversedMeters >= maneuvers[currentManeuverIndex].distanceFromStart + passedManeuverDistance {
            currentManeuverIndex += 1
        }

        // Update banner text & distance label
        let currentManeuver = maneuvers[currentManeuverIndex]
        let distanceToTrigger = max(0.0, currentManeuver.distanceFromStart - traversedMeters)
        currentBannerManeuver = currentManeuver
        distanceToNextManeuverMeters = currentManeuverIndex == 0 ? nil : distanceToTrigger
        distanceToNextManeuverString = currentManeuverIndex == 0 ? "" : formatDistanceShort(distanceToTrigger)

        guard currentManeuverIndex > 0 else { return }

        // Trigger announcements
        let idx = currentManeuverIndex
        if distanceToTrigger <= preAnnounceDistance, !announcedPre.contains(idx) {
            announcedPre.insert(idx)
            let feet = Int(round(distanceToTrigger * 3.28084 / 50.0) * 50.0)
            speak("In \(feet) feet, \(currentManeuver.instruction)")
        }

        if distanceToTrigger <= confirmDistance, !announcedConfirm.contains(idx) {
            announcedConfirm.insert(idx)
            speak("\(currentManeuver.instruction) now.")
        }
    }

    private func speak(_ text: String) {
        guard !isMuted else { return }
        
        // Prevent speech synthesis hangs in simulator unit/UI test environments
        let env = ProcessInfo.processInfo.environment
        let isTesting = env.keys.contains { $0.contains("XCTest") || $0.contains("XCInject") } || NSClassFromString("XCTestCase") != nil
        guard !isTesting else { return }
        
        let utterance = AVSpeechUtterance(string: text)
        utterance.voice = AVSpeechSynthesisVoice(language: "en-US")
        utterance.rate = AVSpeechUtteranceDefaultSpeechRate

        do {
            let audioSession = AVAudioSession.sharedInstance()
            try audioSession.setCategory(
                .playback,
                mode: .voicePrompt,
                options: [.duckOthers, .interruptSpokenAudioAndMixWithOthers]
            )
            try audioSession.setActive(true)
        } catch {
            print("[NavigationManager] Failed to activate voice prompt audio session: \(error.localizedDescription)")
        }
        
        // Stop current speaking and start new announcement
        currentUtterance = utterance
        if speechSynthesizer.isSpeaking {
            speechSynthesizer.stopSpeaking(at: .immediate)
        }
        speechSynthesizer.speak(utterance)
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        finishVoicePrompt(for: utterance)
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        finishVoicePrompt(for: utterance)
    }

    private func finishVoicePrompt(for utterance: AVSpeechUtterance) {
        guard utterance === currentUtterance else { return }
        currentUtterance = nil

        do {
            try AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        } catch {
            print("[NavigationManager] Failed to deactivate voice prompt audio session: \(error.localizedDescription)")
        }
    }

    private func updateOverlay(distanceFromStart: Double) {
        if maneuvers.isEmpty { return }
        currentBannerManeuver = maneuvers.first
        distanceToNextManeuverMeters = nil
        distanceToNextManeuverString = ""
    }

    private func fetchRouteForNavigation(_ request: RouteRequest) async throws -> RouteResponse {
        if let routeFetcher {
            return try await routeFetcher(request)
        }
        return try await apiService.fetchRoute(request: request)
    }

    private func triggerReroute(from location: CLLocation) {
        guard let destCoord = destinationCoordinate ?? routeCoords.last else { return }
        isRerouting = true
        offRouteCount = 0
        speak("Rerouting.")
        sendWatchSnapshot(status: .offRoute, instruction: "Rerouting...", force: true)

        let pendingWaypoints = remainingWaypoints
        let request = RouteRequest(
            region: routeRegion,
            startLat: location.coordinate.latitude,
            startLon: location.coordinate.longitude,
            endLat: destCoord.latitude,
            endLon: destCoord.longitude,
            waypoints: pendingWaypoints,
            weights: rerouteWeights,
            offsets: rerouteOffsets
        )

        Task {
            do {
                let response = try await fetchRouteForNavigation(request)
                await MainActor.run {
                    self.applyReroute(
                        response,
                        updatedWaypoints: pendingWaypoints,
                        updatedDestination: destCoord,
                        updatedDestinationName: self.destinationName,
                        announcement: "Route updated."
                    )
                }
            } catch {
                await MainActor.run {
                    self.isRerouting = false
                    print("[NavigationManager] Reroute failed: \(error.localizedDescription)")
                }
            }
        }
    }

    /// Google Maps–style mid-ride stop insertion: inserts `stop` as the NEXT immediate stop (index 0 of remaining waypoints) and reroutes live.
    @discardableResult
    func addNextStop(_ stop: RouteWaypoint, from currentLocation: CLLocation? = nil) async -> Bool {
        guard isActive, let destCoord = destinationCoordinate ?? routeCoords.last else { return false }
        let currentRemaining = remainingWaypoints
        guard currentRemaining.count < MapViewModel.maxWaypoints else {
            stopActionError = "Maximum of \(MapViewModel.maxWaypoints) stops reached."
            return false
        }
        guard let origin = currentLocation?.coordinate ?? lastKnownLocation?.coordinate ?? routeCoords.first else {
            return false
        }

        let namedStop = RouteWaypoint(
            lat: stop.lat,
            lon: stop.lon,
            name: stop.name,
            kind: .stop
        )
        let updatedWaypoints = [namedStop] + currentRemaining
        let label = namedStop.name.trimmingCharacters(in: .whitespacesAndNewlines)
        let announcement = label.isEmpty ? "Added next stop. Route updated." : "Added stop: \(label). Route updated."
        return await rerouteWithStops(
            origin: origin,
            waypoints: updatedWaypoints,
            destination: destCoord,
            destinationName: destinationName,
            announcement: announcement
        )
    }

    /// Removes/skips a remaining waypoint at `remainingIndex` and reroutes live.
    @discardableResult
    func removeRemainingWaypoint(at remainingIndex: Int, from currentLocation: CLLocation? = nil) async -> Bool {
        guard isActive, let destCoord = destinationCoordinate ?? routeCoords.last else { return false }
        var updatedWaypoints = remainingWaypoints
        guard updatedWaypoints.indices.contains(remainingIndex) else { return false }
        guard let origin = currentLocation?.coordinate ?? lastKnownLocation?.coordinate ?? routeCoords.first else {
            return false
        }

        updatedWaypoints.remove(at: remainingIndex)
        return await rerouteWithStops(
            origin: origin,
            waypoints: updatedWaypoints,
            destination: destCoord,
            destinationName: destinationName,
            announcement: "Stop removed. Route updated."
        )
    }

    /// One-tap Skip for the next upcoming named stop.
    @discardableResult
    func skipNextNamedStop(from currentLocation: CLLocation? = nil) async -> Bool {
        guard let next = nextStopSummary else { return false }
        return await removeRemainingWaypoint(at: next.remainingWaypointIndex, from: currentLocation)
    }

    /// Reorders the unified upcoming stops list `[Remaining Named Stops..., Destination]`.
    /// Clears all `.via` shaping points (Google Maps behavior) and reroutes live.
    @discardableResult
    func reorderRemainingStops(
        fromVisibleIndex: Int,
        toVisibleIndex: Int,
        from currentLocation: CLLocation? = nil
    ) async -> Bool {
        guard isActive, let destCoord = destinationCoordinate ?? routeCoords.last else { return false }
        guard let origin = currentLocation?.coordinate ?? lastKnownLocation?.coordinate ?? routeCoords.first else {
            return false
        }

        struct NavSlot {
            let coord: CLLocationCoordinate2D
            let name: String
        }

        var unified: [NavSlot] = remainingWaypoints
            .filter { $0.kind == .stop }
            .map { NavSlot(coord: $0.coordinate, name: $0.name) }
        unified.append(NavSlot(coord: destCoord, name: destinationName))

        guard fromVisibleIndex != toVisibleIndex,
              unified.indices.contains(fromVisibleIndex),
              unified.indices.contains(toVisibleIndex) else {
            return false
        }

        let moved = unified.remove(at: fromVisibleIndex)
        unified.insert(moved, at: toVisibleIndex)

        guard let newDest = unified.last else { return false }
        let newWaypoints: [RouteWaypoint] = unified.dropLast().map {
            RouteWaypoint(coordinate: $0.coord, name: $0.name, kind: .stop)
        }

        return await rerouteWithStops(
            origin: origin,
            waypoints: newWaypoints,
            destination: newDest.coord,
            destinationName: newDest.name,
            announcement: "Stops reordered. Route updated."
        )
    }

    private func rerouteWithStops(
        origin: CLLocationCoordinate2D,
        waypoints updatedWaypoints: [RouteWaypoint],
        destination updatedDest: CLLocationCoordinate2D,
        destinationName updatedDestName: String,
        announcement: String
    ) async -> Bool {
        isUpdatingStops = true
        stopActionError = nil
        defer { isUpdatingStops = false }

        let request = RouteRequest(
            region: routeRegion,
            startLat: origin.latitude,
            startLon: origin.longitude,
            endLat: updatedDest.latitude,
            endLon: updatedDest.longitude,
            waypoints: updatedWaypoints,
            weights: rerouteWeights,
            offsets: rerouteOffsets
        )

        do {
            let response = try await fetchRouteForNavigation(request)
            guard !response.segments.isEmpty else {
                stopActionError = "Could not build route for updated stops."
                return false
            }
            applyReroute(
                response,
                updatedWaypoints: updatedWaypoints,
                updatedDestination: updatedDest,
                updatedDestinationName: updatedDestName,
                announcement: announcement
            )
            return true
        } catch {
            stopActionError = error.localizedDescription
            return false
        }
    }

    private func applyReroute(
        _ response: RouteResponse,
        updatedWaypoints: [RouteWaypoint],
        updatedDestination: CLLocationCoordinate2D,
        updatedDestinationName: String,
        announcement: String
    ) {
        let newSegments = response.segments
        guard !newSegments.isEmpty else { isRerouting = false; return }
        waypoints = updatedWaypoints
        legs = response.legs ?? []
        activeLegIndex = 0
        announcedStopLegs.removeAll()
        destinationCoordinate = updatedDestination
        destinationName = updatedDestinationName
        rebuildRouteGeometry(segments: newSegments, legs: legs, waypoints: waypoints)
        currentManeuverIndex = 0
        announcedPre.removeAll()
        announcedConfirm.removeAll()
        isOffRoute = false
        offRouteCount = 0
        isRerouting = false
        lastKnownTraversedMeters = 0.0
        distanceToNextManeuverMeters = nil
        let totalMeters = max(calculateTotalRouteDistance(), cumulativeCoordDistances.last ?? 0.0)
        remainingDistanceString = String(format: "%.1f mi", totalMeters / 1609.34)
        etaString = "\(Int(ceil(totalMeters / casualSpeedMps / 60.0))) min"
        updateOverlay(distanceFromStart: 0)
        refreshStopSummaries(traversedMeters: 0)
        sendWatchSnapshot(force: true)
        speak(announcement)
        onRouteModified?(response, updatedWaypoints, updatedDestination, updatedDestinationName)
        NotificationCenter.default.post(name: NSNotification.Name("RouteRerouted"), object: response)
    }

    private func sendWatchSnapshot(
        status overrideStatus: WatchNavigationStatus? = nil,
        instruction overrideInstruction: String? = nil,
        iconName overrideIconName: String? = nil,
        force: Bool = false
    ) {
        let maneuver = currentBannerManeuver
        let status: WatchNavigationStatus
        if let overrideStatus {
            status = overrideStatus
        } else if !isActive {
            status = .inactive
        } else if isOffRoute {
            status = .offRoute
        } else {
            status = .navigating
        }

        let instruction: String
        switch status {
        case .inactive:
            instruction = "Start navigation on iPhone"
        case .offRoute:
            instruction = "Off route. Check iPhone."
        default:
            instruction = overrideInstruction ?? maneuver?.instruction ?? "Preparing navigation..."
        }

        let snapshot = WatchNavigationSnapshot(
            routeId: activeRouteId,
            status: status,
            instruction: instruction,
            maneuverIconName: overrideIconName ?? maneuver?.iconName ?? "location.fill",
            distanceToManeuverMeters: status == .navigating ? distanceToNextManeuverMeters : nil,
            remainingDistanceText: isActive ? remainingDistanceString : nil,
            etaText: isActive ? etaString : nil,
            updatedAt: Date()
        )

        WatchNavigationBridge.shared.send(snapshot, force: force)
    }

    // MARK: - Helpers

    private func rebuildRouteGeometry(
        segments newSegments: [RouteSegment],
        legs newLegs: [RouteLeg],
        waypoints currentWaypoints: [RouteWaypoint]
    ) {
        self.segments = newSegments

        let legCount = max(currentWaypoints.count + 1, newLegs.count)
        var coords: [CLLocationCoordinate2D] = []
        var ranges: [(startIdx: Int, endIdx: Int)] = []
        var legStartMap: [Int: Int] = [:]
        var legEndMap: [Int: Int] = [:]
        var legDistanceTotals = Array(repeating: 0.0, count: legCount)

        for (segIdx, segment) in newSegments.enumerated() {
            let legIdx: Int
            if let explicit = segment.legIndex {
                legIdx = max(0, min(explicit, legCount - 1))
            } else if let matchedLeg = newLegs.first(where: { segIdx >= $0.segmentStart && segIdx < $0.segmentEnd }) {
                legIdx = max(0, min(matchedLeg.legIndex, legCount - 1))
            } else {
                legIdx = 0
            }

            legDistanceTotals[legIdx] += segment.length

            if legStartMap[legIdx] == nil {
                legStartMap[legIdx] = max(0, coords.isEmpty ? 0 : coords.count - 1)
            }

            for c in segment.clCoordinates {
                if let last = coords.last,
                   last.latitude == c.latitude && last.longitude == c.longitude {
                    continue
                }
                coords.append(c)
            }
            if !coords.isEmpty {
                legEndMap[legIdx] = coords.count - 1
            }
        }

        self.routeCoords = coords

        // Build cumulative geodesic distances along flattened coordinates
        var cumDists: [Double] = []
        cumDists.reserveCapacity(coords.count)
        var running = 0.0
        for idx in coords.indices {
            if idx > 0 {
                let p1 = CLLocation(latitude: coords[idx - 1].latitude, longitude: coords[idx - 1].longitude)
                let p2 = CLLocation(latitude: coords[idx].latitude, longitude: coords[idx].longitude)
                running += p1.distance(from: p2)
            }
            cumDists.append(running)
        }
        self.cumulativeCoordDistances = cumDists

        // Build per-leg vertex index ranges and cumulative leg end meters
        var lastEndIdx = 0
        for legIdx in 0..<legCount {
            let sIdx = legStartMap[legIdx] ?? lastEndIdx
            let eIdx = legEndMap[legIdx] ?? max(sIdx, coords.count - 1)
            ranges.append((startIdx: sIdx, endIdx: eIdx))
            lastEndIdx = eIdx
        }
        self.legCoordRanges = ranges

        var cumLegEnds: [Double] = []
        var legAccum = 0.0
        for legIdx in 0..<legCount {
            if let legMeta = newLegs.first(where: { $0.legIndex == legIdx }) {
                legAccum += legMeta.distanceMeters
            } else {
                legAccum += legDistanceTotals[legIdx]
            }
            cumLegEnds.append(legAccum)
        }
        self.legCumulativeEndMeters = cumLegEnds

        self.maneuvers = buildManeuvers(from: newSegments, waypoints: currentWaypoints, legs: newLegs)
    }

    private func snapToActiveRoute(_ userCoord: CLLocationCoordinate2D) -> (traversedMeters: Double, minDistance: Double) {
        guard routeCoords.count >= 2 else {
            guard let first = routeCoords.first else { return (0.0, Double.infinity) }
            let d = CLLocation(latitude: userCoord.latitude, longitude: userCoord.longitude)
                .distance(from: CLLocation(latitude: first.latitude, longitude: first.longitude))
            return (0.0, d)
        }

        // First search within the active leg and immediate next leg (prevents early jumps on out-and-back/loop routes)
        if !legCoordRanges.isEmpty {
            let clampedActive = max(0, min(activeLegIndex, legCoordRanges.count - 1))
            let nextLeg = min(clampedActive + 1, legCoordRanges.count - 1)
            let startIdx = max(0, legCoordRanges[clampedActive].startIdx)
            let endIdx = min(routeCoords.count - 1, legCoordRanges[nextLeg].endIdx)
            if endIdx > startIdx {
                let windowed = projectOntoCoordinateRange(userCoord, startIdx: startIdx, endIdx: endIdx)
                if windowed.minDistance <= 50.0 {
                    return windowed
                }
            }
        }

        // Fallback to full route when off-route or single-leg
        return projectOntoCoordinateRange(userCoord, startIdx: 0, endIdx: routeCoords.count - 1)
    }

    private func projectOntoCoordinateRange(
        _ userCoord: CLLocationCoordinate2D,
        startIdx: Int,
        endIdx: Int
    ) -> (traversedMeters: Double, minDistance: Double) {
        let cosLat = cos(userCoord.latitude * .pi / 180.0)
        let metersPerDegLat = 111_132.92
        let metersPerDegLon = 111_412.84 * cosLat

        var bestDist = Double.infinity
        var bestTraversed = cumulativeCoordDistances[startIdx]

        for idx in startIdx..<endIdx {
            let a = routeCoords[idx]
            let b = routeCoords[idx + 1]
            let ax = (a.longitude - userCoord.longitude) * metersPerDegLon
            let ay = (a.latitude - userCoord.latitude) * metersPerDegLat
            let bx = (b.longitude - userCoord.longitude) * metersPerDegLon
            let by = (b.latitude - userCoord.latitude) * metersPerDegLat

            let abx = bx - ax
            let aby = by - ay
            let abLenSq = abx * abx + aby * aby

            let t: Double
            if abLenSq > 1e-9 {
                t = max(0.0, min(1.0, -(ax * abx + ay * aby) / abLenSq))
            } else {
                t = 0.0
            }

            let px = ax + t * abx
            let py = ay + t * aby
            let dist = hypot(px, py)
            if dist < bestDist {
                bestDist = dist
                let segDist = cumulativeCoordDistances[idx + 1] - cumulativeCoordDistances[idx]
                bestTraversed = cumulativeCoordDistances[idx] + t * segDist
            }
        }
        return (bestTraversed, bestDist)
    }

    private func calculateTotalRouteDistance() -> Double {
        return segments.reduce(0.0) { $0 + $1.length }
    }

    private func formatDistanceShort(_ meters: Double) -> String {
        let miles = meters / 1609.34
        if miles < 0.1 {
            let feet = Int(round(meters * 3.28084 / 10.0) * 10.0)
            return "\(feet) ft"
        }
        return String(format: "%.1f mi", miles)
    }

    private func parseRouteDate(_ value: String) -> Date? {
        let fractionalFormatter = ISO8601DateFormatter()
        fractionalFormatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = fractionalFormatter.date(from: value) {
            return date
        }

        let internetFormatter = ISO8601DateFormatter()
        if let date = internetFormatter.date(from: value) {
            return date
        }

        let fallbackFormatter = DateFormatter()
        fallbackFormatter.locale = Locale(identifier: "en_US_POSIX")
        fallbackFormatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss.SSSZ"
        if let date = fallbackFormatter.date(from: value) {
            return date
        }

        fallbackFormatter.dateFormat = "yyyy-MM-dd HH:mm:ss.SSSZ"
        return fallbackFormatter.date(from: value)
    }

    /// Build turn-by-turn maneuvers with named stop arrivals (while silently passing through `.via` shaping points).
    private func buildManeuvers(
        from segments: [RouteSegment],
        waypoints currentWaypoints: [RouteWaypoint] = [],
        legs currentLegs: [RouteLeg] = []
    ) -> [Maneuver] {
        var maneuversList: [Maneuver] = []
        var accumDistance = 0.0
        var prevLegIndex = 0
        var stopCounter = 0

        func resolveLegIndex(for segIdx: Int, seg: RouteSegment) -> Int {
            if let explicit = seg.legIndex {
                return explicit
            }
            if let matched = currentLegs.first(where: { segIdx >= $0.segmentStart && segIdx < $0.segmentEnd }) {
                return matched.legIndex
            }
            return 0
        }

        func appendStopArrivalIfNeeded(between endedLeg: Int, and nextLeg: Int, at distance: Double, fallbackCoord: CLLocationCoordinate2D?) {
            guard endedLeg < nextLeg else { return }
            for wpIdx in endedLeg..<min(nextLeg, currentWaypoints.count) {
                let wp = currentWaypoints[wpIdx]
                guard wp.kind == .stop else { continue }
                stopCounter += 1
                let trimmed = wp.name.trimmingCharacters(in: .whitespacesAndNewlines)
                let label = trimmed.isEmpty ? "Stop \(stopCounter)" : trimmed
                maneuversList.append(Maneuver(
                    instruction: "Arrive at Stop \(stopCounter): \(label)",
                    shortInstruction: "Stop \(stopCounter)",
                    distanceFromStart: distance,
                    triggerCoordinate: wp.coordinate,
                    iconName: "mappin.circle.fill",
                    distanceToNext: 0.0,
                    isStopArrival: true,
                    stopNumber: stopCounter,
                    legIndex: wpIdx
                ))
            }
        }

        for (idx, seg) in segments.enumerated() {
            let coords = seg.clCoordinates
            guard coords.count >= 2 else { continue }

            let segLeg = resolveLegIndex(for: idx, seg: seg)
            if idx > 0 && segLeg > prevLegIndex {
                appendStopArrivalIfNeeded(
                    between: prevLegIndex,
                    and: segLeg,
                    at: accumDistance,
                    fallbackCoord: coords.first
                )
            }
            prevLegIndex = segLeg

            let startCoord = coords.first
            
            let instruction: String
            let shortInstruction: String
            let iconName: String
            
            if idx == 0 {
                instruction = "Head \(getCompassDirection(pt1: coords[0], pt2: coords[1])) on \(seg.name)"
                shortInstruction = "Go straight"
                iconName = "arrow.up"
            } else {
                let prevSeg = segments[idx - 1]
                let turn = getTurnManeuver(prev: prevSeg, next: seg)
                instruction = "\(turn.action) on \(seg.name)"
                shortInstruction = turn.action
                iconName = turn.icon
            }
            
            maneuversList.append(Maneuver(
                instruction: instruction,
                shortInstruction: shortInstruction,
                distanceFromStart: accumDistance,
                triggerCoordinate: startCoord,
                iconName: iconName,
                distanceToNext: seg.length,
                isStopArrival: false,
                stopNumber: nil,
                legIndex: segLeg
            ))
            
            accumDistance += seg.length
        }

        // Emit any remaining named stops that fell on zero-length final legs
        if prevLegIndex < currentWaypoints.count {
            appendStopArrivalIfNeeded(
                between: prevLegIndex,
                and: currentWaypoints.count,
                at: accumDistance,
                fallbackCoord: segments.last?.clCoordinates.last
            )
        }
        
        // Add final destination arrival
        if let lastCoord = segments.last?.clCoordinates.last {
            maneuversList.append(Maneuver(
                instruction: "Arrive at destination",
                shortInstruction: "Arrived",
                distanceFromStart: accumDistance,
                triggerCoordinate: lastCoord,
                iconName: "mappin.and.ellipse",
                distanceToNext: 0.0,
                isStopArrival: false,
                stopNumber: nil,
                legIndex: currentWaypoints.count
            ))
        }

        return maneuversList
    }

    private func getCompassDirection(pt1: CLLocationCoordinate2D, pt2: CLLocationCoordinate2D) -> String {
        let lat1 = pt1.latitude * .pi / 180.0
        let lat2 = pt2.latitude * .pi / 180.0
        let dLon = (pt2.longitude - pt1.longitude) * .pi / 180.0
        let y = sin(dLon) * cos(lat2)
        let x = cos(lat1) * sin(lat2) - sin(lat1) * cos(lat2) * cos(dLon)
        let bearing = (atan2(y, x) * 180.0 / .pi + 360.0).truncatingRemainder(dividingBy: 360.0)
        
        let directions = ["North", "North East", "East", "South East", "South", "South West", "West", "North West"]
        let index = Int(round(bearing / 45.0).truncatingRemainder(dividingBy: 8.0))
        return directions[index]
    }

    private func getTurnManeuver(prev: RouteSegment, next: RouteSegment) -> (action: String, icon: String) {
        guard prev.clCoordinates.count >= 2, next.clCoordinates.count >= 2 else {
            return ("Continue", "arrow.up")
        }
        let pt1 = prev.clCoordinates[prev.clCoordinates.count - 2]
        let pt2 = prev.clCoordinates.last!
        let pt3 = next.clCoordinates[1]
        
        let b1 = calculateBearing(pt1, pt2)
        let b2 = calculateBearing(pt2, pt3)
        
        var diff = b2 - b1
        while diff > 180 { diff -= 360 }
        while diff < -180 { diff += 360 }
        
        if diff < -45 {
            return ("Turn left", "arrow.turn.up.left")
        } else if diff > 45 {
            return ("Turn right", "arrow.turn.up.right")
        } else {
            return ("Continue straight", "arrow.up")
        }
    }

    private func calculateBearing(_ pt1: CLLocationCoordinate2D, _ pt2: CLLocationCoordinate2D) -> Double {
        let lat1 = pt1.latitude * .pi / 180.0
        let lat2 = pt2.latitude * .pi / 180.0
        let dLon = (pt2.longitude - pt1.longitude) * .pi / 180.0
        let y = sin(dLon) * cos(lat2)
        let x = cos(lat1) * sin(lat2) - sin(lat1) * cos(lat2) * cos(dLon)
        return (atan2(y, x) * 180.0 / .pi + 360.0).truncatingRemainder(dividingBy: 360.0)
    }

    private func logLocationTick(_ location: CLLocation) {
        guard activeRouteId != nil else { return }
        
        let now = Date()
        if let lastTime = lastLoggedTime {
            let timeElapsed = now.timeIntervalSince(lastTime)
            
            var shouldLog = false
            if let lastLoc = lastLoggedLocation {
                let dist = location.distance(from: lastLoc)
                if dist >= 2.0 || timeElapsed >= 3.0 {
                    shouldLog = true
                }
            } else {
                shouldLog = true
            }
            
            if !shouldLog { return }
        } else {
            lastLoggedTime = now
        }
        
        self.lastLoggedLocation = location
        self.lastLoggedTime = now
        
        let speed = location.speed >= 0 ? location.speed : 0.0
        let heading = location.course >= 0 ? location.course : 0.0
        let accuracy = location.horizontalAccuracy
        let altitude = location.altitude
        
        let isoFormatter = ISO8601DateFormatter()
        let timestampStr = isoFormatter.string(from: location.timestamp)
        
        let tickReq = NavigationTickRequest(
            lat: location.coordinate.latitude,
            lon: location.coordinate.longitude,
            speed: speed,
            direction: heading,
            accuracy: accuracy,
            altitude: altitude,
            timestamp: timestampStr,
            batteryLevel: Double(UIDevice.current.batteryLevel)
        )
        
        // Cache locally in ticks buffer
        localTicksCache.append(tickReq)
        
        // Keep ticks local during active navigation. They are uploaded in one
        // batch when the route ends to reduce radio wakeups and battery cost.
    }

    private static func persistableNearName(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty else {
            return nil
        }
        let coordinatePattern = #"^near -?\d+(\.\d+)?,\s*-?\d+(\.\d+)?$"#
        guard trimmed.range(of: coordinatePattern, options: .regularExpression) == nil else {
            return nil
        }
        return trimmed.hasPrefix("near ") ? trimmed : "near \(trimmed)"
    }
}
