import Foundation
import CoreLocation
import SwiftUI
import SwiftData
import OSLog

@MainActor
@Observable
class MapViewModel {
    static let maxWaypoints = 25
    private static let officialRoutesLayerPreferenceKey = "show_official_bike_routes_layer"
    private let logger = Logger(subsystem: "com.lockdev.ColoradoBikeMap", category: "MapViewModel")

    enum RegionSelectionSource: Equatable {
        case autoRoute
        case autoLocation
        case autoMap
        case autoDefault
        case manual
    }

    enum RouteRegionAnchor {
        case start
        case end
        case waypoint
    }

    // Dynamic configurations loaded from server
    var presets: [PresetConfig] = []
    var routingRegions: [RoutingRegion] = []
    var activeRegionId: String = "boulder"
    var unifiedRoutingEnabled: Bool = true
    var unifiedGraphId: String = "front_range"
    var serviceBbox: [Double] = OfflineMapManager.frontRangeServiceBbox
    var mapViewportCenter: CLLocationCoordinate2D?
    var defaultRegionId: String = "boulder"
    private var allRegionPresets: [PresetConfig] = []
    private(set) var regionSelectionSource: RegionSelectionSource = .autoDefault
    var hasManualRegionSelection: Bool { regionSelectionSource == .manual }
    private(set) var regionCameraFocusToken: UUID? = nil
    private var pendingRegionCameraFocus: Bool = false
    private var lastRouteRegionAnchor: RouteRegionAnchor = .start
    var weightsMetadata: [WeightConfig] = []
    var weights: [String: Double] = [:]
    var routeOffsets: [String: Double] = [:]
    var routeTuningProfiles: [RouteTuningProfile] = []
    var activeRouteTuningProfileId: String? = UserDefaults.standard.string(forKey: "active_route_tuning_profile_id")
    var savedRoutes: [SavedRoute] = []
    var activeSavedRouteId: String? = nil
    var activeSavedRouteName: String? = nil
    var isSharingRoute: Bool = false
    var isViewingSharedRoute: Bool = false
    private var activeSharedWeightsOverride: [String: Double]? = nil
    private var activeSharedOffsetsOverride: [String: Double]? = nil
    var homeLocation: HomeLocation?
    var homeLocationError: String?
    var isSavingHomeLocation: Bool = false
    var isSelectingHomeLocation: Bool = false
    var pendingHomeCoordinate: CLLocationCoordinate2D?
    var startPlaceSuggestions: [PlaceSuggestion] = []
    var endPlaceSuggestions: [PlaceSuggestion] = []
    var startPlaceSearchCompleted: Bool = false
    var endPlaceSearchCompleted: Bool = false
    var startPlaceSearchQuery: String = ""
    var endPlaceSearchQuery: String = ""
    var activeWaypointAutocompleteSlotId: UUID? = nil
    var waypointPlaceSuggestions: [PlaceSuggestion] = []
    var waypointPlaceSearchCompleted: Bool = false
    var waypointPlaceSearchQuery: String = ""
    var placeAutocompleteError: String?

    private var startGeocodeTask: Task<Void, Never>?
    private var endGeocodeTask: Task<Void, Never>?
    private var waypointGeocodeTasks: [UUID: Task<Void, Never>] = [:]
    private var liveRerouteTask: Task<Void, Never>?
    private var lastLiveRerouteAt: Date = .distantPast
    @ObservationIgnored private var isSyncingWaypoints: Bool = false
    @ObservationIgnored private var sessionRefreshTask: Task<Void, Never>?

    // Map markers and route state
    var startLocation: CLLocationCoordinate2D?
    var endLocation: CLLocationCoordinate2D?
    var currentLocation: CLLocationCoordinate2D?
    var plannerWaypoints: [PlannerWaypointSlot] = []
    var waypoints: [RouteWaypoint] = [] {
        didSet {
            guard !isSyncingWaypoints else { return }
            isSyncingWaypoints = true
            plannerWaypoints = waypoints.prefix(Self.maxWaypoints).map { PlannerWaypointSlot(waypoint: $0) }
            isSyncingWaypoints = false
        }
    }
    var waypointCoordinates: [CLLocationCoordinate2D] {
        waypoints.map(\.coordinate)
    }
    var hasPendingEmptyWaypointSlot: Bool {
        plannerWaypoints.contains { !$0.isResolved }
    }
    var lastRouteWasLiveDrag: Bool = false
    var lastRouteWasWaypointEdit: Bool = false
    private var routeRequestSeq: Int = 0
    var routeResponse: RouteResponse?
    var isLoadingRoute: Bool = false
    var routingError: String?

    // Selection states
    var selectedPresetName: String?
    var selectedPlayground: Playground?
    var selectedStartName: String?
    var selectedDestinationName: String?
    var playgroundsList: [Playground] = []
    var allCrossings: [CrossingSignal] = []

    var activeRouteIntersectionMarkers: [RouteIntersectionMarker] {
        guard let segments = routeResponse?.segments, !segments.isEmpty else { return [] }
        return buildRouteIntersectionMarkers(crossings: allCrossings, segments: segments)
    }
    private var allCachedPlaygrounds: [Playground] = []
    private var cachedPlaygroundsByRegion: [String: [Playground]] = [:]
    var showOfficialRoutesLayer: Bool = UserDefaults.standard.bool(forKey: officialRoutesLayerPreferenceKey)
    var bikeRouteOverlayError: String?
    var mapTheme: MapTheme = MapTheme.stored
    var mapStyleRevision: String? = nil
    var isRefreshingMapCache: Bool = false
    var mapStyleReloadNonce: Int = 0

    private static func styleRevisionDefaultsKey(for theme: MapTheme, baseURL: String) -> String {
        let hostSlug = baseURL
            .replacingOccurrences(of: "https://", with: "")
            .replacingOccurrences(of: "http://", with: "")
            .replacingOccurrences(of: "/", with: "_")
        return "map_style_revision_\(theme.rawValue)_\(hostSlug)"
    }

    private func loadStoredStyleRevision(for theme: MapTheme) -> String? {
        let key = Self.styleRevisionDefaultsKey(for: theme, baseURL: apiService.getBaseURL())
        return APIService.normalizeStyleRevision(UserDefaults.standard.string(forKey: key))
    }

    private func persistStyleRevision(_ revision: String?, for theme: MapTheme) {
        let key = Self.styleRevisionDefaultsKey(for: theme, baseURL: apiService.getBaseURL())
        if let rev = APIService.normalizeStyleRevision(revision) {
            UserDefaults.standard.set(rev, forKey: key)
        } else {
            UserDefaults.standard.removeObject(forKey: key)
        }
    }

    /// Canonical style URL pinned only to the persisted live revision token (never an ephemeral
    /// reload nonce), so offline packs and cold launches always match the exact same MapLibre URL.
    var mapStyleURL: URL {
        apiService.mapStyleURL(for: mapTheme, revision: mapStyleRevision)
    }

    func setMapTheme(_ theme: MapTheme) {
        guard mapTheme != theme else { return }
        mapTheme = theme
        mapStyleRevision = loadStoredStyleRevision(for: theme)
        UserDefaults.standard.set(theme.rawValue, forKey: MapTheme.userDefaultsKey)
        Task {
            await refreshMapStyleRevisionIfNeeded()
        }
    }

    /// Probes the active map style's ETag / tile version and invalidates MapLibre's ambient cache
    /// whenever the server deploys updated bike-route styles or PMTiles.
    func refreshMapStyleRevisionIfNeeded(forceReload: Bool = false) async {
        let theme = mapTheme
        if forceReload {
            isRefreshingMapCache = true
        }
        defer {
            if forceReload {
                isRefreshingMapCache = false
            }
        }

        let liveRevision = await apiService.fetchMapStyleRevision(for: theme)
        guard mapTheme == theme else { return }

        let changed = liveRevision != nil && liveRevision != mapStyleRevision
        if forceReload {
            await OfflineMapManager.shared.clearAmbientCache()
        } else if changed {
            await OfflineMapManager.shared.invalidateAmbientCache()
        }

        if let liveRevision {
            persistStyleRevision(liveRevision, for: theme)
            if changed {
                mapStyleReloadNonce = 0
                mapStyleRevision = liveRevision
                return
            }
        }

        if forceReload {
            mapStyleReloadNonce += 1
        }
    }

    // App state
    var isConfigLoaded: Bool = false
    var isWeightsLocked: Bool = false

    // User session properties
    var currentUserEmail: String? = AuthSessionStore.shared.email
    var currentUserId: String? = AuthSessionStore.shared.userId
    var pocketbaseToken: String? = AuthSessionStore.shared.token
    var isHouseholdLinked: Bool = AuthSessionStore.shared.isHouseholdLinked(for: AuthSessionStore.shared.userId)
    var isSessionExpired: Bool = AuthSessionStore.shared.isSessionExpired
    var isRefreshingSession: Bool = false
    
    var isUserLoggedIn: Bool {
        pocketbaseToken != nil
    }
    
    // SwiftData Context & Services
    var modelContext: ModelContext? = nil {
        didSet {
            syncService = modelContext.map { SyncService(modelContext: $0) }
            if modelContext != nil {
                Task {
                    let canSync = await refreshSessionIfNeeded()
                    if canSync {
                        await syncService?.syncPendingRoutes()
                        await syncService?.syncPendingRouteTuningProfiles()
                        await syncService?.syncPendingSavedRoutes()
                    }
                    await loadRouteTuningProfiles()
                    await loadSavedRoutes()
                    await loadHomeLocation()
                    await loadMapLayerSettings()
                    await loadHistory()
                }
            }
        }
    }

    private(set) var syncService: SyncService? = nil
    
    var isCloudSyncEnabled: Bool {
        get {
            UserDefaults.standard.object(forKey: "cloud_sync_enabled") as? Bool ?? true
        }
        set {
            UserDefaults.standard.set(newValue, forKey: "cloud_sync_enabled")
            if newValue {
                Task {
                    let canSync = await refreshSessionIfNeeded()
                    if canSync {
                        await syncService?.syncPendingRoutes()
                        await syncService?.syncPendingRouteTuningProfiles()
                        await syncService?.syncPendingSavedRoutes()
                    }
                    await loadRouteTuningProfiles()
                    await loadSavedRoutes()
                    await loadHomeLocation()
                    await loadHistory()
                }
            }
        }
    }
    
    // History list
    var pastRoutes: [PastRoute] = []
    
    // Telemetry selection state
    var selectedHistoryRoute: PastRoute? = nil
    var selectedHistoryRouteTicks: [NavigationTick] = []
    var selectedHistoryRouteDetails: DetailedRouteResponse? = nil
    @ObservationIgnored private var pendingRouteDeletionIds: Set<String> = Set(
        UserDefaults.standard.stringArray(forKey: "pending_route_deletion_ids") ?? []
    )

    // Services
    private let apiService = APIService()

    private func parseCoordinateText(_ text: String) -> CLLocationCoordinate2D? {
        let parts = text.split(separator: ",").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        if parts.count == 2,
           let lat = Double(parts[0]),
           let lon = Double(parts[1]) {
            return CLLocationCoordinate2D(latitude: lat, longitude: lon)
        }
        return nil
    }

    private func debugLog(_ message: String) {
        logger.debug("\(message, privacy: .public)")
    }

    init() {
        // Restore last known live map style revision so offline packs match their exact URL on cold launch.
        mapStyleRevision = loadStoredStyleRevision(for: mapTheme)

        // Populate local fallback configurations so the app works offline
        loadLocalFallbacks()

        // Apply cached config from last successful fetch so real presets appear before the network call completes
        if let data = UserDefaults.standard.data(forKey: "cached_config_v1"),
           let cached = try? JSONDecoder().decode(CachedConfig.self, from: data) {
            presets = cached.presets
            weightsMetadata = cached.weightsMetadata
            allCachedPlaygrounds = cached.playgrounds
            playgroundsList = filterPlaygrounds(cached.playgrounds, for: activeRegionId)
            var w: [String: Double] = [:]
            for wm in cached.weightsMetadata { w[wm.key] = wm.default }
            weights = w
        }

        NotificationCenter.default.addObserver(
            forName: NSNotification.Name("RouteRerouted"),
            object: nil,
            queue: .main
        ) { [weak self] notification in
            if let newRoute = notification.object as? RouteResponse {
                Task { @MainActor in
                    self?.routeResponse = newRoute
                }
            }
        }
        
        // Listen for app foregrounding to trigger auto-sync
        NotificationCenter.default.addObserver(
            forName: UIApplication.willEnterForegroundNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task {
                guard let self else { return }
                let canSync = await self.refreshSessionIfNeeded()
                if canSync {
                    await self.syncService?.syncPendingRoutes()
                    await self.syncService?.syncPendingRouteTuningProfiles()
                    await self.syncService?.syncPendingSavedRoutes()
                }
                await self.loadRouteTuningProfiles()
                await self.loadSavedRoutes()
                await self.loadHomeLocation()
                await self.loadMapLayerSettings()
                await self.loadHistory()
                await self.refreshMapStyleRevisionIfNeeded()
            }
        }
    }

    /// Primary dynamic bootstrapper loaded on view appear
    func loadConfiguration() async {
        Task {
            await self.refreshMapStyleRevisionIfNeeded()
        }
        do {
            let config = try await apiService.fetchConfig()
            
            await MainActor.run {
                self.routingRegions = config.regions.values.sorted {
                    let lhsOrder = $0.displayOrder ?? Int.max
                    let rhsOrder = $1.displayOrder ?? Int.max
                    if lhsOrder != rhsOrder {
                        return lhsOrder < rhsOrder
                    }
                    return $0.name < $1.name
                }
                self.defaultRegionId = config.defaultRegion
                self.unifiedRoutingEnabled = config.unifiedRouting
                self.unifiedGraphId = config.graphId ?? "front_range"
                if let bbox = config.serviceBbox, bbox.count == 4 {
                    self.serviceBbox = bbox
                }
                self.allRegionPresets = config.presets
                self.syncAutomaticRegion()
                self.applyActiveRegionResources()
                self.weightsMetadata = config.weights

                // Populate dynamic weights dictionary
                var newWeights: [String: Double] = [:]
                for w in config.weights {
                    newWeights[w.key] = w.default
                }
                self.weights = newWeights
                self.isConfigLoaded = true
                print("Successfully loaded \(self.presets.count) presets and \(self.weightsMetadata.count) sliders from backend.")
            }
            
            // Also load playgrounds and crossing signals for the active region
            let requestedRegion = await MainActor.run { self.activeRegionId }
            async let playgroundsTask = apiService.fetchPlaygrounds(region: requestedRegion)
            async let crossingsTask = try? apiService.fetchCrossings(region: requestedRegion)
            let playgrounds = try await playgroundsTask
            let crossings = await crossingsTask ?? []
            await MainActor.run {
                self.storeFetchedPlaygrounds(playgrounds, for: requestedRegion)
                if self.activeRegionId == requestedRegion {
                    self.playgroundsList = self.cachedPlaygrounds(for: requestedRegion)
                }
                if !crossings.isEmpty {
                    self.allCrossings = crossings
                }
                // Cache for instant preset display on next launch
                if let data = try? JSONEncoder().encode(CachedConfig(
                    presets: self.presets,
                    weightsMetadata: self.weightsMetadata,
                    playgrounds: self.allCachedPlaygrounds.isEmpty ? playgrounds : self.allCachedPlaygrounds
                )) {
                    UserDefaults.standard.set(data, forKey: "cached_config_v1")
                }
            }
        } catch {
            print("Failed to load configurations from API backend. Using local fallbacks. Error: \(error.localizedDescription)")
            await MainActor.run {
                self.loadLocalFallbacks()
                self.isConfigLoaded = true // proceed with fallbacks
            }
        }
    }

    func consumePendingRegionCameraFocus() -> Bool {
        guard pendingRegionCameraFocus else { return false }
        pendingRegionCameraFocus = false
        return true
    }

    func isWithinServiceArea(_ coordinate: CLLocationCoordinate2D) -> Bool {
        guard CLLocationCoordinate2DIsValid(coordinate) else { return false }
        if routingRegions.contains(where: { $0.contains(coordinate) }) {
            return true
        }
        if unifiedRoutingEnabled && serviceBbox.count == 4 {
            return coordinate.latitude >= serviceBbox[0] &&
                coordinate.latitude <= serviceBbox[2] &&
                coordinate.longitude >= serviceBbox[1] &&
                coordinate.longitude <= serviceBbox[3]
        }
        return false
    }

    func resolveNamedRegionId(for coordinate: CLLocationCoordinate2D) -> String? {
        guard CLLocationCoordinate2DIsValid(coordinate), !routingRegions.isEmpty else { return nil }
        if let containing = mostSpecificRegionId(for: coordinate) {
            return containing
        }
        guard isWithinServiceArea(coordinate) else { return nil }

        // Coordinate is inside the unified Front Range corridor between named bboxes:
        // choose the nearest named area by clamped distance to its bbox.
        return routingRegions.min { lhs, rhs in
            let lhsScore = regionProximityKey(for: lhs, to: coordinate)
            let rhsScore = regionProximityKey(for: rhs, to: coordinate)
            return lhsScore < rhsScore
        }?.id
    }

    private func regionProximityKey(
        for region: RoutingRegion,
        to coordinate: CLLocationCoordinate2D
    ) -> (Double, Double, Int, String) {
        let bboxDistSq: Double
        if region.bbox.count == 4 {
            let clampedLat = min(max(coordinate.latitude, region.bbox[0]), region.bbox[2])
            let clampedLon = min(max(coordinate.longitude, region.bbox[1]), region.bbox[3])
            let dLat = coordinate.latitude - clampedLat
            let dLon = coordinate.longitude - clampedLon
            bboxDistSq = dLat * dLat + dLon * dLon
        } else {
            bboxDistSq = Double.greatestFiniteMagnitude
        }

        let centerDistSq: Double
        if region.center.count == 2 {
            let dLat = coordinate.latitude - region.center[0]
            let dLon = coordinate.longitude - region.center[1]
            centerDistSq = dLat * dLat + dLon * dLon
        } else if region.bbox.count == 4 {
            let midLat = (region.bbox[0] + region.bbox[2]) / 2.0
            let midLon = (region.bbox[1] + region.bbox[3]) / 2.0
            let dLat = coordinate.latitude - midLat
            let dLon = coordinate.longitude - midLon
            centerDistSq = dLat * dLat + dLon * dLon
        } else {
            centerDistSq = Double.greatestFiniteMagnitude
        }

        return (bboxDistSq, centerDistSq, region.displayOrder ?? Int.max, region.id)
    }

    func enableAutomaticRegionSelection() {
        syncAutomaticRegion(forceAuto: true)
    }

    func selectAutomaticRegion(for coordinate: CLLocationCoordinate2D?) {
        if let coordinate {
            currentLocation = coordinate
        }
        syncAutomaticRegion()
    }

    func syncAutomaticRegion(
        forceAuto: Bool = false,
        preferredAnchor: RouteRegionAnchor? = nil,
        explicitCoordinate: CLLocationCoordinate2D? = nil,
        explicitRegionId: String? = nil,
        isNavigating: Bool = false,
        preferLocation: Bool = false
    ) {
        if let preferredAnchor {
            lastRouteRegionAnchor = preferredAnchor
        }
        guard !routingRegions.isEmpty else { return }
        if !forceAuto && hasManualRegionSelection {
            return
        }

        var resolvedRegionId: String? = nil
        var resolvedSource: RegionSelectionSource = .autoDefault

        // 1. Live GPS during active navigation or explicit Locate Me follows user location first.
        if (isNavigating || preferLocation), let loc = currentLocation,
           let matched = resolveNamedRegionId(for: loc) {
            resolvedRegionId = matched
            resolvedSource = .autoLocation
        }

        // 2. Active route points take priority over ambient user location when planning/viewing a route.
        if resolvedRegionId == nil {
            var routeCandidates: [CLLocationCoordinate2D] = []
            if let explicitCoordinate, CLLocationCoordinate2DIsValid(explicitCoordinate) {
                routeCandidates.append(explicitCoordinate)
            }
            if let historyRoute = selectedHistoryRoute {
                if let firstTick = selectedHistoryRouteTicks.first {
                    routeCandidates.append(CLLocationCoordinate2D(latitude: firstTick.lat, longitude: firstTick.lon))
                }
                routeCandidates.append(CLLocationCoordinate2D(latitude: historyRoute.startLat, longitude: historyRoute.startLon))
                routeCandidates.append(CLLocationCoordinate2D(latitude: historyRoute.endLat, longitude: historyRoute.endLon))
            }

            let anchor = preferredAnchor ?? lastRouteRegionAnchor
            let wpCoords = waypointCoordinates
            switch anchor {
            case .end:
                if let endLocation { routeCandidates.append(endLocation) }
                if let startLocation { routeCandidates.append(startLocation) }
                routeCandidates.append(contentsOf: wpCoords)
            case .waypoint:
                routeCandidates.append(contentsOf: wpCoords.reversed())
                if let startLocation { routeCandidates.append(startLocation) }
                if let endLocation { routeCandidates.append(endLocation) }
            case .start:
                if let startLocation { routeCandidates.append(startLocation) }
                if let endLocation { routeCandidates.append(endLocation) }
                routeCandidates.append(contentsOf: wpCoords)
            }

            for candidate in routeCandidates {
                if let matched = resolveNamedRegionId(for: candidate) {
                    resolvedRegionId = matched
                    resolvedSource = .autoRoute
                    break
                }
            }
            if resolvedRegionId == nil,
               let explicitRegionId,
               !explicitRegionId.isEmpty,
               routingRegions.contains(where: { $0.id == explicitRegionId }) {
                resolvedRegionId = explicitRegionId
                resolvedSource = .autoRoute
            }
        }

        // 3. User location when no route is active.
        if resolvedRegionId == nil, let loc = currentLocation,
           let matched = resolveNamedRegionId(for: loc) {
            resolvedRegionId = matched
            resolvedSource = .autoLocation
        }

        // 4. Map viewport center when browsing without a route or in-area GPS fix.
        if resolvedRegionId == nil, let center = mapViewportCenter,
           let matched = resolveNamedRegionId(for: center) {
            resolvedRegionId = matched
            resolvedSource = .autoMap
        }

        let targetId = resolvedRegionId ?? (routingRegions.contains(where: { $0.id == defaultRegionId }) ? defaultRegionId : activeRegionId)
        regionSelectionSource = resolvedSource
        setActiveRegion(targetId, manual: false, preserveRouteState: resolvedSource == .autoRoute)
    }

    func setActiveRegion(_ regionId: String, manual: Bool = true, preserveRouteState: Bool = false) {
        guard routingRegions.contains(where: { $0.id == regionId }) else { return }
        if manual {
            regionSelectionSource = .manual
            pendingRegionCameraFocus = true
            regionCameraFocusToken = UUID()
        }
        guard activeRegionId != regionId else { return }
        activeRegionId = regionId
        if !unifiedRoutingEnabled && !preserveRouteState {
            startGeocodeTask?.cancel()
            endGeocodeTask?.cancel()
            startLocation = nil
            endLocation = nil
            waypoints = []
            routeResponse = nil
            selectedPresetName = nil
            selectedPlayground = nil
            bikeRouteOverlayError = nil
            startPlaceSuggestions = []
            endPlaceSuggestions = []
            routingError = nil
        }
        applyActiveRegionResources()
        Task {
            await reloadRegionResources()
        }
    }

    func setOfficialRoutesLayerEnabled(_ enabled: Bool) {
        guard showOfficialRoutesLayer != enabled else { return }
        applyOfficialRoutesLayerPreference(enabled)
        persistMapLayerSettingsIfAuthenticated(showOfficialBikeRoutes: enabled)
    }

    private func applyOfficialRoutesLayerPreference(_ enabled: Bool) {
        showOfficialRoutesLayer = enabled
        UserDefaults.standard.set(enabled, forKey: Self.officialRoutesLayerPreferenceKey)
        if !enabled {
            bikeRouteOverlayError = nil
        }
    }

    private func persistMapLayerSettingsIfAuthenticated(showOfficialBikeRoutes: Bool) {
        guard isUserLoggedIn else { return }
        Task {
            do {
                _ = try await apiService.saveMapLayerSettings(showOfficialBikeRoutes: showOfficialBikeRoutes)
            } catch APIError.unauthorized {
                await MainActor.run {
                    self.expireAuthenticationSession()
                }
            } catch {
                await MainActor.run {
                    self.bikeRouteOverlayError = "Could not save map layer setting: \(error.localizedDescription)"
                }
            }
        }
    }

    private func applyActiveRegionResources() {
        let allowedTypes: Set<String> = ["b180", "b360", "broomfield_loop", "us36_corridor", "corridor_loop"]
        let filtered = allRegionPresets.filter { preset in
            guard let routeType = preset.routeType, allowedTypes.contains(routeType) else { return false }
            if unifiedRoutingEnabled {
                return true
            }
            return preset.region == activeRegionId
        }
        if unifiedRoutingEnabled {
            let activeId = activeRegionId
            let graphId = unifiedGraphId
            presets = filtered.sorted { lhs, rhs in
                let lhsRank = lhs.region == activeId ? 0 : (lhs.region == graphId ? 1 : 2)
                let rhsRank = rhs.region == activeId ? 0 : (rhs.region == graphId ? 1 : 2)
                return lhsRank < rhsRank
            }
        } else {
            presets = filtered
        }
        if !unifiedRoutingEnabled, routingRegions.first(where: { $0.id == activeRegionId })?.capabilities.playgrounds == false {
            playgroundsList = []
        } else {
            playgroundsList = cachedPlaygrounds(for: activeRegionId)
        }
    }

    func filterPlaygrounds(_ playgrounds: [Playground], for regionId: String) -> [Playground] {
        guard routingRegions.contains(where: { $0.id == regionId }) else { return playgrounds }
        return playgrounds.filter { pg in
            if let pgRegion = pg.region, !pgRegion.isEmpty {
                return pgRegion == regionId
            }
            return mostSpecificRegionId(for: pg.coordinate) == regionId
        }
    }

    private func mostSpecificRegionId(for coordinate: CLLocationCoordinate2D) -> String? {
        routingRegions
            .filter { $0.contains(coordinate) && $0.bbox.count == 4 }
            .min { lhs, rhs in
                let lhsArea = abs(lhs.bbox[2] - lhs.bbox[0]) * abs(lhs.bbox[3] - lhs.bbox[1])
                let rhsArea = abs(rhs.bbox[2] - rhs.bbox[0]) * abs(rhs.bbox[3] - rhs.bbox[1])
                if lhsArea != rhsArea {
                    return lhsArea < rhsArea
                }
                let lhsOrder = lhs.displayOrder ?? Int.max
                let rhsOrder = rhs.displayOrder ?? Int.max
                if lhsOrder != rhsOrder {
                    return lhsOrder < rhsOrder
                }
                return lhs.id < rhs.id
            }?
            .id
    }

    private func storeFetchedPlaygrounds(_ playgrounds: [Playground], for regionId: String) {
        let filtered = filterPlaygrounds(playgrounds, for: regionId)
        cachedPlaygroundsByRegion[regionId] = filtered
        if playgrounds.contains(where: { $0.region == nil }) && playgrounds.count > filtered.count {
            // Legacy backend returned unfiltered unified playgrounds; keep full list for instant offline fallback filtering
            allCachedPlaygrounds = playgrounds
        } else {
            var mergedById = Dictionary(uniqueKeysWithValues: allCachedPlaygrounds.map { ($0.id, $0) })
            for pg in filtered {
                mergedById[pg.id] = pg
            }
            allCachedPlaygrounds = mergedById.values.sorted { $0.name < $1.name }
        }
    }

    private func cachedPlaygrounds(for regionId: String) -> [Playground] {
        if let regionCached = cachedPlaygroundsByRegion[regionId] {
            return regionCached
        }
        return filterPlaygrounds(allCachedPlaygrounds, for: regionId)
    }

    private func reloadRegionResources() async {
        guard routingRegions.first(where: { $0.id == activeRegionId })?.capabilities.playgrounds != false else { return }
        let requestedRegion = activeRegionId
        do {
            let playgrounds = try await apiService.fetchPlaygrounds(region: requestedRegion)
            await MainActor.run {
                self.storeFetchedPlaygrounds(playgrounds, for: requestedRegion)
                guard self.activeRegionId == requestedRegion else { return }
                self.playgroundsList = self.cachedPlaygrounds(for: requestedRegion)
            }
        } catch {
            await MainActor.run {
                guard self.activeRegionId == requestedRegion else { return }
                self.playgroundsList = self.cachedPlaygrounds(for: requestedRegion)
            }
        }
    }

    func selectPreset(_ preset: PresetConfig) {
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = false
        selectedPresetName = preset.name
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        selectedDestinationName = nil

        if preset.routeType == "playgrounds" {
            selectedPlayground = nil
            routeResponse = nil
            routingError = nil
            isWeightsLocked = false
            return
        }

        startLocation = preset.startCoordinate
        endLocation = preset.endCoordinate
        waypoints = preset.waypoints
        syncAutomaticRegion(
            forceAuto: true,
            preferredAnchor: .start,
            explicitCoordinate: preset.startCoordinate,
            explicitRegionId: preset.region
        )

        // Lock/unlock sliders based on preset type (like official routes B180/B360)
        if preset.routeType != nil {
            isWeightsLocked = true
            if preset.routeType == "us36_corridor" {
                selectedStartName = "Table Mesa (US-36 Bikeway)"
                selectedDestinationName = "Broomfield Commons"
            } else if preset.routeType == "broomfield_loop" {
                selectedStartName = "Broomfield Commons"
                selectedDestinationName = "Broomfield Commons"
            } else if preset.routeType == "corridor_loop" {
                selectedStartName = preset.name
                selectedDestinationName = preset.name
            } else {
                selectedStartName = "Valmont Bike Park"
                selectedDestinationName = "Valmont Bike Park"
            }
        } else {
            isWeightsLocked = false
            // Geocode dynamically and trigger route calculation
            setStartLocation(preset.startCoordinate, startName: nil, preserveWaypoints: true)
            setEndLocation(preset.endCoordinate, destinationName: nil, preserveWaypoints: true)
            return
        }

        // Trigger routing
        Task {
            await fetchRoute()
        }
    }

    func selectPlayground(_ playground: Playground) {
        guard startLocation != nil else {
            routingError = "Set a start location before routing to a playground."
            return
        }
        detachPresetIfNeeded()
        selectedPlayground = playground
        selectedDestinationName = playground.name
        endLocation = playground.coordinate
        syncAutomaticRegion(
            forceAuto: true,
            preferredAnchor: .end,
            explicitCoordinate: playground.coordinate,
            explicitRegionId: playground.region
        )
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = false

        // Trigger routing
        Task {
            await fetchRoute()
        }
    }

    private func coordinateDistance(_ a: CLLocationCoordinate2D, to b: CLLocationCoordinate2D) -> Double {
        CLLocation(latitude: a.latitude, longitude: a.longitude)
            .distance(from: CLLocation(latitude: b.latitude, longitude: b.longitude))
    }

    private func detachPresetIfNeeded() {
        let wasPreset = selectedPresetName != nil || isWeightsLocked
        selectedPresetName = nil
        isWeightsLocked = false
        if wasPreset {
            replacePlannerWaypoints([])
        }
    }

    private func syncResolvedWaypointsFromPlanner() {
        isSyncingWaypoints = true
        waypoints = plannerWaypoints.compactMap(\.asRouteWaypoint).prefix(Self.maxWaypoints).map { $0 }
        isSyncingWaypoints = false
    }

    private func replacePlannerWaypoints(_ slots: [PlannerWaypointSlot]) {
        isSyncingWaypoints = true
        plannerWaypoints = Array(slots.prefix(Self.maxWaypoints))
        waypoints = plannerWaypoints.compactMap(\.asRouteWaypoint)
        isSyncingWaypoints = false
    }

    private func scheduleLiveReroute() {
        guard startLocation != nil, endLocation != nil else { return }
        liveRerouteTask?.cancel()
        let elapsed = Date().timeIntervalSince(lastLiveRerouteAt)
        let delayNs: UInt64 = elapsed >= 0.25 ? 40_000_000 : UInt64((0.25 - elapsed) * 1_000_000_000)
        liveRerouteTask = Task {
            try? await Task.sleep(nanoseconds: delayNs)
            guard !Task.isCancelled else { return }
            self.lastLiveRerouteAt = Date()
            self.lastRouteWasLiveDrag = true
            await self.fetchRoute()
        }
    }

    func dragStartLocation(to coordinate: CLLocationCoordinate2D) {
        startGeocodeTask?.cancel()
        detachPresetIfNeeded()
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        
        if let home = homeLocation,
           coordinateDistance(coordinate, to: home.coordinate) <= 20 {
            selectedStartName = "Home"
            startLocation = coordinate
        } else {
            selectedStartName = String(format: "near %.6f, %.6f", coordinate.latitude, coordinate.longitude)
            startLocation = coordinate
            
            startGeocodeTask = Task {
                try? await Task.sleep(nanoseconds: 300_000_000)
                guard !Task.isCancelled else { return }
                var resolvedName = selectedStartName ?? ""
                do {
                    let response = try await apiService.fetchNearestPlace(coordinate: coordinate)
                    resolvedName = response.displayName
                } catch {
                    print("Geocoding failed: \(error.localizedDescription)")
                }

                if let home = self.homeLocation,
                   self.coordinateDistance(coordinate, to: home.coordinate) <= 20 {
                    resolvedName = "Home"
                }
                
                if !Task.isCancelled {
                    await MainActor.run {
                        self.selectedStartName = resolvedName
                    }
                }
            }
        }
        scheduleLiveReroute()
        syncAutomaticRegion(forceAuto: true, preferredAnchor: .start, explicitCoordinate: coordinate)
    }

    func dragEndLocation(to coordinate: CLLocationCoordinate2D) {
        endGeocodeTask?.cancel()
        detachPresetIfNeeded()
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        selectedPlayground = nil
        
        if let home = homeLocation,
           coordinateDistance(coordinate, to: home.coordinate) <= 50 {
            selectedDestinationName = "Home"
            endLocation = coordinate
        } else {
            selectedDestinationName = String(format: "near %.6f, %.6f", coordinate.latitude, coordinate.longitude)
            endLocation = coordinate
            
            endGeocodeTask = Task {
                try? await Task.sleep(nanoseconds: 300_000_000)
                guard !Task.isCancelled else { return }
                var resolvedName = selectedDestinationName ?? ""
                do {
                    let response = try await apiService.fetchNearestPlace(coordinate: coordinate)
                    resolvedName = response.displayName
                } catch {
                    print("Geocoding failed: \(error.localizedDescription)")
                }
                
                if let home = self.homeLocation,
                   self.coordinateDistance(coordinate, to: home.coordinate) <= 50 {
                    resolvedName = "Home"
                }
                
                if !Task.isCancelled {
                    await MainActor.run {
                        self.selectedDestinationName = resolvedName
                    }
                }
            }
        }
        scheduleLiveReroute()
        syncAutomaticRegion(forceAuto: true, preferredAnchor: .end, explicitCoordinate: coordinate)
    }

    func clearStartLocation() {
        routeRequestSeq += 1
        liveRerouteTask?.cancel()
        startGeocodeTask?.cancel()
        startLocation = nil
        selectedStartName = nil
        detachPresetIfNeeded()
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        routeResponse = nil
        routingError = nil
        isLoadingRoute = false
        syncAutomaticRegion()
    }

    func clearEndLocation() {
        routeRequestSeq += 1
        liveRerouteTask?.cancel()
        endGeocodeTask?.cancel()
        endLocation = nil
        selectedDestinationName = nil
        selectedPlayground = nil
        detachPresetIfNeeded()
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        routeResponse = nil
        routingError = nil
        isLoadingRoute = false
        syncAutomaticRegion()
    }

    func setStartLocation(
        _ coordinate: CLLocationCoordinate2D,
        startName: String? = nil,
        preserveWaypoints: Bool = false,
        updateRegion: Bool = true
    ) {
        startGeocodeTask?.cancel()
        liveRerouteTask?.cancel()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = false
        if !preserveWaypoints {
            detachPresetIfNeeded()
        }
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        
        if let startName {
            selectedStartName = startName
            startLocation = coordinate
            if updateRegion {
                syncAutomaticRegion(forceAuto: true, preferredAnchor: .start, explicitCoordinate: coordinate)
            }
            Task {
                await fetchRoute()
            }
        } else if let home = homeLocation,
                  coordinateDistance(coordinate, to: home.coordinate) <= 20 {
            selectedStartName = "Home"
            startLocation = coordinate
            if updateRegion {
                syncAutomaticRegion(forceAuto: true, preferredAnchor: .start, explicitCoordinate: coordinate)
            }
            Task {
                await fetchRoute()
            }
        } else {
            selectedStartName = String(format: "near %.6f, %.6f", coordinate.latitude, coordinate.longitude)
            startLocation = coordinate
            if updateRegion {
                syncAutomaticRegion(forceAuto: true, preferredAnchor: .start, explicitCoordinate: coordinate)
            }
            
            startGeocodeTask = Task {
                var resolvedName = selectedStartName ?? ""
                do {
                    let response = try await apiService.fetchNearestPlace(coordinate: coordinate)
                    resolvedName = response.displayName
                } catch {
                    print("Geocoding failed: \(error.localizedDescription)")
                }
                
                if let home = self.homeLocation,
                   self.coordinateDistance(coordinate, to: home.coordinate) <= 20 {
                    resolvedName = "Home"
                }
                
                if !Task.isCancelled {
                    await MainActor.run {
                        self.selectedStartName = resolvedName
                    }
                }
                await fetchRoute()
            }
        }
    }

    func setEndLocation(
        _ coordinate: CLLocationCoordinate2D,
        destinationName: String? = nil,
        preserveWaypoints: Bool = false
    ) {
        endGeocodeTask?.cancel()
        liveRerouteTask?.cancel()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = false
        if !preserveWaypoints {
            detachPresetIfNeeded()
        }
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        selectedPlayground = nil
        
        let trimmedName = destinationName?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let trimmedName, !trimmedName.isEmpty {
            selectedDestinationName = trimmedName
            endLocation = coordinate
            syncAutomaticRegion(forceAuto: true, preferredAnchor: .end, explicitCoordinate: coordinate)
            Task {
                await fetchRoute()
            }
        } else if let home = homeLocation,
                  coordinateDistance(coordinate, to: home.coordinate) <= 50 {
            selectedDestinationName = "Home"
            endLocation = coordinate
            syncAutomaticRegion(forceAuto: true, preferredAnchor: .end, explicitCoordinate: coordinate)
            Task {
                await fetchRoute()
            }
        } else {
            selectedDestinationName = String(format: "near %.6f, %.6f", coordinate.latitude, coordinate.longitude)
            endLocation = coordinate
            syncAutomaticRegion(forceAuto: true, preferredAnchor: .end, explicitCoordinate: coordinate)
            
            endGeocodeTask = Task {
                var resolvedName = selectedDestinationName ?? ""
                do {
                    let response = try await apiService.fetchNearestPlace(coordinate: coordinate)
                    resolvedName = response.displayName
                } catch {
                    print("Geocoding failed: \(error.localizedDescription)")
                }
                
                if let home = self.homeLocation,
                   self.coordinateDistance(coordinate, to: home.coordinate) <= 50 {
                    resolvedName = "Home"
                }
                
                if !Task.isCancelled {
                    await MainActor.run {
                        self.selectedDestinationName = resolvedName
                    }
                }
                await fetchRoute()
            }
        }
    }

    // MARK: - Waypoints Management

    var canAddWaypoint: Bool {
        plannerWaypoints.count < Self.maxWaypoints
    }

    var namedStopCount: Int {
        waypoints.filter { $0.kind == .stop }.count
    }

    var viaWaypointCount: Int {
        waypoints.filter { $0.kind == .via }.count
    }

    /// Inserts an empty stop slot right before the final destination (after any prior waypoints).
    @discardableResult
    func addEmptyStopBeforeDestination() -> UUID? {
        guard canAddWaypoint else {
            routingError = "Maximum of \(Self.maxWaypoints) waypoints reached."
            return nil
        }
        selectedPresetName = nil
        isWeightsLocked = false
        let slot = PlannerWaypointSlot(kind: .stop)
        plannerWaypoints.append(slot)
        return slot.id
    }

    /// Adds a resolved waypoint (`.stop` appended before destination by default, or `.via` inserted on closest leg).
    @discardableResult
    func addWaypoint(
        at coordinate: CLLocationCoordinate2D,
        name: String? = nil,
        kind: WaypointKind = .stop,
        insertAt index: Int? = nil
    ) -> UUID? {
        guard canAddWaypoint else {
            routingError = "Maximum of \(Self.maxWaypoints) waypoints reached."
            return nil
        }
        detachPresetIfNeeded()
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = true

        let trimmed = name?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let initialName: String
        if !trimmed.isEmpty {
            initialName = trimmed
        } else if kind == .stop,
                  let home = homeLocation,
                  coordinateDistance(coordinate, to: home.coordinate) <= 50 {
            initialName = "Home"
        } else if kind == .stop {
            initialName = String(format: "near %.5f, %.5f", coordinate.latitude, coordinate.longitude)
        } else {
            initialName = ""
        }

        let slot = PlannerWaypointSlot(
            lat: coordinate.latitude,
            lon: coordinate.longitude,
            name: initialName,
            kind: kind
        )

        let insertionIdx: Int
        if let index {
            insertionIdx = max(0, min(index, plannerWaypoints.count))
        } else if kind == .via {
            insertionIdx = max(0, min(closestLegIndex(for: coordinate), plannerWaypoints.count))
        } else {
            insertionIdx = plannerWaypoints.count
        }

        plannerWaypoints.insert(slot, at: insertionIdx)
        syncResolvedWaypointsFromPlanner()
        syncAutomaticRegion(forceAuto: true, preferredAnchor: .waypoint, explicitCoordinate: coordinate)

        if kind == .stop && trimmed.isEmpty && initialName != "Home" {
            geocodeWaypointSlot(id: slot.id, coordinate: coordinate)
        }

        if startLocation != nil && endLocation != nil {
            Task { await fetchRoute() }
        }
        return slot.id
    }

    func setWaypointSlot(
        id: UUID,
        coordinate: CLLocationCoordinate2D,
        name: String? = nil
    ) {
        guard let idx = plannerWaypoints.firstIndex(where: { $0.id == id }) else { return }
        waypointGeocodeTasks[id]?.cancel()
        detachPresetIfNeeded()
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = true

        let trimmed = name?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        plannerWaypoints[idx].lat = coordinate.latitude
        plannerWaypoints[idx].lon = coordinate.longitude
        if !trimmed.isEmpty {
            plannerWaypoints[idx].name = trimmed
        } else if let home = homeLocation, coordinateDistance(coordinate, to: home.coordinate) <= 50 {
            plannerWaypoints[idx].name = "Home"
        } else if plannerWaypoints[idx].kind == .stop {
            plannerWaypoints[idx].name = String(format: "near %.5f, %.5f", coordinate.latitude, coordinate.longitude)
            geocodeWaypointSlot(id: id, coordinate: coordinate)
        }

        syncResolvedWaypointsFromPlanner()
        syncAutomaticRegion(forceAuto: true, preferredAnchor: .waypoint, explicitCoordinate: coordinate)
        if startLocation != nil && endLocation != nil {
            Task { await fetchRoute() }
        }
    }

    func updateWaypointSlotName(id: UUID, name: String) {
        guard let idx = plannerWaypoints.firstIndex(where: { $0.id == id }) else { return }
        plannerWaypoints[idx].name = name
        if plannerWaypoints[idx].isResolved {
            syncResolvedWaypointsFromPlanner()
        }
    }

    private func plannerSlotIndex(forResolvedWaypointIndex resolvedIndex: Int) -> Int? {
        var current = 0
        for (slotIdx, slot) in plannerWaypoints.enumerated() where slot.isResolved {
            if current == resolvedIndex {
                return slotIdx
            }
            current += 1
        }
        return nil
    }

    func dragWaypoint(at resolvedIndex: Int, to coordinate: CLLocationCoordinate2D) {
        guard let slotIdx = plannerSlotIndex(forResolvedWaypointIndex: resolvedIndex) else { return }
        let slotId = plannerWaypoints[slotIdx].id
        waypointGeocodeTasks[slotId]?.cancel()
        selectedPresetName = nil
        isWeightsLocked = false
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()

        plannerWaypoints[slotIdx].lat = coordinate.latitude
        plannerWaypoints[slotIdx].lon = coordinate.longitude
        if plannerWaypoints[slotIdx].kind == .stop {
            if let home = homeLocation, coordinateDistance(coordinate, to: home.coordinate) <= 50 {
                plannerWaypoints[slotIdx].name = "Home"
            } else {
                plannerWaypoints[slotIdx].name = String(format: "near %.5f, %.5f", coordinate.latitude, coordinate.longitude)
            }
        }
        syncResolvedWaypointsFromPlanner()
        scheduleLiveReroute()
    }

    func finishDragWaypoint(at resolvedIndex: Int, to coordinate: CLLocationCoordinate2D) {
        guard let slotIdx = plannerSlotIndex(forResolvedWaypointIndex: resolvedIndex) else { return }
        let slotId = plannerWaypoints[slotIdx].id
        liveRerouteTask?.cancel()
        waypointGeocodeTasks[slotId]?.cancel()
        selectedPresetName = nil
        isWeightsLocked = false
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()

        plannerWaypoints[slotIdx].lat = coordinate.latitude
        plannerWaypoints[slotIdx].lon = coordinate.longitude
        if plannerWaypoints[slotIdx].kind == .stop {
            if let home = homeLocation, coordinateDistance(coordinate, to: home.coordinate) <= 50 {
                plannerWaypoints[slotIdx].name = "Home"
            } else {
                plannerWaypoints[slotIdx].name = String(format: "near %.5f, %.5f", coordinate.latitude, coordinate.longitude)
                geocodeWaypointSlot(id: slotId, coordinate: coordinate)
            }
        }
        syncResolvedWaypointsFromPlanner()
        syncAutomaticRegion(forceAuto: true, preferredAnchor: .waypoint, explicitCoordinate: coordinate)
        lastRouteWasLiveDrag = true
        lastRouteWasWaypointEdit = true
        if startLocation != nil && endLocation != nil {
            Task { await fetchRoute() }
        }
    }

    func removeWaypointSlot(id: UUID) {
        waypointGeocodeTasks[id]?.cancel()
        waypointGeocodeTasks[id] = nil
        guard let idx = plannerWaypoints.firstIndex(where: { $0.id == id }) else { return }
        let wasResolved = plannerWaypoints[idx].isResolved
        plannerWaypoints.remove(at: idx)
        if activeWaypointAutocompleteSlotId == id {
            clearWaypointPlaceSuggestions()
        }
        selectedPresetName = nil
        isWeightsLocked = false
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        syncResolvedWaypointsFromPlanner()
        syncAutomaticRegion()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = true
        if wasResolved && startLocation != nil && endLocation != nil {
            Task { await fetchRoute() }
        }
    }

    func removeWaypoint(at resolvedIndex: Int) {
        guard let slotIdx = plannerSlotIndex(forResolvedWaypointIndex: resolvedIndex) else { return }
        removeWaypointSlot(id: plannerWaypoints[slotIdx].id)
    }

    func toggleWaypointSlotKind(id: UUID) {
        guard let idx = plannerWaypoints.firstIndex(where: { $0.id == id }) else { return }
        let newKind: WaypointKind = plannerWaypoints[idx].kind == .stop ? .via : .stop
        plannerWaypoints[idx].kind = newKind
        if newKind == .stop,
           plannerWaypoints[idx].name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
           let coord = plannerWaypoints[idx].coordinate {
            plannerWaypoints[idx].name = String(format: "near %.5f, %.5f", coord.latitude, coord.longitude)
            geocodeWaypointSlot(id: id, coordinate: coord)
        }
        syncResolvedWaypointsFromPlanner()
    }

    func toggleWaypointKind(at resolvedIndex: Int) {
        guard let slotIdx = plannerSlotIndex(forResolvedWaypointIndex: resolvedIndex) else { return }
        toggleWaypointSlotKind(id: plannerWaypoints[slotIdx].id)
    }

    /// Reorders the unified visible stop list `[Start, Stop 1, ..., Stop N, Destination]`.
    /// Automatically clears all `.via` shaping points (Google Maps behavior).
    func reorderAllEndpointsAndStops(fromIndex: Int, toIndex: Int) {
        struct UnifiedStop {
            var coord: CLLocationCoordinate2D?
            var name: String?
            var slotId: UUID?
        }

        let namedSlots = plannerWaypoints.filter { $0.kind == .stop }
        var unified: [UnifiedStop] = []
        unified.append(UnifiedStop(coord: startLocation, name: selectedStartName, slotId: nil))
        for slot in namedSlots {
            unified.append(UnifiedStop(coord: slot.coordinate, name: slot.name.isEmpty ? nil : slot.name, slotId: slot.id))
        }
        unified.append(UnifiedStop(coord: endLocation, name: selectedDestinationName, slotId: nil))

        guard fromIndex != toIndex,
              unified.indices.contains(fromIndex),
              unified.indices.contains(toIndex) else { return }

        let moved = unified.remove(at: fromIndex)
        unified.insert(moved, at: toIndex)

        selectedPresetName = nil
        isWeightsLocked = false
        selectedPlayground = nil
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = true

        let newStart = unified.first
        let newEnd = unified.last
        let middle = unified.count > 2 ? Array(unified[1..<(unified.count - 1)]) : []

        startLocation = newStart?.coord
        selectedStartName = newStart?.name
        endLocation = newEnd?.coord
        selectedDestinationName = newEnd?.name

        let newSlots = middle.map { item in
            PlannerWaypointSlot(
                id: item.slotId ?? UUID(),
                lat: item.coord?.latitude,
                lon: item.coord?.longitude,
                name: item.name ?? "",
                kind: .stop
            )
        }
        replacePlannerWaypoints(newSlots)

        if startLocation != nil && endLocation != nil {
            Task { await fetchRoute() }
        }
    }

    /// Moves a named stop slot up (`delta = -1`) or down (`delta = +1`) across the unified `[Start, Stops..., Destination]` sequence.
    func moveNamedStopSlot(id: UUID, delta: Int) {
        let namedSlots = plannerWaypoints.filter { $0.kind == .stop }
        guard let namedIdx = namedSlots.firstIndex(where: { $0.id == id }) else { return }
        let unifiedFrom = namedIdx + 1
        let unifiedTo = unifiedFrom + delta
        reorderAllEndpointsAndStops(fromIndex: unifiedFrom, toIndex: unifiedTo)
    }

    /// Swaps Start <-> Destination, reverses named stops, and clears `.via` shaping points.
    func reverseRoute() {
        guard startLocation != nil || endLocation != nil else { return }
        selectedPresetName = nil
        isWeightsLocked = false
        selectedPlayground = nil
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = true

        let oldStart = startLocation
        let oldStartName = selectedStartName
        startLocation = endLocation
        selectedStartName = selectedDestinationName
        endLocation = oldStart
        selectedDestinationName = oldStartName

        let reversedStops = plannerWaypoints
            .filter { $0.kind == .stop }
            .reversed()
            .map { $0 }
        replacePlannerWaypoints(reversedStops)

        if startLocation != nil && endLocation != nil {
            Task { await fetchRoute() }
        }
    }

    /// Turns current destination into a named stop and sets destination back to Start.
    func makeLoopRoute() {
        guard let start = startLocation,
              let end = endLocation,
              canAddWaypoint else { return }
        // Don't double-loop if already returning to start
        if coordinateDistance(start, to: end) <= 25 { return }

        selectedPresetName = nil
        isWeightsLocked = false
        selectedPlayground = nil
        activeSavedRouteId = nil
        activeSavedRouteName = nil
        clearSharedRouteViewState()
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = true

        let stopName = selectedDestinationName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let stopSlot = PlannerWaypointSlot(
            lat: end.latitude,
            lon: end.longitude,
            name: stopName.isEmpty ? String(format: "near %.5f, %.5f", end.latitude, end.longitude) : stopName,
            kind: .stop
        )
        plannerWaypoints.append(stopSlot)
        endLocation = start
        selectedDestinationName = selectedStartName
        syncResolvedWaypointsFromPlanner()

        Task { await fetchRoute() }
    }

    /// Computes which leg (`0...waypoints.count`) a coordinate is closest to, for inserting a `via` shaping point.
    func closestLegIndex(for coordinate: CLLocationCoordinate2D) -> Int {
        let target = CLLocation(latitude: coordinate.latitude, longitude: coordinate.longitude)
        if let segments = routeResponse?.segments, !segments.isEmpty {
            var bestDist = Double.infinity
            var bestLeg = 0
            for seg in segments {
                let leg = seg.legIndex ?? 0
                for coord in seg.clCoordinates {
                    let d = target.distance(from: CLLocation(latitude: coord.latitude, longitude: coord.longitude))
                    if d < bestDist {
                        bestDist = d
                        bestLeg = leg
                    }
                }
            }
            return max(0, min(bestLeg, waypoints.count))
        }

        // Fallback: distance to segment midpoints between anchors
        var anchors: [CLLocationCoordinate2D] = []
        if let start = startLocation { anchors.append(start) }
        anchors.append(contentsOf: waypoints.map(\.coordinate))
        if let end = endLocation { anchors.append(end) }
        guard anchors.count >= 2 else { return waypoints.count }

        var bestDist = Double.infinity
        var bestLeg = 0
        for idx in 0..<(anchors.count - 1) {
            let midLat = (anchors[idx].latitude + anchors[idx + 1].latitude) / 2.0
            let midLon = (anchors[idx].longitude + anchors[idx + 1].longitude) / 2.0
            let d = target.distance(from: CLLocation(latitude: midLat, longitude: midLon))
            if d < bestDist {
                bestDist = d
                bestLeg = idx
            }
        }
        return max(0, min(bestLeg, waypoints.count))
    }

    /// Groups backend legs (which split on every stop + via) into visible stop-to-stop legs.
    var visibleLegSummaries: [VisibleRouteLegSummary] {
        guard let route = routeResponse else { return [] }
        let namedStopsExist = waypoints.contains { $0.kind == .stop }
        guard namedStopsExist else { return [] }

        let backendLegs: [(distance: Double, ascent: Double?)]
        if let legs = route.legs, !legs.isEmpty {
            backendLegs = legs.sorted { $0.legIndex < $1.legIndex }.map {
                ($0.distanceMeters, $0.elevationSummary?.totalAscentMeters)
            }
        } else {
            // Reconstruct from segment legIndex if legs array wasn't populated
            let expectedCount = waypoints.count + 1
            var dists = Array(repeating: 0.0, count: expectedCount)
            var ascents = Array(repeating: 0.0, count: expectedCount)
            var hasAscent = false
            for seg in route.segments {
                let idx = max(0, min(seg.legIndex ?? 0, expectedCount - 1))
                dists[idx] += seg.length
                if let gain = seg.elevationGainM, gain > 0 {
                    ascents[idx] += gain
                    hasAscent = true
                }
            }
            backendLegs = (0..<expectedCount).map { (dists[$0], hasAscent ? ascents[$0] : nil) }
        }

        let startLabel = shortEndpointTitle(selectedStartName, fallback: "Start")
        let endLabel = shortEndpointTitle(selectedDestinationName ?? selectedPlayground?.name, fallback: "Destination")

        var summaries: [VisibleRouteLegSummary] = []
        var currentFrom = startLabel
        var accumDistance = 0.0
        var accumAscent = 0.0
        var hasAscentData = false
        var stopCounter = 0

        for legIdx in 0..<backendLegs.count {
            accumDistance += backendLegs[legIdx].distance
            if let a = backendLegs[legIdx].ascent {
                accumAscent += a
                hasAscentData = true
            }

            if legIdx < waypoints.count {
                let wp = waypoints[legIdx]
                if wp.kind == .via {
                    continue
                }
                stopCounter += 1
                let stopLabel = shortEndpointTitle(wp.name, fallback: "Stop \(stopCounter)")
                summaries.append(VisibleRouteLegSummary(
                    id: summaries.count,
                    fromLabel: currentFrom,
                    toLabel: stopLabel,
                    distanceMeters: accumDistance,
                    ascentMeters: hasAscentData ? accumAscent : nil
                ))
                currentFrom = stopLabel
                accumDistance = 0.0
                accumAscent = 0.0
                hasAscentData = false
            } else {
                summaries.append(VisibleRouteLegSummary(
                    id: summaries.count,
                    fromLabel: currentFrom,
                    toLabel: endLabel,
                    distanceMeters: accumDistance,
                    ascentMeters: hasAscentData ? accumAscent : nil
                ))
            }
        }
        return summaries
    }

    private func shortEndpointTitle(_ raw: String?, fallback: String) -> String {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return fallback
        }
        return trimmed
    }

    private func geocodeWaypointSlot(id: UUID, coordinate: CLLocationCoordinate2D) {
        waypointGeocodeTasks[id]?.cancel()
        waypointGeocodeTasks[id] = Task {
            var resolvedName = String(format: "near %.5f, %.5f", coordinate.latitude, coordinate.longitude)
            do {
                let response = try await apiService.fetchNearestPlace(coordinate: coordinate)
                resolvedName = response.displayName
            } catch {
                print("Waypoint geocoding failed: \(error.localizedDescription)")
            }
            if let home = self.homeLocation, self.coordinateDistance(coordinate, to: home.coordinate) <= 50 {
                resolvedName = "Home"
            }
            guard !Task.isCancelled else { return }
            await MainActor.run {
                if let idx = self.plannerWaypoints.firstIndex(where: { $0.id == id }) {
                    self.plannerWaypoints[idx].name = resolvedName
                    self.syncResolvedWaypointsFromPlanner()
                }
            }
        }
    }

    /// Applies route updates triggered from active navigation (e.g. adding/skipping/reordering stops mid-ride).
    func applyNavigationRouteUpdate(
        response: RouteResponse,
        waypoints updatedWaypoints: [RouteWaypoint],
        destination: CLLocationCoordinate2D?,
        destinationName: String?
    ) {
        lastRouteWasLiveDrag = true
        lastRouteWasWaypointEdit = true
        if let destination {
            endLocation = destination
        }
        if let destinationName, !destinationName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            selectedDestinationName = destinationName
        }
        self.waypoints = updatedWaypoints
        self.routeResponse = response
    }


    func searchPlaces(query: String, target: String) async {
        let normalized = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard normalized.count >= 2, parseCoordinateText(normalized) == nil else {
            await MainActor.run {
                self.clearPlaceSuggestions(target: target)
            }
            return
        }

        let nearCoord: CLLocationCoordinate2D? = mapViewportCenter
            ?? currentLocation
            ?? routingRegions.first(where: { $0.id == activeRegionId }).map { region in
                CLLocationCoordinate2D(latitude: region.center[0], longitude: region.center[1])
            }

        do {
            let suggestions = try await apiService.fetchPlaceSuggestions(
                query: normalized,
                target: target,
                near: nearCoord,
                region: activeRegionId
            )
            await apiService.sendPlaceSearchAnalytics(PlaceSearchAnalyticsRequest(
                query: normalized,
                target: target,
                limit: 8,
                resultCount: suggestions.count,
                selectedPlace: nil,
                source: "ios",
                clientSessionId: apiService.analyticsSessionId,
                metadata: ["event": "place_search_completed"]
            ))
            await MainActor.run {
                if target == "start" {
                    self.startPlaceSuggestions = suggestions
                    self.startPlaceSearchCompleted = true
                    self.startPlaceSearchQuery = normalized
                } else {
                    self.endPlaceSuggestions = suggestions
                    self.endPlaceSearchCompleted = true
                    self.endPlaceSearchQuery = normalized
                }
                self.placeAutocompleteError = nil
            }
        } catch {
            await MainActor.run {
                self.clearPlaceSuggestions(target: target)
                self.placeAutocompleteError = error.localizedDescription
            }
        }
    }

    @MainActor
    func clearPlaceSuggestions(target: String) {
        if target == "start" {
            startPlaceSuggestions = []
            startPlaceSearchCompleted = false
            startPlaceSearchQuery = ""
        } else {
            endPlaceSuggestions = []
            endPlaceSearchCompleted = false
            endPlaceSearchQuery = ""
        }
    }

    @MainActor
    func selectPlaceSuggestion(_ suggestion: PlaceSuggestion, target: String) {
        Task {
            await apiService.sendPlaceSearchAnalytics(PlaceSearchAnalyticsRequest(
                query: target == "start" ? startPlaceSearchQuery : endPlaceSearchQuery,
                target: target,
                limit: nil,
                resultCount: nil,
                selectedPlace: AnalyticsSelectedPlace(id: suggestion.id, name: suggestion.name),
                source: "ios",
                clientSessionId: apiService.analyticsSessionId,
                metadata: [
                    "event": "place_selected",
                    "place_type": suggestion.type,
                    "place_source": suggestion.source ?? ""
                ]
            ))
        }
        if target == "start" {
            setStartLocation(suggestion.coordinate, startName: suggestion.name)
        } else {
            setEndLocation(suggestion.coordinate, destinationName: suggestion.name)
        }
        clearPlaceSuggestions(target: target)
    }

    func searchPlacesForWaypoint(slotId: UUID, query: String) async {
        let normalized = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard normalized.count >= 2, parseCoordinateText(normalized) == nil else {
            await MainActor.run {
                if self.activeWaypointAutocompleteSlotId == slotId {
                    self.clearWaypointPlaceSuggestions()
                }
            }
            return
        }

        let nearCoord: CLLocationCoordinate2D? = mapViewportCenter
            ?? currentLocation
            ?? routingRegions.first(where: { $0.id == activeRegionId }).map { region in
                CLLocationCoordinate2D(latitude: region.center[0], longitude: region.center[1])
            }

        do {
            let suggestions = try await apiService.fetchPlaceSuggestions(
                query: normalized,
                target: "waypoint",
                near: nearCoord,
                region: activeRegionId
            )
            await MainActor.run {
                self.activeWaypointAutocompleteSlotId = slotId
                self.waypointPlaceSuggestions = suggestions
                self.waypointPlaceSearchCompleted = true
                self.waypointPlaceSearchQuery = normalized
                self.placeAutocompleteError = nil
            }
        } catch {
            await MainActor.run {
                self.clearWaypointPlaceSuggestions()
                self.placeAutocompleteError = error.localizedDescription
            }
        }
    }

    @MainActor
    func clearWaypointPlaceSuggestions() {
        activeWaypointAutocompleteSlotId = nil
        waypointPlaceSuggestions = []
        waypointPlaceSearchCompleted = false
        waypointPlaceSearchQuery = ""
    }

    @MainActor
    func selectPlaceSuggestionForWaypoint(_ suggestion: PlaceSuggestion, slotId: UUID) {
        setWaypointSlot(id: slotId, coordinate: suggestion.coordinate, name: suggestion.name)
        clearWaypointPlaceSuggestions()
    }

    func searchPlacesForNavStop(query: String, near: CLLocationCoordinate2D?) async -> [PlaceSuggestion] {
        let normalized = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard normalized.count >= 2, parseCoordinateText(normalized) == nil else {
            return []
        }
        let nearCoord = near
            ?? currentLocation
            ?? mapViewportCenter
            ?? routingRegions.first(where: { $0.id == activeRegionId }).map {
                CLLocationCoordinate2D(latitude: $0.center[0], longitude: $0.center[1])
            }
        do {
            return try await apiService.fetchPlaceSuggestions(
                query: normalized,
                target: "nav_stop",
                near: nearCoord,
                region: activeRegionId
            )
        } catch {
            return []
        }
    }

    func routeToHome(from currentCoordinate: CLLocationCoordinate2D?) {
        guard let homeLocation else {
            homeLocationError = isUserLoggedIn ? "Set your home location first." : "Sign in to use home routing."
            return
        }
        guard let routeStart = currentCoordinate ?? currentLocation else {
            homeLocationError = "Current location is unavailable. Allow location access to route home."
            return
        }
        setStartLocation(routeStart, startName: nil)
        setEndLocation(homeLocation.coordinate, destinationName: "Home")
    }

    @MainActor
    func beginHomeLocationSelection(currentCoordinate: CLLocationCoordinate2D? = nil) {
        guard isUserLoggedIn else {
            homeLocationError = "Sign in to set a home location."
            return
        }
        pendingHomeCoordinate = currentCoordinate ?? currentLocation
        isSelectingHomeLocation = true
        homeLocationError = nil
    }

    @MainActor
    func updatePendingHomeLocation(_ coordinate: CLLocationCoordinate2D) {
        pendingHomeCoordinate = coordinate
    }

    @MainActor
    func cancelHomeLocationSelection() {
        isSelectingHomeLocation = false
        pendingHomeCoordinate = nil
    }

    func loadHomeLocation() async {
        guard isUserLoggedIn else {
            await MainActor.run {
                self.homeLocation = nil
                self.homeLocationError = nil
            }
            return
        }

        do {
            let home = try await apiService.fetchHomeLocation()
            await MainActor.run {
                self.homeLocation = home
                self.homeLocationError = nil
            }
        } catch {
            await MainActor.run {
                self.homeLocationError = error.localizedDescription
            }
        }
    }

    func loadMapLayerSettings() async {
        guard isUserLoggedIn else { return }

        do {
            if let settings = try await apiService.fetchMapLayerSettings() {
                await MainActor.run {
                    self.applyOfficialRoutesLayerPreference(settings.showOfficialBikeRoutes)
                    self.bikeRouteOverlayError = nil
                }
            } else {
                _ = try await apiService.saveMapLayerSettings(showOfficialBikeRoutes: showOfficialRoutesLayer)
            }
        } catch APIError.unauthorized {
            await MainActor.run {
                self.expireAuthenticationSession()
            }
        } catch {
            await MainActor.run {
                self.bikeRouteOverlayError = "Could not load map layer setting: \(error.localizedDescription)"
            }
        }
    }

    @MainActor
    func saveHomeLocation(_ coordinate: CLLocationCoordinate2D) async {
        guard isUserLoggedIn else {
            homeLocationError = "Sign in to save a home location."
            return
        }

        isSavingHomeLocation = true
        homeLocationError = nil
        do {
            let saved = try await apiService.saveHomeLocation(coordinate)
            homeLocation = saved
            pendingHomeCoordinate = nil
            isSelectingHomeLocation = false
        } catch {
            homeLocationError = error.localizedDescription
        }
        isSavingHomeLocation = false
    }

    @MainActor
    func deleteHomeLocation() async {
        guard isUserLoggedIn else {
            homeLocationError = "Sign in to clear a home location."
            return
        }

        isSavingHomeLocation = true
        homeLocationError = nil
        do {
            try await apiService.deleteHomeLocation()
            homeLocation = nil
        } catch {
            homeLocationError = error.localizedDescription
        }
        isSavingHomeLocation = false
    }

    var effectiveRoutingWeights: [String: Double] {
        activeSharedWeightsOverride ?? weights
    }

    var effectiveRoutingOffsets: [String: Double] {
        activeSharedOffsetsOverride ?? routeOffsets
    }

    func resetWeights() {
        clearSharedRouteViewState()
        self.weights = defaultRouteWeights()
        self.routeOffsets = [:]
        
        Task {
            await fetchRoute()
        }
    }

    func defaultRouteWeights() -> [String: Double] {
        var newWeights: [String: Double] = [:]
        for w in weightsMetadata {
            newWeights[w.key] = w.default
        }
        return newWeights
    }

    @MainActor
    func loadRouteTuningProfiles() async {
        let currentUserId = AuthSessionStore.shared.userId
        let isSyncActive = isUserLoggedIn && isCloudSyncEnabled

        if isSyncActive {
            await syncService?.syncPendingRouteTuningProfiles()
        }

        if isSyncActive, let context = modelContext {
            do {
                let serverProfiles = try await apiService.fetchRouteTuningProfiles()
                let descriptor = FetchDescriptor<LocalRouteTuningProfile>()
                let existingProfiles = try context.fetch(descriptor)

                for serverProfile in serverProfiles {
                    if let existing = existingProfiles.first(where: { $0.serverId == serverProfile.id || $0.id == serverProfile.id }) {
                        existing.serverId = serverProfile.id
                        existing.name = serverProfile.name
                        existing.weights = serverProfile.weights
                        existing.offsets = serverProfile.offsets
                        existing.isDefault = serverProfile.isDefault
                        existing.userId = currentUserId
                        existing.synced = true
                        existing.deleted = false
                        existing.updatedAt = Date()
                    } else {
                        context.insert(LocalRouteTuningProfile(
                            id: serverProfile.id,
                            serverId: serverProfile.id,
                            name: serverProfile.name,
                            weights: serverProfile.weights,
                            offsets: serverProfile.offsets,
                            isDefault: serverProfile.isDefault,
                            userId: currentUserId,
                            synced: true
                        ))
                    }
                }
                try context.save()
            } catch {
                print("Failed to load route tuning profiles from server: \(error.localizedDescription)")
            }
        }

        guard let context = modelContext else { return }
        do {
            let descriptor = FetchDescriptor<LocalRouteTuningProfile>(
                sortBy: [SortDescriptor(\.updatedAt, order: .reverse)]
            )
            let profiles = try context.fetch(descriptor)
                .filter { profile in
                    if profile.deleted { return false }
                    if let userId = currentUserId {
                        return profile.userId == userId || profile.userId == nil
                    }
                    return profile.userId == nil
                }
                .map(\.toRouteTuningProfile)

            self.routeTuningProfiles = profiles
            if let activeId = self.activeRouteTuningProfileId,
               let active = profiles.first(where: { $0.localId == activeId || $0.id == activeId }) {
                self.applyRouteTuningProfile(active)
            } else if let defaultProfile = profiles.first(where: { $0.isDefault }) {
                self.applyRouteTuningProfile(defaultProfile)
            }
        } catch {
            print("Failed to load local route tuning profiles: \(error.localizedDescription)")
        }
    }

    @MainActor
    func applyRouteTuningProfile(_ profile: RouteTuningProfile?) {
        activeSharedWeightsOverride = nil
        activeSharedOffsetsOverride = nil
        guard let profile else {
            activeRouteTuningProfileId = nil
            UserDefaults.standard.removeObject(forKey: "active_route_tuning_profile_id")
            resetWeights()
            return
        }
        weights = profile.weights
        routeOffsets = profile.offsets
        activeRouteTuningProfileId = profile.localId ?? profile.id
        UserDefaults.standard.set(activeRouteTuningProfileId, forKey: "active_route_tuning_profile_id")
        Task {
            await fetchRoute()
        }
    }

    @MainActor
    func createRouteTuningProfile(name: String) async {
        await createRouteTuningProfile(name: name, weights: weights, offsets: routeOffsets)
    }

    // MARK: - Saved Routes

    var canSaveCurrentRoute: Bool {
        startLocation != nil && endLocation != nil && !isWeightsLocked
    }

    var matchingSavedRoute: SavedRoute? {
        guard let start = startLocation, let end = endLocation else { return nil }
        if let activeId = activeSavedRouteId,
           let direct = savedRoutes.first(where: { $0.localId == activeId || $0.id == activeId || $0.serverId == activeId }),
           coordinateDistance(start, to: direct.startCoordinate) <= 35,
           coordinateDistance(end, to: direct.endCoordinate) <= 35 {
            return direct
        }
        return savedRoutes.first { route in
            coordinateDistance(start, to: route.startCoordinate) <= 35 &&
            coordinateDistance(end, to: route.endCoordinate) <= 35
        }
    }

    func suggestedSavedRouteName() -> String {
        if let activeName = activeSavedRouteName, !activeName.isEmpty {
            return activeName
        }
        if let preset = selectedPresetName, !preset.isEmpty {
            return preset
        }
        let startClean = cleanEndpointLabel(selectedStartName)
        let endClean = cleanEndpointLabel(selectedDestinationName ?? selectedPlayground?.name)
        if let s = startClean, let e = endClean {
            return "\(s) to \(e)"
        }
        if let e = endClean {
            return e
        }
        if let s = startClean {
            return "From \(s)"
        }
        return "Saved Route"
    }

    private func cleanEndpointLabel(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              !trimmed.hasPrefix("near "),
              parseCoordinateText(trimmed) == nil else {
            return nil
        }
        return trimmed
    }

    @MainActor
    func loadSavedRoutes() async {
        let currentUserId = AuthSessionStore.shared.userId
        let isSyncActive = isUserLoggedIn && isCloudSyncEnabled

        if isSyncActive {
            await syncService?.syncPendingSavedRoutes()
        }

        if isSyncActive, let context = modelContext {
            do {
                let serverRoutes = try await apiService.fetchSavedRoutes()
                let descriptor = FetchDescriptor<LocalSavedRoute>()
                let existingRoutes = try context.fetch(descriptor)
                let serverIds = Set(serverRoutes.map(\.id))

                for serverRoute in serverRoutes {
                    if let existing = existingRoutes.first(where: { $0.serverId == serverRoute.id || $0.id == serverRoute.id }) {
                        if existing.deleted || !existing.synced { continue }
                        existing.serverId = serverRoute.id
                        existing.name = serverRoute.name
                        existing.startLat = serverRoute.startLat
                        existing.startLon = serverRoute.startLon
                        existing.endLat = serverRoute.endLat
                        existing.endLon = serverRoute.endLon
                        existing.startPointName = serverRoute.startPointName
                        existing.endPointName = serverRoute.endPointName
                        existing.setWaypoints(serverRoute.waypoints)
                        existing.region = serverRoute.region
                        existing.totalLengthMeters = serverRoute.totalLengthMeters
                        existing.notes = serverRoute.notes
                        existing.userId = currentUserId
                        existing.synced = true
                        existing.deleted = false
                        existing.updatedAt = Date()
                    } else {
                        context.insert(LocalSavedRoute(
                            id: serverRoute.id,
                            serverId: serverRoute.id,
                            name: serverRoute.name,
                            startLat: serverRoute.startLat,
                            startLon: serverRoute.startLon,
                            endLat: serverRoute.endLat,
                            endLon: serverRoute.endLon,
                            startPointName: serverRoute.startPointName,
                            endPointName: serverRoute.endPointName,
                            waypoints: serverRoute.waypoints,
                            region: serverRoute.region,
                            totalLengthMeters: serverRoute.totalLengthMeters,
                            notes: serverRoute.notes,
                            userId: currentUserId,
                            synced: true
                        ))
                    }
                }

                // Remove previously synced server records that were deleted on another client
                for existing in existingRoutes {
                    if existing.synced,
                       let serverId = existing.serverId,
                       existing.userId == currentUserId,
                       !serverIds.contains(serverId) {
                        context.delete(existing)
                    }
                }
                try context.save()
            } catch APIError.unauthorized {
                expireAuthenticationSession()
            } catch {
                print("Failed to load saved routes from server: \(error.localizedDescription)")
            }
        }

        guard let context = modelContext else { return }
        do {
            let descriptor = FetchDescriptor<LocalSavedRoute>(
                sortBy: [SortDescriptor(\.updatedAt, order: .reverse)]
            )
            let routes = try context.fetch(descriptor)
                .filter { route in
                    if route.deleted { return false }
                    if let userId = currentUserId {
                        return route.userId == userId || route.userId == nil
                    }
                    return route.userId == nil
                }
                .map(\.toSavedRoute)

            self.savedRoutes = routes
        } catch {
            print("Failed to load local saved routes: \(error.localizedDescription)")
        }
    }

    @MainActor
    func saveCurrentRoute(name: String) async {
        guard let start = startLocation, let end = endLocation else { return }
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedName.isEmpty else { return }

        let startLabel = selectedStartName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let endLabel = (selectedDestinationName ?? selectedPlayground?.name)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let localId = UUID().uuidString
        let userId = AuthSessionStore.shared.userId

        if let context = modelContext {
            let localRoute = LocalSavedRoute(
                id: localId,
                serverId: nil,
                name: trimmedName,
                startLat: start.latitude,
                startLon: start.longitude,
                endLat: end.latitude,
                endLon: end.longitude,
                startPointName: startLabel.isEmpty ? String(format: "%.4f, %.4f", start.latitude, start.longitude) : startLabel,
                endPointName: endLabel.isEmpty ? String(format: "%.4f, %.4f", end.latitude, end.longitude) : endLabel,
                waypoints: waypoints,
                region: activeRegionId,
                totalLengthMeters: routeResponse?.totalLengthMeters,
                notes: "",
                userId: userId,
                synced: false,
                deleted: false,
                updatedAt: Date()
            )
            context.insert(localRoute)
            try? context.save()
        }

        activeSavedRouteId = localId
        activeSavedRouteName = trimmedName

        if isUserLoggedIn && isCloudSyncEnabled {
            await syncService?.syncPendingSavedRoutes()
        }
        await loadSavedRoutes()
    }

    @MainActor
    func renameSavedRoute(_ route: SavedRoute, newName: String) async {
        let trimmed = newName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }

        if let context = modelContext {
            let descriptor = FetchDescriptor<LocalSavedRoute>()
            if let local = try? context.fetch(descriptor).first(where: {
                $0.id == route.localId || $0.id == route.id || ($0.serverId != nil && $0.serverId == route.serverId)
            }) {
                local.name = trimmed
                local.synced = false
                local.updatedAt = Date()
                try? context.save()
            }
        }

        if activeSavedRouteId == route.localId || activeSavedRouteId == route.id || activeSavedRouteId == route.serverId {
            activeSavedRouteName = trimmed
        }

        if isUserLoggedIn && isCloudSyncEnabled {
            await syncService?.syncPendingSavedRoutes()
        }
        await loadSavedRoutes()
    }

    @MainActor
    func deleteSavedRoute(_ route: SavedRoute) async {
        if let context = modelContext {
            let descriptor = FetchDescriptor<LocalSavedRoute>()
            if let local = try? context.fetch(descriptor).first(where: {
                $0.id == route.localId || $0.id == route.id || ($0.serverId != nil && $0.serverId == route.serverId)
            }) {
                if local.serverId != nil && !(isUserLoggedIn && isCloudSyncEnabled) {
                    local.deleted = true
                    local.synced = false
                } else {
                    if let serverId = local.serverId, isUserLoggedIn && isCloudSyncEnabled {
                        do {
                            try await apiService.deleteSavedRoute(serverId: serverId)
                            context.delete(local)
                        } catch APIError.unauthorized {
                            expireAuthenticationSession()
                            local.deleted = true
                            local.synced = false
                        } catch {
                            local.deleted = true
                            local.synced = false
                        }
                    } else {
                        context.delete(local)
                    }
                }
                try? context.save()
            }
        }

        if activeSavedRouteId == route.localId || activeSavedRouteId == route.id || activeSavedRouteId == route.serverId {
            activeSavedRouteId = nil
            activeSavedRouteName = nil
        }
        savedRoutes.removeAll { $0.id == route.id || ($0.localId != nil && $0.localId == route.localId) }
        await loadSavedRoutes()
    }

    func selectSavedRoute(_ route: SavedRoute) {
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = false
        clearSharedRouteViewState()
        startGeocodeTask?.cancel()
        endGeocodeTask?.cancel()
        selectedPlayground = nil
        selectedPresetName = nil
        isWeightsLocked = false
        routeResponse = nil
        routingError = nil
        activeSavedRouteId = route.localId ?? route.id
        activeSavedRouteName = route.name
        selectedStartName = route.startPointName.isEmpty
            ? String(format: "%.4f, %.4f", route.startLat, route.startLon)
            : route.startPointName
        selectedDestinationName = route.endPointName.isEmpty
            ? String(format: "%.4f, %.4f", route.endLat, route.endLon)
            : route.endPointName
        startLocation = route.startCoordinate
        endLocation = route.endCoordinate
        waypoints = route.waypoints
        syncAutomaticRegion(
            forceAuto: true,
            preferredAnchor: .start,
            explicitCoordinate: route.startCoordinate,
            explicitRegionId: route.region
        )

        Task {
            await fetchRoute()
        }
    }

    // MARK: - Public Route Sharing

    func clearSharedRouteViewState() {
        isViewingSharedRoute = false
        activeSharedWeightsOverride = nil
        activeSharedOffsetsOverride = nil
    }

    private func sharePublicOrigin() -> String {
        let base = apiService.getBaseURL().trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        if base.contains("localhost") || base.contains("127.0.0.1") {
            return base
        }
        return "https://bike.lockdev.com"
    }

    func buildStatelessShareURL(
        name: String,
        startLat: Double,
        startLon: Double,
        endLat: Double,
        endLon: Double,
        startPointName: String,
        endPointName: String,
        waypoints: [RouteWaypoint],
        region: String
    ) -> URL? {
        guard var components = URLComponents(string: sharePublicOrigin() + "/") else { return nil }
        var items: [URLQueryItem] = [
            URLQueryItem(name: "start", value: String(format: "%.6f,%.6f", startLat, startLon)),
            URLQueryItem(name: "end", value: String(format: "%.6f,%.6f", endLat, endLon)),
        ]
        let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedName.isEmpty {
            items.append(URLQueryItem(name: "name", value: String(trimmedName.prefix(160))))
        }
        let trimmedStart = startPointName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedStart.isEmpty {
            items.append(URLQueryItem(name: "sn", value: String(trimmedStart.prefix(200))))
        }
        let trimmedEnd = endPointName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedEnd.isEmpty {
            items.append(URLQueryItem(name: "en", value: String(trimmedEnd.prefix(200))))
        }
        if !waypoints.isEmpty {
            let encodedWaypoints = waypoints.prefix(25).map { wp in
                String(format: "%.6f,%.6f", wp.lat, wp.lon)
            }.joined(separator: ";")
            if !encodedWaypoints.isEmpty {
                items.append(URLQueryItem(name: "wp", value: encodedWaypoints))
            }
        }
        if !region.isEmpty {
            items.append(URLQueryItem(name: "region", value: String(region.prefix(64))))
        }
        components.queryItems = items
        return components.url
    }

    @MainActor
    func createShareURLForCurrentRoute() async -> URL? {
        guard let start = startLocation, let end = endLocation else { return nil }
        let startLabel = selectedStartName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let endLabel = (selectedDestinationName ?? selectedPlayground?.name)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let routeName = suggestedSavedRouteName()
        let activeWeights = activeSharedWeightsOverride ?? weights
        let activeOffsets = activeSharedOffsetsOverride ?? routeOffsets

        return await createShareURL(
            payload: SharedRouteCreatePayload(
                name: routeName,
                startLat: start.latitude,
                startLon: start.longitude,
                endLat: end.latitude,
                endLon: end.longitude,
                startPointName: startLabel,
                endPointName: endLabel,
                waypoints: waypoints,
                region: activeRegionId,
                weights: activeWeights.isEmpty ? nil : activeWeights,
                offsets: activeOffsets.isEmpty ? nil : activeOffsets,
                totalLengthMeters: routeResponse?.totalLengthMeters,
                elevationGainMeters: routeResponse?.elevationSummary?.totalAscentMeters
            )
        )
    }

    @MainActor
    func createShareURL(for savedRoute: SavedRoute) async -> URL? {
        await createShareURL(
            payload: SharedRouteCreatePayload(
                name: savedRoute.name,
                startLat: savedRoute.startLat,
                startLon: savedRoute.startLon,
                endLat: savedRoute.endLat,
                endLon: savedRoute.endLon,
                startPointName: savedRoute.startPointName,
                endPointName: savedRoute.endPointName,
                waypoints: savedRoute.waypoints,
                region: savedRoute.region.isEmpty ? activeRegionId : savedRoute.region,
                weights: weights.isEmpty ? nil : weights,
                offsets: routeOffsets.isEmpty ? nil : routeOffsets,
                totalLengthMeters: savedRoute.totalLengthMeters,
                elevationGainMeters: nil
            )
        )
    }

    @MainActor
    private func createShareURL(payload: SharedRouteCreatePayload) async -> URL? {
        isSharingRoute = true
        defer { isSharingRoute = false }

        do {
            let shared = try await apiService.createSharedRoute(payload)
            if !shared.shareToken.isEmpty,
               let url = URL(string: "\(sharePublicOrigin())/?share=\(shared.shareToken)") {
                return url
            }
            if let fallbackUrl = URL(string: shared.shareUrl) {
                return fallbackUrl
            }
        } catch {
            print("Failed to create short share URL, falling back to stateless link: \(error.localizedDescription)")
        }

        return buildStatelessShareURL(
            name: payload.name,
            startLat: payload.startLat,
            startLon: payload.startLon,
            endLat: payload.endLat,
            endLon: payload.endLon,
            startPointName: payload.startPointName,
            endPointName: payload.endPointName,
            waypoints: payload.waypoints,
            region: payload.region
        )
    }

    @MainActor
    @discardableResult
    func handleIncomingShareURL(_ url: URL) async -> Bool {
        if !isConfigLoaded {
            await loadConfiguration()
        }
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return false }
        let queryItems = components.queryItems ?? []
        let lookup: [String: String] = Dictionary(
            queryItems.compactMap { item in
                guard let value = item.value else { return nil }
                return (item.name, value)
            },
            uniquingKeysWith: { first, _ in first }
        )

        if let token = lookup["share"]?.trimmingCharacters(in: .whitespacesAndNewlines), !token.isEmpty {
            do {
                let shared = try await apiService.fetchSharedRoute(token: token)
                applySharedRoute(
                    name: shared.name,
                    start: shared.startCoordinate,
                    end: shared.endCoordinate,
                    startName: shared.startPointName,
                    endName: shared.endPointName,
                    waypoints: shared.waypoints,
                    region: shared.region,
                    weights: shared.weights,
                    offsets: shared.offsets
                )
                return true
            } catch {
                print("Failed to load incoming shared route \(token): \(error.localizedDescription)")
                return false
            }
        }

        if let startRaw = lookup["start"],
           let endRaw = lookup["end"],
           let startCoord = parseCoordinateText(startRaw),
           let endCoord = parseCoordinateText(endRaw) {
            let wpItems: [RouteWaypoint] = (lookup["wp"] ?? "")
                .split(separator: ";")
                .prefix(25)
                .compactMap { parseCoordinateText(String($0)) }
                .map { RouteWaypoint(coordinate: $0) }
            var parsedWeights: [String: Double]? = nil
            if let rawW = lookup["w"], !rawW.isEmpty {
                var merged = defaultRouteWeights()
                var hadAny = false
                for pair in rawW.split(separator: ",").prefix(24) {
                    let parts = pair.split(separator: ":", maxSplits: 1)
                    if parts.count == 2, let val = Double(parts[1].trimmingCharacters(in: .whitespaces)) {
                        merged[String(parts[0].trimmingCharacters(in: .whitespaces))] = val
                        hadAny = true
                    }
                }
                if hadAny { parsedWeights = merged }
            }
            applySharedRoute(
                name: lookup["name"] ?? "Shared Bike Route",
                start: startCoord,
                end: endCoord,
                startName: lookup["sn"] ?? "",
                endName: lookup["en"] ?? "",
                waypoints: wpItems,
                region: lookup["region"] ?? "",
                weights: parsedWeights,
                offsets: nil
            )
            return true
        }

        return false
    }

    @MainActor
    private func applySharedRoute(
        name: String,
        start: CLLocationCoordinate2D,
        end: CLLocationCoordinate2D,
        startName: String,
        endName: String,
        waypoints: [RouteWaypoint],
        region: String,
        weights: [String: Double]?,
        offsets: [String: Double]?
    ) {
        startGeocodeTask?.cancel()
        endGeocodeTask?.cancel()
        selectedPlayground = nil
        selectedPresetName = nil
        activeSavedRouteId = nil
        isWeightsLocked = false
        routeResponse = nil
        routingError = nil

        isViewingSharedRoute = true
        lastRouteWasLiveDrag = false
        lastRouteWasWaypointEdit = false
        activeSharedWeightsOverride = (weights?.isEmpty == false) ? weights : nil
        activeSharedOffsetsOverride = (offsets?.isEmpty == false) ? offsets : nil
        activeSavedRouteName = name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "Shared Bike Route" : name
        selectedStartName = startName.isEmpty ? String(format: "%.4f, %.4f", start.latitude, start.longitude) : startName
        selectedDestinationName = endName.isEmpty ? String(format: "%.4f, %.4f", end.latitude, end.longitude) : endName
        startLocation = start
        endLocation = end
        self.waypoints = waypoints
        syncAutomaticRegion(
            forceAuto: true,
            preferredAnchor: .start,
            explicitCoordinate: start,
            explicitRegionId: region
        )

        Task {
            await fetchRoute()
        }
    }

    @MainActor
    func createRouteTuningProfile(name: String, weights: [String: Double], offsets: [String: Double] = [:]) async {
        guard let context = modelContext else { return }
        let profile = LocalRouteTuningProfile(
            name: name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "Routing Profile" : name,
            weights: weights,
            offsets: offsets,
            isDefault: routeTuningProfiles.isEmpty,
            userId: currentUserId,
            synced: false
        )
        context.insert(profile)
        try? context.save()
        activeRouteTuningProfileId = profile.id
        UserDefaults.standard.set(profile.id, forKey: "active_route_tuning_profile_id")
        if isUserLoggedIn && isCloudSyncEnabled {
            await syncService?.syncPendingRouteTuningProfiles()
        }
        await loadRouteTuningProfiles()
    }

    @MainActor
    func saveActiveRouteTuningProfile() async {
        guard let activeId = activeRouteTuningProfileId else {
            await createRouteTuningProfile(name: "Custom Routing Profile")
            return
        }
        await saveRouteTuningProfile(id: activeId, name: nil, weights: weights, offsets: routeOffsets)
    }

    @MainActor
    func saveRouteTuningProfile(id: String, name: String?, weights: [String: Double], offsets: [String: Double] = [:]) async {
        guard let context = modelContext else { return }
        do {
            let descriptor = FetchDescriptor<LocalRouteTuningProfile>()
            if let profile = try context.fetch(descriptor).first(where: { $0.id == id || $0.serverId == id }) {
                if let name {
                    profile.name = name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "Routing Profile" : name
                }
                profile.weights = weights
                profile.offsets = offsets
                profile.synced = false
                profile.updatedAt = Date()
                try context.save()
                self.weights = weights
                self.routeOffsets = offsets
                activeRouteTuningProfileId = profile.id
                UserDefaults.standard.set(profile.id, forKey: "active_route_tuning_profile_id")
                if isUserLoggedIn && isCloudSyncEnabled {
                    await syncService?.syncPendingRouteTuningProfiles()
                }
                await loadRouteTuningProfiles()
                await fetchRoute()
            }
        } catch {
            print("Failed to save route tuning profile: \(error.localizedDescription)")
        }
    }

    @MainActor
    func deleteActiveRouteTuningProfile() async {
        guard modelContext != nil, let activeId = activeRouteTuningProfileId else { return }
        await deleteRouteTuningProfile(id: activeId)
    }

    @MainActor
    func deleteRouteTuningProfile(id: String) async {
        guard let context = modelContext else { return }
        do {
            let descriptor = FetchDescriptor<LocalRouteTuningProfile>()
            if let profile = try context.fetch(descriptor).first(where: { $0.id == id || $0.serverId == id }) {
                if let serverId = profile.serverId, isUserLoggedIn && isCloudSyncEnabled {
                    try? await apiService.deleteRouteTuningProfile(serverId: serverId)
                    context.delete(profile)
                } else if profile.serverId != nil {
                    profile.deleted = true
                    profile.synced = false
                } else {
                    context.delete(profile)
                }
                try context.save()
            }
            if activeRouteTuningProfileId == id {
                activeRouteTuningProfileId = nil
                UserDefaults.standard.removeObject(forKey: "active_route_tuning_profile_id")
                resetWeights()
            }
            await loadRouteTuningProfiles()
        } catch {
            print("Failed to delete route tuning profile: \(error.localizedDescription)")
        }
    }

    @MainActor
    func setActiveRouteTuningProfileDefault() async {
        guard let context = modelContext, let activeId = activeRouteTuningProfileId else { return }
        do {
            let descriptor = FetchDescriptor<LocalRouteTuningProfile>()
            let profiles = try context.fetch(descriptor)
            for profile in profiles {
                let shouldBeDefault = profile.id == activeId || profile.serverId == activeId
                if profile.isDefault != shouldBeDefault {
                    profile.isDefault = shouldBeDefault
                    profile.synced = false
                    profile.updatedAt = Date()
                }
            }
            try context.save()
            if isUserLoggedIn && isCloudSyncEnabled {
                await syncService?.syncPendingRouteTuningProfiles()
            }
            await loadRouteTuningProfiles()
        } catch {
            print("Failed to update default route tuning profile: \(error.localizedDescription)")
        }
    }

    func fetchRoute() async {
        guard let start = startLocation, let end = endLocation else { return }
        routeRequestSeq += 1
        let requestSeq = routeRequestSeq
        
        await MainActor.run {
            self.isLoadingRoute = true
            self.routingError = nil
        }

        if let routeType = presets.first(where: { $0.name == selectedPresetName })?.routeType,
           routeType == "b180" || routeType == "b360" {
            do {
                await apiService.sendRouteAnalyticsEvent(RouteAnalyticsEventRequest(
                    eventType: "official_route_selected",
                    routeType: routeType,
                    routeId: nil,
                    startLat: start.latitude,
                    startLon: start.longitude,
                    endLat: end.latitude,
                    endLon: end.longitude,
                    waypointCount: waypoints.count,
                    totalLengthMeters: nil,
                    totalWeight: nil,
                    segmentCount: nil,
                    startPointName: nil,
                    endPointName: selectedPresetName,
                    weights: nil,
                    offsets: nil,
                    source: "ios",
                    clientSessionId: apiService.analyticsSessionId,
                    metadata: ["preset_name": selectedPresetName ?? ""]
                ))
                let response = try await apiService.fetchOfficialLoopRoute(routeType: routeType)
                guard requestSeq == self.routeRequestSeq, self.startLocation != nil, self.endLocation != nil else { return }
                await apiService.sendRouteAnalyticsEvent(RouteAnalyticsEventRequest(
                    eventType: "route_rendered",
                    routeType: routeType,
                    routeId: nil,
                    startLat: start.latitude,
                    startLon: start.longitude,
                    endLat: end.latitude,
                    endLon: end.longitude,
                    waypointCount: waypoints.count,
                    totalLengthMeters: response.totalLengthMeters,
                    totalWeight: response.totalWeight,
                    segmentCount: response.segments.count,
                    startPointName: nil,
                    endPointName: selectedPresetName,
                    weights: nil,
                    offsets: nil,
                    source: "ios",
                    clientSessionId: apiService.analyticsSessionId,
                    metadata: ["render_source": "official_geojson"]
                ))
                await MainActor.run {
                    guard requestSeq == self.routeRequestSeq, self.startLocation != nil, self.endLocation != nil else { return }
                    self.routeResponse = response
                    self.isLoadingRoute = false
                }
            } catch {
                await MainActor.run {
                    guard requestSeq == self.routeRequestSeq, self.startLocation != nil, self.endLocation != nil else { return }
                    self.routingError = error.localizedDescription
                    self.isLoadingRoute = false
                }
            }
            return
        }
        
        let effectiveWeights = activeSharedWeightsOverride ?? weights
        let effectiveOffsets = activeSharedOffsetsOverride ?? routeOffsets
        
        let request = RouteRequest(
            region: activeRegionId,
            startLat: start.latitude,
            startLon: start.longitude,
            endLat: end.latitude,
            endLon: end.longitude,
            waypoints: waypoints,
            weights: effectiveWeights,
            offsets: effectiveOffsets
        )
        
        do {
            let response = try await apiService.fetchRoute(request: request)
            guard requestSeq == self.routeRequestSeq, self.startLocation != nil, self.endLocation != nil else { return }
            await apiService.sendRouteAnalyticsEvent(RouteAnalyticsEventRequest(
                eventType: "route_rendered",
                routeType: "dynamic",
                routeId: nil,
                startLat: start.latitude,
                startLon: start.longitude,
                endLat: end.latitude,
                endLon: end.longitude,
                waypointCount: waypoints.count,
                totalLengthMeters: response.totalLengthMeters,
                totalWeight: response.totalWeight,
                segmentCount: response.segments.count,
                startPointName: nil,
                endPointName: selectedDestinationName,
                weights: weights,
                offsets: routeOffsets,
                source: "ios",
                clientSessionId: apiService.analyticsSessionId,
                metadata: ["selected_preset_name": selectedPresetName ?? ""]
            ))
            await MainActor.run {
                guard requestSeq == self.routeRequestSeq, self.startLocation != nil, self.endLocation != nil else { return }
                self.routeResponse = response
                self.isLoadingRoute = false
            }
        } catch {
            await MainActor.run {
                guard requestSeq == self.routeRequestSeq, self.startLocation != nil, self.endLocation != nil else { return }
                self.routingError = error.localizedDescription
                self.isLoadingRoute = false
            }
        }
    }

    private func loadLocalFallbacks() {
        // Fallbacks matching the initial preset items if backend is unreachable on first run
        self.unifiedRoutingEnabled = true
        self.serviceBbox = OfflineMapManager.frontRangeServiceBbox
        self.routingRegions = [
            RoutingRegion(
                id: "boulder",
                name: "Boulder",
                bbox: [39.96, -105.30, 40.09, -105.18],
                center: [40.015, -105.24],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 0
            ),
            RoutingRegion(
                id: "broomfield",
                name: "Broomfield",
                bbox: [39.88, -105.17, 40.03, -104.98],
                center: [39.94, -105.075],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 1
            ),
            RoutingRegion(
                id: "louisville_lafayette",
                name: "Louisville & Lafayette",
                bbox: [39.96, -105.17, 40.02, -105.07],
                center: [39.985, -105.115],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 2
            ),
            RoutingRegion(
                id: "superior",
                name: "Superior",
                bbox: [39.915, -105.195, 39.962, -105.125],
                center: [39.946, -105.162],
                defaultZoom: 14,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 3
            ),
            RoutingRegion(
                id: "erie",
                name: "Erie",
                bbox: [40.02, -105.095, 40.085, -104.995],
                center: [40.050, -105.050],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 4
            ),
            RoutingRegion(
                id: "westminster",
                name: "Westminster",
                bbox: [39.85, -105.12, 39.91, -104.99],
                center: [39.885, -105.055],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 5
            ),
            RoutingRegion(
                id: "arvada",
                name: "Arvada",
                bbox: [39.77, -105.19, 39.86, -105.03],
                center: [39.810, -105.100],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 6
            ),
            RoutingRegion(
                id: "golden",
                name: "Golden",
                bbox: [39.71, -105.26, 39.79, -105.15],
                center: [39.755, -105.221],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 7
            ),
            RoutingRegion(
                id: "lakewood",
                name: "Lakewood & Wheat Ridge",
                bbox: [39.66, -105.17, 39.79, -105.04],
                center: [39.725, -105.095],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 8
            ),
            RoutingRegion(
                id: "denver",
                name: "Denver",
                bbox: [39.65, -105.06, 39.80, -104.88],
                center: [39.745, -104.990],
                defaultZoom: 12,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 9
            ),
            RoutingRegion(
                id: "englewood",
                name: "Englewood & Sheridan",
                bbox: [39.62, -105.05, 39.675, -104.96],
                center: [39.648, -104.995],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 10
            ),
            RoutingRegion(
                id: "littleton",
                name: "Littleton",
                bbox: [39.565, -105.08, 39.635, -104.96],
                center: [39.608, -105.017],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 11
            ),
            RoutingRegion(
                id: "greenwood_village",
                name: "Greenwood Village & Cherry Creek",
                bbox: [39.595, -104.97, 39.665, -104.80],
                center: [39.622, -104.890],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 12
            ),
            RoutingRegion(
                id: "centennial",
                name: "Centennial",
                bbox: [39.555, -105.00, 39.605, -104.80],
                center: [39.580, -104.895],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 13
            ),
            RoutingRegion(
                id: "highlands_ranch",
                name: "Highlands Ranch",
                bbox: [39.52, -105.06, 39.575, -104.88],
                center: [39.550, -104.970],
                defaultZoom: 13,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 14
            ),
            RoutingRegion(
                id: "aurora",
                name: "Aurora",
                bbox: [39.595, -104.88, 39.775, -104.70],
                center: [39.710, -104.810],
                defaultZoom: 12,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 15
            ),
            RoutingRegion(
                id: "thornton_northglenn",
                name: "Thornton & Northglenn",
                bbox: [39.85, -105.01, 39.99, -104.87],
                center: [39.905, -104.965],
                defaultZoom: 12,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 16
            ),
            RoutingRegion(
                id: "brighton_commerce_city",
                name: "Brighton & Commerce City",
                bbox: [39.775, -104.96, 40.04, -104.70],
                center: [39.885, -104.845],
                defaultZoom: 12,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 17
            ),
            RoutingRegion(
                id: "longmont",
                name: "Longmont & Lyons",
                bbox: [40.10, -105.30, 40.25, -104.96],
                center: [40.167, -105.102],
                defaultZoom: 12,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 18
            ),
            RoutingRegion(
                id: "loveland_berthoud",
                name: "Loveland & Berthoud",
                bbox: [40.27, -105.26, 40.42, -104.93],
                center: [40.380, -105.075],
                defaultZoom: 12,
                capabilities: RoutingRegionCapabilities(playgrounds: true, officialRoutes: true),
                displayOrder: 19
            )
        ]
        self.defaultRegionId = "boulder"
        self.presets = [
            PresetConfig(name: "Boulder Loops B-180", desc: "12 mi scenic loop (Valmont Park)", start: [40.030, -105.234], end: [40.030, -105.234], waypoints: [
                RouteWaypoint(lat: 40.033, lon: -105.253, kind: .via),
                RouteWaypoint(lat: 40.038, lon: -105.263, kind: .via),
                RouteWaypoint(lat: 40.028, lon: -105.281, kind: .via),
                RouteWaypoint(lat: 40.028, lon: -105.283, kind: .via),
                RouteWaypoint(lat: 40.021, lon: -105.291, kind: .via),
                RouteWaypoint(lat: 40.015, lon: -105.292, kind: .via),
                RouteWaypoint(lat: 40.014, lon: -105.275, kind: .via),
                RouteWaypoint(lat: 40.015, lon: -105.253, kind: .via)
            ], routeType: "b180"),
            PresetConfig(name: "Boulder Loops B-360", desc: "24 mi grand loop (Valmont Park)", start: [40.030, -105.234], end: [40.030, -105.234], waypoints: [
                RouteWaypoint(lat: 40.034, lon: -105.225, kind: .via),
                RouteWaypoint(lat: 40.052, lon: -105.207, kind: .via),
                RouteWaypoint(lat: 40.054, lon: -105.228, kind: .via),
                RouteWaypoint(lat: 40.040, lon: -105.249, kind: .via),
                RouteWaypoint(lat: 40.046, lon: -105.265, kind: .via),
                RouteWaypoint(lat: 40.060, lon: -105.275, kind: .via),
                RouteWaypoint(lat: 40.039, lon: -105.289, kind: .via),
                RouteWaypoint(lat: 40.028, lon: -105.289, kind: .via),
                RouteWaypoint(lat: 40.015, lon: -105.292, kind: .via),
                RouteWaypoint(lat: 39.998, lon: -105.283, kind: .via),
                RouteWaypoint(lat: 39.991, lon: -105.263, kind: .via),
                RouteWaypoint(lat: 39.986, lon: -105.238, kind: .via),
                RouteWaypoint(lat: 39.981, lon: -105.233, kind: .via),
                RouteWaypoint(lat: 39.998, lon: -105.228, kind: .via),
                RouteWaypoint(lat: 40.030, lon: -105.210, kind: .via)
            ], routeType: "b360")
        ]
        
        self.weightsMetadata = [
            WeightConfig(key: "separated_path", name: "Separated Paths", description: "Multi-use paths, greenways", webIcon: "fa-leaf", iosIcon: "leaf.fill", min: 0.3, max: 2.0, step: 0.1, default: 0.5),
            WeightConfig(key: "sharrow_minor", name: "Quiet Streets (Sharrows)", description: "Quiet streets with sharrows", webIcon: "fa-shield-halved", iosIcon: "shield.fill", min: 0.5, max: 5.0, step: 0.1, default: 1.5),
            WeightConfig(key: "residential", name: "Residential Streets", description: "Quiet side streets", webIcon: "fa-house", iosIcon: "house.fill", min: 0.5, max: 5.0, step: 0.1, default: 0.7),
            WeightConfig(key: "sidewalk", name: "Sidewalk Routing", description: "Pedestrian ways, slow speed", webIcon: "fa-person-walking", iosIcon: "figure.walk", min: 1.0, max: 10.0, step: 0.5, default: 2.0),
            WeightConfig(key: "busy_with_lane", name: "Busy Roads w/ Bike Lane", description: "Secondary roads with lanes", webIcon: "fa-road", iosIcon: "road.lanes", min: 2.0, max: 15.0, step: 0.5, default: 5.0),
            WeightConfig(key: "busy_with_sharrow", name: "Busy Roads w/ Sharrows", description: "Arterials with sharrows", webIcon: "fa-triangle-exclamation", iosIcon: "exclamationmark.triangle.fill", min: 3.0, max: 25.0, step: 1.0, default: 8.0),
            WeightConfig(key: "busy_undesignated", name: "Busy Roads (Undesignated)", description: "Arterials without bike infrastructure", webIcon: "fa-skull", iosIcon: "skull", min: 5.0, max: 50.0, step: 1.0, default: 15.0),
            WeightConfig(key: "sidewalk_forced", name: "Sidewalk on 4+ Lanes", description: "Forced sidewalk walk on 4+ lane roads", webIcon: "fa-ban", iosIcon: "nosign", min: 2.0, max: 20.0, step: 1.0, default: 6.0),
            WeightConfig(key: "crossing_safe", name: "Safe Crossings", description: "Signalized, beacon-flashing, or bike crossings", webIcon: "fa-traffic-light", iosIcon: "trafficlight.fill", min: 0.5, max: 3.0, step: 0.1, default: 1.0),
            WeightConfig(key: "crossing_unsafe", name: "Unsignalized Crossings", description: "Unmarked or non-signalized busy street crossings", webIcon: "fa-triangle-exclamation", iosIcon: "exclamationmark.triangle.fill", min: 1.0, max: 10.0, step: 0.5, default: 6.0),
            WeightConfig(key: "stress_low", name: "Low Stress Modifier", description: "Additional multiplier applied to low stress roads", webIcon: "fa-heart-circle-check", iosIcon: "heart.text.square.fill", min: 0.5, max: 1.5, step: 0.1, default: 0.7),
            WeightConfig(key: "stress_high", name: "High Stress Modifier", description: "Additional penalty applied to high stress roads", webIcon: "fa-circle-exclamation", iosIcon: "exclamationmark.circle.fill", min: 1.0, max: 10.0, step: 0.5, default: 2.0),
            WeightConfig(key: "offstreet_multiuse", name: "Multi-Use Path Modifier", description: "Additional multiplier applied to off-street paths", webIcon: "fa-tree-city", iosIcon: "tree.fill", min: 0.5, max: 1.5, step: 0.1, default: 0.8),
            WeightConfig(key: "ebike_restricted", name: "E-Bike Prohibited Penalty", description: "Additional penalty applied if e-bikes are prohibited", webIcon: "fa-bolt-lightning", iosIcon: "bolt.fill", min: 1.0, max: 10.0, step: 0.5, default: 1.0),
            WeightConfig(key: "hill_penalty", name: "Hill Avoidance", description: "Uphill penalty strength for steep grades (>3% and >6%); 0 ignores hills", webIcon: "fa-mountain", iosIcon: "mountain.2.fill", min: 0.0, max: 3.0, step: 0.25, default: 1.0),
            WeightConfig(key: "signed_bike_route", name: "Signed Bike Routes", description: "Modest preference bonus for OSM signed bicycle routes (LCN / RCN / NCN)", webIcon: "fa-signs-post", iosIcon: "signpost.right.fill", min: 0.7, max: 1.2, step: 0.05, default: 0.9)
        ]
        
        var newWeights: [String: Double] = [:]
        for w in weightsMetadata {
            newWeights[w.key] = w.default
        }
        self.weights = newWeights
    }

    /// Load telemetry route history from both remote server (if sync is enabled) and SwiftData.
    @MainActor
    func loadHistory() async {
        let currentUserId = AuthSessionStore.shared.userId
        let isSyncActive = isUserLoggedIn && isCloudSyncEnabled

        debugLog("loadHistory started. isUserLoggedIn: \(isUserLoggedIn), isCloudSyncEnabled: \(isCloudSyncEnabled), currentUserId: \(currentUserId ?? "nil")")
        
        var serverRoutes: [PastRoute] = []
        
        // 1. Fetch remote routes if cloud sync is active
        if isSyncActive {
            do {
                serverRoutes = try await apiService.fetchHistory(routeIds: nil)
                debugLog("loadHistory: Fetched \(serverRoutes.count) remote routes from server.")
            } catch {
                if case APIError.unauthorized = error {
                    expireAuthenticationSession()
                }
                debugLog("loadHistory: Failed to load telemetry history from server: \(error.localizedDescription)")
                print("Failed to load telemetry history from server: \(error.localizedDescription)")
            }
        }
        
        // 2. Fetch local routes from SwiftData
        var localRoutes: [PastRoute] = []
        var deletedRouteIds = pendingRouteDeletionIds
        if let context = modelContext {
            do {
                let descriptor = FetchDescriptor<LocalRoute>(
                    sortBy: [SortDescriptor(\.startedAt, order: .reverse)]
                )
                let allLocalRoutes = try context.fetch(descriptor)
                
                // Track deleted routes to filter remote/server routes
                for r in allLocalRoutes {
                    if r.deleted {
                        deletedRouteIds.insert(r.id)
                        if let serverId = r.serverId {
                            deletedRouteIds.insert(serverId)
                        }
                    }
                }

                // Filter routes depending on auth context
                let filteredLocalRoutes = allLocalRoutes.filter { r in
                    if r.deleted { return false }
                    if let userId = currentUserId {
                        // Signed-in: Show user's routes and unsynced guest routes
                        return r.userId == userId || r.userId == nil
                    } else {
                        // Guest: Show only guest routes
                        return r.userId == nil
                    }
                }
                
                localRoutes = filteredLocalRoutes.map { $0.toPastRoute }
                debugLog("loadHistory: Fetched \(allLocalRoutes.count) raw local routes, \(localRoutes.count) filtered local routes. Deleted local IDs: \(deletedRouteIds)")
            } catch {
                debugLog("loadHistory: Failed to load local routes from SwiftData: \(error.localizedDescription)")
                print("Failed to load local routes from SwiftData: \(error.localizedDescription)")
            }
        } else {
            debugLog("loadHistory: modelContext is nil!")
        }
        
        // 3. Combine and sort
        var combinedMap: [String: PastRoute] = [:]
        for r in serverRoutes {
            if !deletedRouteIds.contains(r.id) {
                combinedMap[r.id] = r
            }
        }
        for r in localRoutes {
            combinedMap[r.id] = r
        }

        self.pastRoutes = combinedMap.values.sorted(by: { $0.date > $1.date })
        debugLog("loadHistory completed. self.pastRoutes count: \(self.pastRoutes.count)")
        print("Loaded \(self.pastRoutes.count) past routes (Local: \(localRoutes.count), Server: \(serverRoutes.count)).")
    }

    /// Resolve a just-completed route from SwiftData without waiting for cloud history.
    @MainActor
    func loadCompletedRouteFromLocalStore(routeId: String) -> PastRoute? {
        guard let context = modelContext else { return nil }

        do {
            let descriptor = FetchDescriptor<LocalRoute>()
            guard let localRoute = try context.fetch(descriptor).first(where: {
                $0.id == routeId || $0.serverId == routeId
            }) else {
                return nil
            }

            let completedRoute = localRoute.toPastRoute
            pastRoutes.removeAll { $0.id == completedRoute.id }
            pastRoutes.append(completedRoute)
            pastRoutes.sort { $0.date > $1.date }
            return completedRoute
        } catch {
            debugLog("loadCompletedRouteFromLocalStore failed for \(routeId): \(error.localizedDescription)")
            return nil
        }
    }
    
    func selectHistoryRoute(_ route: PastRoute) async {
        await loadHistoryRouteDetails(route, activateSelection: true)
    }

    func preloadHistoryRouteDetails(_ route: PastRoute) async {
        await loadHistoryRouteDetails(route, activateSelection: false)
    }

    private func loadHistoryRouteDetails(_ route: PastRoute, activateSelection: Bool) async {
        // First, check if we have the route with detailed ticks locally in SwiftData
        if let context = modelContext {
            let routeId = route.id
            let descriptor = FetchDescriptor<LocalRoute>()
            if let localRoute = try? context.fetch(descriptor).first(where: { $0.id == routeId || $0.serverId == routeId }) {
                await MainActor.run {
                    if activateSelection {
                        self.selectedHistoryRoute = route
                    }
                    let sortedTicks = localRoute.ticks.sorted { $0.timestamp < $1.timestamp }.map { $0.toNavigationTick }
                    self.selectedHistoryRouteTicks = sortedTicks
                    
                    var routeGeojsonObj: GeoJSONFeatureCollection? = nil
                    if let geojsonStr = localRoute.routeGeojson,
                       let geojsonData = geojsonStr.data(using: .utf8) {
                        routeGeojsonObj = try? JSONDecoder().decode(GeoJSONFeatureCollection.self, from: geojsonData)
                    }
                    
                    self.selectedHistoryRouteDetails = DetailedRouteResponse(
                        id: localRoute.id,
                        displayName: localRoute.displayName,
                        notes: localRoute.notes,
                        startPointName: localRoute.startPointName,
                        endPointName: localRoute.endPointName,
                        startNearName: localRoute.startNearName,
                        endNearName: localRoute.endNearName,
                        startLat: localRoute.startLat,
                        startLon: localRoute.startLon,
                        endLat: localRoute.endLat,
                        endLon: localRoute.endLon,
                        totalLengthMeters: localRoute.totalLengthMeters,
                        totalEstimatedTimeSeconds: localRoute.totalEstimatedTimeSeconds,
                        status: localRoute.status,
                        startedAt: localRoute.startedAt,
                        endedAt: localRoute.endedAt,
                        endedLat: localRoute.endedLat,
                        endedLon: localRoute.endedLon,
                        actualDistanceMeters: localRoute.actualDistanceMeters,
                        actualDurationSeconds: localRoute.actualDurationSeconds,
                        averageSpeed: localRoute.averageSpeed,
                        deviceType: localRoute.deviceType,
                        weights: localRoute.weights,
                        routeGeojson: routeGeojsonObj,
                        ticks: sortedTicks
                    )
                    
                    if activateSelection {
                        self.startLocation = nil
                        self.endLocation = nil
                        self.waypoints = []
                        self.routeResponse = nil
                        let historyCoord = sortedTicks.first.map { CLLocationCoordinate2D(latitude: $0.lat, longitude: $0.lon) }
                            ?? CLLocationCoordinate2D(latitude: route.startLat, longitude: route.startLon)
                        self.syncAutomaticRegion(forceAuto: true, explicitCoordinate: historyCoord)
                    }
                }
                return
            }
        }
        
        // Fallback: load details from backend server
        do {
            let details = try await apiService.fetchRouteDetails(routeId: route.id)
            await MainActor.run {
                if activateSelection {
                    self.selectedHistoryRoute = route
                }
                self.selectedHistoryRouteTicks = details.ticks.sorted { $0.timestamp < $1.timestamp }
                self.selectedHistoryRouteDetails = details
                
                if activateSelection {
                    self.startLocation = nil
                    self.endLocation = nil
                    self.waypoints = []
                    self.routeResponse = nil
                    let historyCoord = self.selectedHistoryRouteTicks.first.map { CLLocationCoordinate2D(latitude: $0.lat, longitude: $0.lon) }
                        ?? CLLocationCoordinate2D(latitude: route.startLat, longitude: route.startLon)
                    self.syncAutomaticRegion(forceAuto: true, explicitCoordinate: historyCoord)
                }
            }
        } catch {
            print("Failed to load history route details: \(error.localizedDescription)")
        }
    }
    
    func clearHistorySelection() {
        self.selectedHistoryRoute = nil
        self.selectedHistoryRouteTicks = []
        self.selectedHistoryRouteDetails = nil
        self.syncAutomaticRegion()
    }

    @MainActor
    @discardableResult
    func updateHistoryRoute(_ route: PastRoute, displayName: String, notes: String) async -> PastRoute? {
        let trimmedDisplayName = displayName.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedNotes = notes.trimmingCharacters(in: .whitespacesAndNewlines)
        var updatedRoute: PastRoute?

        if let context = modelContext {
            do {
                let routeId = route.id
                let descriptor = FetchDescriptor<LocalRoute>()
                if let localRoute = try context.fetch(descriptor).first(where: { $0.id == routeId || $0.serverId == routeId }) {
                    localRoute.displayName = trimmedDisplayName
                    localRoute.notes = trimmedNotes
                    localRoute.synced = false
                    try context.save()
                    updatedRoute = localRoute.toPastRoute
                }
            } catch {
                print("Failed to update local history route: \(error.localizedDescription)")
            }
        }

        if isUserLoggedIn && isCloudSyncEnabled {
            do {
                let remoteRoute = try await apiService.updateHistoryRoute(
                    routeId: route.id,
                    request: RouteHistoryUpdateRequest(
                        displayName: trimmedDisplayName,
                        notes: trimmedNotes,
                        startPointName: nil,
                        endPointName: nil
                    )
                )
                if let context = modelContext {
                    let routeId = route.id
                    let descriptor = FetchDescriptor<LocalRoute>()
                    if let localRoute = try? context.fetch(descriptor).first(where: { $0.id == routeId || $0.serverId == routeId }) {
                        localRoute.synced = true
                        localRoute.serverId = route.id
                        try? context.save()
                        updatedRoute = localRoute.toPastRoute
                    } else {
                        updatedRoute = remoteRoute
                    }
                }
            } catch {
                print("Failed to update remote history route: \(error.localizedDescription)")
                await syncService?.syncPendingRoutes()
            }
        }

        await loadHistory()
        return updatedRoute ?? pastRoutes.first(where: { $0.id == route.id })
    }

    @MainActor
    func deleteHistoryRoute(_ route: PastRoute) async {
        let routeId = route.id
        var shouldDeleteRemote = isUserLoggedIn && isCloudSyncEnabled

        if shouldDeleteRemote {
            pendingRouteDeletionIds.insert(routeId)
            savePendingRouteDeletionIds()
        }

        debugLog("deleteHistoryRoute started for routeId: \(routeId). shouldDeleteRemote: \(shouldDeleteRemote)")

        if let context = modelContext {
            do {
                let descriptor = FetchDescriptor<LocalRoute>()
                let allRoutes = try context.fetch(descriptor)
                debugLog("deleteHistoryRoute: Found \(allRoutes.count) raw local routes in DB.")
                for r in allRoutes {
                    debugLog("  - LocalRoute DB record: id=\(r.id), serverId=\(r.serverId ?? "nil"), deleted=\(r.deleted), synced=\(r.synced)")
                }

                if let localRoute = allRoutes.first(where: { $0.id == routeId || $0.serverId == routeId }) {
                    debugLog("deleteHistoryRoute: Found matching localRoute: id=\(localRoute.id), serverId=\(localRoute.serverId ?? "nil")")
                    if shouldDeleteRemote && localRoute.serverId != nil {
                        debugLog("deleteHistoryRoute: Setting deleted=true, synced=false locally for sync pending.")
                        localRoute.deleted = true
                        localRoute.synced = false
                    } else {
                        debugLog("deleteHistoryRoute: Deleting localRoute from context directly.")
                        shouldDeleteRemote = false
                        context.delete(localRoute)
                    }
                    try context.save()
                    debugLog("deleteHistoryRoute: Local context saved successfully.")
                } else {
                    debugLog("deleteHistoryRoute: No matching localRoute found in context.")
                    if shouldDeleteRemote {
                        debugLog("deleteHistoryRoute: Creating a placeholder localRoute with deleted=true, synced=false.")
                        let newLocalRoute = LocalRoute(
                            id: routeId,
                            serverId: routeId,
                            displayName: route.displayName,
                            notes: route.notes,
                            startPointName: route.startPointName,
                            endPointName: route.endPointName,
                            startLat: route.startLat,
                            startLon: route.startLon,
                            endLat: route.endLat,
                            endLon: route.endLon,
                            totalLengthMeters: route.totalLengthMeters,
                            totalEstimatedTimeSeconds: route.totalEstimatedTimeSeconds,
                            status: route.status,
                            startedAt: route.startedAt,
                            userId: currentUserId,
                            synced: false,
                            deleted: true
                        )
                        context.insert(newLocalRoute)
                        try context.save()
                        debugLog("deleteHistoryRoute: Placeholder localRoute saved successfully.")
                    }
                }
            } catch {
                debugLog("deleteHistoryRoute: Failed to delete local history route: \(error.localizedDescription)")
                print("Failed to delete local history route: \(error.localizedDescription)")
            }
        } else {
            debugLog("deleteHistoryRoute: modelContext is nil!")
        }

        // The local tombstone is authoritative for the UI. Remote acknowledgement
        // must not keep the route visible or block dismissal on a slow connection.
        pastRoutes.removeAll { $0.id == routeId }
        clearHistorySelection()

        if shouldDeleteRemote {
            Task { @MainActor in
                do {
                    debugLog("deleteHistoryRoute: Sending remote delete request to apiService...")
                    try await apiService.deleteHistoryRoute(routeId: route.id)
                    debugLog("deleteHistoryRoute: Remote delete request completed successfully.")
                    pendingRouteDeletionIds.remove(routeId)
                    savePendingRouteDeletionIds()

                    if let context = modelContext {
                        let descriptor = FetchDescriptor<LocalRoute>()
                        if let localRoute = try? context.fetch(descriptor).first(where: { $0.id == routeId || $0.serverId == routeId }) {
                            debugLog("deleteHistoryRoute: Deleting matching localRoute after successful remote delete.")
                            context.delete(localRoute)
                            try? context.save()
                            debugLog("deleteHistoryRoute: Local context saved after remote delete.")
                        }
                    }
                } catch {
                    if case APIError.unauthorized = error {
                        expireAuthenticationSession()
                    }
                    debugLog("deleteHistoryRoute: Failed to delete remote history route: \(error.localizedDescription)")
                    print("Failed to delete remote history route: \(error.localizedDescription)")

                    // Reassert the tombstone after the failed request. A later foreground
                    // or connectivity sync will retry it together with other pending work.
                    if let context = modelContext {
                        let descriptor = FetchDescriptor<LocalRoute>()
                        if let localRoute = try? context.fetch(descriptor).first(where: { $0.id == routeId || $0.serverId == routeId }) {
                            localRoute.deleted = true
                            localRoute.synced = false
                            try? context.save()
                        }
                    }
                }
            }
        }
    }

    @MainActor
    private func expireAuthenticationSession() {
        guard pocketbaseToken != nil else { return }
        sessionRefreshTask?.cancel()
        sessionRefreshTask = nil
        AuthSessionStore.shared.clear()
        pocketbaseToken = nil
        currentUserEmail = nil
        currentUserId = nil
        isSessionExpired = true
        debugLog("Authentication token rejected by server; local session marked expired.")
    }

    @MainActor
    func handleAuthenticationExpired() {
        expireAuthenticationSession()
    }

    @MainActor
    @discardableResult
    func refreshSessionIfNeeded() async -> Bool {
        guard let token = pocketbaseToken else { return false }
        guard !isRefreshingSession else { return false }

        isRefreshingSession = true
        defer { isRefreshingSession = false }

        do {
            let auth = try await apiService.refreshAuthentication(token: token)
            AuthSessionStore.shared.save(token: auth.token, userId: auth.record.id, email: auth.record.email)
            pocketbaseToken = auth.token
            currentUserEmail = auth.record.email
            currentUserId = auth.record.id
            if let serverLinked = auth.record.householdLinked {
                AuthSessionStore.shared.setHouseholdLinked(serverLinked, for: auth.record.id)
                isHouseholdLinked = serverLinked
            } else {
                isHouseholdLinked = AuthSessionStore.shared.isHouseholdLinked(for: auth.record.id)
            }
            isSessionExpired = false
            scheduleSessionRefresh(for: auth.token)
            await retryPendingRouteDeletions()
            return true
        } catch APIError.unauthorized {
            expireAuthenticationSession()
            return false
        } catch {
            // A transient network failure does not prove that the token is invalid.
            print("Failed to refresh authentication: \(error.localizedDescription)")
            return true
        }
    }

    @MainActor
    private func scheduleSessionRefresh(for token: String) {
        sessionRefreshTask?.cancel()
        guard let expiration = jwtExpirationDate(token) else { return }

        let remaining = expiration.timeIntervalSinceNow
        let refreshLead = min(30 * 60, max(60, remaining * 0.2))
        let delay = remaining > 0 ? max(15, remaining - refreshLead) : 1
        let nanoseconds = UInt64(min(delay, Double(UInt64.max) / 1_000_000_000) * 1_000_000_000)

        sessionRefreshTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: nanoseconds)
            guard !Task.isCancelled, let self else { return }
            let canSync = await self.refreshSessionIfNeeded()
            if canSync {
                await self.syncService?.syncPendingRoutes()
                await self.syncService?.syncPendingRouteTuningProfiles()
                await self.syncService?.syncPendingSavedRoutes()
            }
        }
    }

    private func jwtExpirationDate(_ token: String) -> Date? {
        let segments = token.split(separator: ".")
        guard segments.count > 1 else { return nil }

        var base64 = String(segments[1])
            .replacingOccurrences(of: "-", with: "+")
            .replacingOccurrences(of: "_", with: "/")
        let padding = (4 - base64.count % 4) % 4
        base64.append(String(repeating: "=", count: padding))

        guard let data = Data(base64Encoded: base64),
              let payload = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let expiration = payload["exp"] as? TimeInterval else {
            return nil
        }
        return Date(timeIntervalSince1970: expiration)
    }

    @MainActor
    private func retryPendingRouteDeletions() async {
        guard isCloudSyncEnabled, isUserLoggedIn else { return }

        for routeId in Array(pendingRouteDeletionIds) {
            do {
                try await apiService.deleteHistoryRoute(routeId: routeId)
                pendingRouteDeletionIds.remove(routeId)

                if let context = modelContext {
                    let descriptor = FetchDescriptor<LocalRoute>()
                    if let localRoute = try? context.fetch(descriptor).first(where: { $0.id == routeId || $0.serverId == routeId }) {
                        context.delete(localRoute)
                        try? context.save()
                    }
                }
            } catch APIError.unauthorized {
                expireAuthenticationSession()
                break
            } catch {
                print("Failed to retry route deletion \(routeId): \(error.localizedDescription)")
            }
        }

        savePendingRouteDeletionIds()
        pastRoutes.removeAll { pendingRouteDeletionIds.contains($0.id) }
    }

    private func savePendingRouteDeletionIds() {
        UserDefaults.standard.set(Array(pendingRouteDeletionIds), forKey: "pending_route_deletion_ids")
    }

    func recordCompletedRoute() {
        // Logic handled by NavigationManager & SwiftData; kept for backward compatibility
    }

    // MARK: - User Authentication Actions
    
    @MainActor
    func signIn(email: String, password: String) async throws {
        let auth = try await apiService.signIn(email: email, password: password)
        await completeSignIn(auth)
    }

    @MainActor
    func signInWithHousehold() async throws {
        let linkingProfile = isUserLoggedIn ? currentUserId : nil
        if linkingProfile != nil {
            await refreshSessionIfNeeded()
            guard isUserLoggedIn else {
                throw APIError.unauthorized
            }
        }
        let auth = try await apiService.signInWithHousehold()
        if let linkingProfile, auth.record.id != linkingProfile {
            throw APIError.serverError("This LockDev identity belongs to another Colorado Bike Map profile.")
        }
        await completeSignIn(auth, markHouseholdLinked: true)
    }

    @MainActor
    private func completeSignIn(_ auth: AuthResponse, markHouseholdLinked: Bool = false) async {
        AuthSessionStore.shared.save(token: auth.token, userId: auth.record.id, email: auth.record.email)
        let linked = markHouseholdLinked
            || (auth.record.householdLinked ?? AuthSessionStore.shared.isHouseholdLinked(for: auth.record.id))
        AuthSessionStore.shared.setHouseholdLinked(linked, for: auth.record.id)
        
        // Enable Cloud Sync by default on sign-in
        UserDefaults.standard.set(true, forKey: "cloud_sync_enabled")
        
        self.pocketbaseToken = auth.token
        self.currentUserEmail = auth.record.email
        self.currentUserId = auth.record.id
        self.isHouseholdLinked = linked
        self.isSessionExpired = false
        self.scheduleSessionRefresh(for: auth.token)
        await self.retryPendingRouteDeletions()
        
        // Trigger batch upload of any pending offline guest routes
        if let sync = syncService {
            await sync.syncPendingRoutes()
            await sync.syncPendingRouteTuningProfiles()
            await sync.syncPendingSavedRoutes()
        }
        
        // Reload telemetry history for the logged-in user
        await loadRouteTuningProfiles()
        await loadSavedRoutes()
        await loadHomeLocation()
        await loadMapLayerSettings()
        await loadHistory()
    }
    
    @MainActor
    func signUp(email: String, password: String) async throws {
        // 1. Create the account
        try await apiService.signUp(email: email, password: password)
        
        // 2. Automatically log in after successful registration
        try await signIn(email: email, password: password)
    }
    
    @MainActor
    func signOut() {
        sessionRefreshTask?.cancel()
        sessionRefreshTask = nil
        // Clear synced authenticated user routes from local DB on sign-out
        if let sync = syncService {
            sync.clearUserSyncedData()
        }
        
        AuthSessionStore.shared.clear()
        UserDefaults.standard.removeObject(forKey: "cloud_sync_enabled") // Reset toggle
        UserDefaults.standard.removeObject(forKey: "active_route_tuning_profile_id")
        
        self.pocketbaseToken = nil
        self.currentUserEmail = nil
        self.currentUserId = nil
        self.isHouseholdLinked = false
        self.isSessionExpired = false
        self.activeRouteTuningProfileId = nil
        self.activeSavedRouteId = nil
        self.activeSavedRouteName = nil
        self.homeLocation = nil
        self.homeLocationError = nil
        
        // Reload telemetry history for the guest
        Task {
            await loadRouteTuningProfiles()
            await loadSavedRoutes()
            await loadHistory()
        }
    }
}

private struct CachedConfig: Codable {
    let presets: [PresetConfig]
    let weightsMetadata: [WeightConfig]
    let playgrounds: [Playground]
}
