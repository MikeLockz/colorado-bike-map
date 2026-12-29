import SwiftUI
import MapKit
import SwiftData

enum MapSelectionTarget: Equatable {
    case start
    case end
    case waypoint(UUID)
    case navNextStop
}

struct MainMapView: View {
    var viewModel: MapViewModel
    @Binding var isDrawerOpen: Bool
    @Binding var isNavigationActive: Bool
    @State private var locationManager = LocationManager()
    @State private var navigationManager = NavigationManager()
    @Environment(\.modelContext) private var modelContext
    @Environment(\.scenePhase) private var scenePhase
    
    // UI state
    @State private var cameraPosition: MapCameraPosition = .region(
        MKCoordinateRegion(
            center: CLLocationCoordinate2D(latitude: 40.015, longitude: -105.270), // Boulder
            span: MKCoordinateSpan(latitudeDelta: 0.025, longitudeDelta: 0.025)
        )
    )
    @State private var showSettingsModal: Bool = false
    @State private var isSearchExpanded: Bool = false
    @State private var mapSelectionMode: MapSelectionTarget? = nil
    @State private var hasCenteredInitialLocation: Bool = false
    @State private var startLocationText: String = ""
    @State private var endLocationText: String = ""
    @State private var startAutocompleteTask: Task<Void, Never>? = nil
    @State private var endAutocompleteTask: Task<Void, Never>? = nil
    @State private var waypointAutocompleteTask: Task<Void, Never>? = nil
    @State private var suppressNextStartAutocomplete: Bool = false
    @State private var suppressNextEndAutocomplete: Bool = false
    @State private var suppressAutocompleteSlotIds: Set<UUID> = []
    @State private var waypointSearchTexts: [UUID: String] = [:]
    @State private var showPlaygroundList: Bool = false
    @State private var activePlaygroundSlotId: UUID? = nil
    @State private var keyboardHeight: CGFloat = 0
    @State private var endRowBottomY: CGFloat = 0
    @State private var inspectedBikeRoute: InspectedBikeRoute? = nil
    @State private var cameraThrottle = NavigationCameraThrottle()
    @State private var navCameraFollowState = NavigationCameraFollowState()
    @State private var showSaveRouteAlert: Bool = false
    @State private var saveRouteNameInput: String = ""
    @State private var shareSheetItem: ShareURLItem? = nil
    @State private var longPressedCoordinate: CLLocationCoordinate2D? = nil
    @State private var showLongPressDialog: Bool = false
    @State private var tappedWaypointIndex: Int? = nil
    @State private var showWaypointActionDialog: Bool = false
    @State private var showNavStopsSheet: Bool = false
    @State private var showLegBreakdown: Bool = false
    @FocusState private var focusedField: SearchField?

    private var listMaxHeight: CGFloat {
        guard endRowBottomY > 0 else { return 260 }
        let available = UIScreen.main.bounds.height - keyboardHeight - endRowBottomY - 16
        return max(80, available)
    }

    private enum SearchField: Hashable {
        case start
        case destination
        case waypoint(UUID)
    }

    private var hudLayoutState: MapHUDLayoutState {
        MapHUDLayoutState(
            hasSelectedHistoryRoute: viewModel.selectedHistoryRoute != nil,
            isSelectingHomeLocation: viewModel.isSelectingHomeLocation,
            hasMapSelectionMode: mapSelectionMode != nil,
            isSearchExpanded: isSearchExpanded,
            isKeyboardVisible: keyboardHeight > 0,
            hasFocusedSearchField: focusedField != nil,
            hasInspectedBikeRoute: inspectedBikeRoute != nil,
            hasRouteResponse: viewModel.routeResponse != nil
        )
    }

    private var shouldHideRouteOverviewForSearch: Bool {
        hudLayoutState.shouldHideRouteOverviewForSearch
    }

    var body: some View {
        ZStack(alignment: .bottom) {
            // 1. Native Map canvas
            mapCanvas()
            .ignoresSafeArea()

            // 2. Map HUD / UI Controls when navigation is NOT active
            if !navigationManager.isActive {
                // Bottom Map Controls + Bottom Card (stacked so controls sit cleanly above any visible card,
                // and placed behind the top search/planner panel in Z-order).
                VStack(alignment: .trailing, spacing: 12) {
                    if !hudLayoutState.shouldHideFloatingMapControls {
                        HStack {
                            Spacer()
                            mapFloatingControls
                        }
                        .padding(.trailing, 16)
                        .padding(.bottom, hudLayoutState.floatingControlsBottomPadding)
                        .transition(.opacity)
                    }

                    // Bottom Route Overview Card / Bike Route Inspection Pill
                    if viewModel.isSelectingHomeLocation {
                        homeSaveCard
                    } else if let inspected = inspectedBikeRoute {
                        inspectedBikeRouteCard(inspected)
                    } else if !shouldHideRouteOverviewForSearch {
                        routeOverviewCard
                    }
                }

                // Top Search / Route Planner Bar
                VStack {
                    if let historyRoute = viewModel.selectedHistoryRoute {
                        historySelectionBanner(historyRoute)
                    } else if viewModel.isSelectingHomeLocation {
                        homeSelectionBanner
                    } else if mapSelectionMode != nil {
                        mapSelectionBanner
                    } else if isSearchExpanded {
                        routePlanningPanel
                            .onPreferenceChange(EndRowBottomKey.self) { value in
                                guard abs(endRowBottomY - value) > 0.5 else { return }
                                endRowBottomY = value
                            }
                    } else {
                        collapsedSearchBar
                    }
                    Spacer()
                }
            } else {
                // 3. Navigation HUD Overlay
                NavigationOverlayView(
                    maneuver: navigationManager.currentBannerManeuver,
                    distanceToNext: navigationManager.distanceToNextManeuverString,
                    remainingDistance: navigationManager.remainingDistanceString,
                    eta: navigationManager.etaString,
                    isMuted: navigationManager.isMuted,
                    isSimulating: locationManager.isSimulating,
                    nextStop: navigationManager.nextStopSummary,
                    remainingStopsCount: navigationManager.remainingNamedStopCount,
                    isUpdatingStops: navigationManager.isUpdatingStops,
                    isPickingStopOnMap: mapSelectionMode == .navNextStop,
                    showRecenterButton: navCameraFollowState.shouldShowRecenterButton(
                        isNavigationActive: navigationManager.isActive,
                        isPickingStopOnMap: mapSelectionMode == .navNextStop
                    ),
                    onSkipNextStop: {
                        Task {
                            _ = await navigationManager.skipNextNamedStop(from: locationManager.currentLocation)
                        }
                    },
                    onOpenStopsSheet: {
                        mapSelectionMode = nil
                        showNavStopsSheet = true
                    },
                    onCancelMapStopPick: {
                        withAnimation {
                            mapSelectionMode = nil
                        }
                    },
                    onRecenter: recenterNavigationCamera,
                    onMuteToggle: { navigationManager.toggleMute() },
                    onExit: stopNavigation
                )
            }

            // Onboarding permission guide modal
            if showSettingsModal {
                WelcomeModalView(
                    onUseLocation: {
                        showSettingsModal = false
                        locationManager.isSimulating = false
                        locationManager.requestAuthorization()
                        locationManager.startUpdating()
                    },
                    onExploreDemo: {
                        showSettingsModal = false
                        startDemoReplay()
                    }
                )
            }
        }
        .onAppear {
            locationManager.setAppForeground(scenePhase == .active)
            locationManager.setTrackingMode(navigationManager.isActive ? .navigation : .browsing)
            if locationManager.authorizationStatus == .notDetermined {
                showSettingsModal = true
            } else {
                locationManager.startUpdating()
            }
            if let start = viewModel.startLocation {
                if let name = viewModel.selectedStartName, !name.isEmpty {
                    startLocationText = name
                } else if let home = viewModel.homeLocation,
                          coordinateDistance(start, to: home.coordinate) <= 20 {
                    startLocationText = "Home"
                } else {
                    startLocationText = String(format: "%.4f, %.4f", start.latitude, start.longitude)
                }
            }
            if let end = viewModel.endLocation {
                if let name = viewModel.selectedDestinationName, !name.isEmpty {
                    endLocationText = name
                } else if let home = viewModel.homeLocation,
                          coordinateDistance(end, to: home.coordinate) <= 50 {
                    endLocationText = "Home"
                } else {
                    endLocationText = String(format: "%.4f, %.4f", end.latitude, end.longitude)
                }
            }
            syncWaypointSearchTexts()
            seedHomeSelectionFromCurrentLocation()
            // MainMapView is recreated on every tab switch, so onChange won't fire for
            // state that was already set before this view appeared (e.g. navigating from
            // History > View on Map). Fit the camera here to cover that case.
            DispatchQueue.main.async {
                if let route = viewModel.selectedHistoryRoute {
                    let startCoord = CLLocationCoordinate2D(latitude: route.startLat, longitude: route.startLon)
                    let endCoord = CLLocationCoordinate2D(latitude: route.endLat, longitude: route.endLon)
                    fitMap(to: historyFitCoordinates(start: startCoord, end: endCoord), insets: .historyBanner)
                } else if viewModel.routeResponse != nil {
                    fitMap(to: routeFitCoordinates(for: viewModel.routeResponse), insets: .routeCard)
                } else if viewModel.consumePendingRegionCameraFocus() {
                    centerMapOnActiveRegion()
                }
            }
        }
        .onChange(of: locationManager.currentLocation) { _, newLocation in
            if let loc = newLocation {
                DispatchQueue.main.async {
                    viewModel.currentLocation = loc.coordinate
                    viewModel.syncAutomaticRegion(isNavigating: navigationManager.isActive)
                    // Auto-initialize starting point to current location if not set yet.
                    // When a region is manually selected, require the GPS fix to be inside that region.
                    let canAutoInitStart = viewModel.hasManualRegionSelection
                        ? (viewModel.routingRegions.first(where: { $0.id == viewModel.activeRegionId })?.contains(loc.coordinate) == true)
                        : viewModel.isWithinServiceArea(loc.coordinate)
                    if viewModel.startLocation == nil, canAutoInitStart {
                        viewModel.setStartLocation(
                            loc.coordinate,
                            startName: nil,
                            updateRegion: !viewModel.hasManualRegionSelection
                        )
                    }

                    if !hasCenteredInitialLocation && !viewModel.hasManualRegionSelection && viewModel.routeResponse == nil && viewModel.selectedHistoryRoute == nil && !viewModel.isSelectingHomeLocation && mapSelectionMode == nil {
                        hasCenteredInitialLocation = true
                        centerMap(on: loc.coordinate, spanDelta: 0.015)
                    }
                    
                    if navigationManager.isActive {
                        navigationManager.updateLocation(loc)
                        if scenePhase == .active && mapSelectionMode != .navNextStop && navCameraFollowState.isFollowing {
                            updateCameraHeading(loc)
                        }
                    }

                    if viewModel.isSelectingHomeLocation && viewModel.pendingHomeCoordinate == nil {
                        viewModel.updatePendingHomeLocation(loc.coordinate)
                        centerMap(on: loc.coordinate, spanDelta: 0.01)
                    }
                }
            }
        }
        .onChange(of: viewModel.isSelectingHomeLocation) { _, isSelecting in
            if isSelecting {
                seedHomeSelectionFromCurrentLocation()
            }
        }
        .onChange(of: viewModel.regionCameraFocusToken) { _, newToken in
            guard newToken != nil else { return }
            _ = viewModel.consumePendingRegionCameraFocus()
            if !navigationManager.isActive {
                centerMapOnActiveRegion()
            }
        }
        .onChange(of: cameraPosition) { _, newPos in
            guard !navigationManager.isActive,
                  let center = newPos.camera?.centerCoordinate ?? newPos.region?.center else { return }
            viewModel.mapViewportCenter = center
            if !viewModel.hasManualRegionSelection,
               viewModel.startLocation == nil,
               viewModel.endLocation == nil,
               viewModel.selectedHistoryRoute == nil,
               viewModel.currentLocation.flatMap({ viewModel.resolveNamedRegionId(for: $0) }) == nil {
                viewModel.syncAutomaticRegion()
            }
        }
        .onChange(of: viewModel.startLocation) { _, newLoc in
            DispatchQueue.main.async {
                if let loc = newLoc {
                    if let name = viewModel.selectedStartName, !name.isEmpty {
                        suppressNextStartAutocomplete = true
                        startLocationText = name
                    } else if let home = viewModel.homeLocation,
                              coordinateDistance(loc, to: home.coordinate) <= 20 {
                        startLocationText = "Home"
                    } else {
                        startLocationText = String(format: "%.4f, %.4f", loc.latitude, loc.longitude)
                    }
                } else {
                    startLocationText = ""
                }
            }
        }
        .onChange(of: viewModel.homeLocation) { _, newHome in
            guard let home = newHome else { return }
            DispatchQueue.main.async {
                if let startLoc = viewModel.startLocation,
                   coordinateDistance(startLoc, to: home.coordinate) <= 20 {
                    viewModel.selectedStartName = "Home"
                }
                if let endLoc = viewModel.endLocation,
                   coordinateDistance(endLoc, to: home.coordinate) <= 50 {
                    viewModel.selectedDestinationName = "Home"
                }
            }
        }
        .onChange(of: viewModel.endLocation) { _, newLoc in
            DispatchQueue.main.async {
                if let loc = newLoc {
                    if let name = viewModel.selectedDestinationName, !name.isEmpty {
                        suppressNextEndAutocomplete = true
                        endLocationText = name
                    } else if let home = viewModel.homeLocation,
                               coordinateDistance(loc, to: home.coordinate) <= 50 {
                        endLocationText = "Home"
                    } else {
                        endLocationText = String(format: "%.4f, %.4f", loc.latitude, loc.longitude)
                    }
                } else {
                    endLocationText = ""
                }
            }
        }
        .onChange(of: viewModel.selectedDestinationName) { _, newName in
            if let newName, !newName.isEmpty {
                DispatchQueue.main.async {
                    suppressNextEndAutocomplete = true
                    endLocationText = newName
                }
            }
        }
        .onChange(of: viewModel.selectedStartName) { _, newName in
            if let newName, !newName.isEmpty {
                DispatchQueue.main.async {
                    suppressNextStartAutocomplete = true
                    startLocationText = newName
                }
            }
        }
        .onChange(of: viewModel.plannerWaypoints) { _, _ in
            DispatchQueue.main.async {
                syncWaypointSearchTexts()
            }
        }
        .onChange(of: viewModel.routeResponse) { _, newResponse in
            if newResponse != nil {
                DispatchQueue.main.async {
                    if !navigationManager.isActive && !viewModel.lastRouteWasLiveDrag {
                        if !viewModel.hasPendingEmptyWaypointSlot && !viewModel.lastRouteWasWaypointEdit {
                            withAnimation {
                                isSearchExpanded = false
                            }
                        }
                        fitMap(to: routeFitCoordinates(for: newResponse), insets: .routeCard)
                    }
                }
            }
        }
        .onChange(of: viewModel.selectedHistoryRoute) { _, newRoute in
            if let route = newRoute {
                let startCoord = CLLocationCoordinate2D(latitude: route.startLat, longitude: route.startLon)
                let endCoord = CLLocationCoordinate2D(latitude: route.endLat, longitude: route.endLon)

                DispatchQueue.main.async {
                    fitMap(to: historyFitCoordinates(start: startCoord, end: endCoord), insets: .historyBanner)
                }
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: UIResponder.keyboardWillShowNotification)) { notif in
            if let frame = notif.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? CGRect {
                withAnimation(.easeOut(duration: 0.25)) { keyboardHeight = frame.height }
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: UIResponder.keyboardWillHideNotification)) { _ in
            focusedField = nil
            withAnimation(.easeOut(duration: 0.25)) { keyboardHeight = 0 }
        }
        .onChange(of: scenePhase) { _, newPhase in
            let isActiveScene = newPhase == .active
            locationManager.setAppForeground(isActiveScene)
            if isActiveScene, navigationManager.isActive, navCameraFollowState.isFollowing, let loc = locationManager.currentLocation {
                updateCameraHeading(loc)
            }
        }
        .onChange(of: navigationManager.isActive) { _, isActive in
            isNavigationActive = isActive
            locationManager.setTrackingMode(isActive ? .navigation : .browsing)
            locationManager.setBackgroundNavigationEnabled(isActive)
            if !isActive {
                locationManager.stopUpdating()
                locationManager.isSimulating = false
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSNotification.Name("RouteRerouted"))) { notification in
            if let newRoute = notification.object as? RouteResponse {
                if locationManager.isSimulating {
                    let routeCoords = newRoute.continuousCoordinates
                    locationManager.setSimulationRoute(routeCoords)
                }
            }
        }
        .alert("Save Route", isPresented: $showSaveRouteAlert) {
            TextField("Route Name", text: $saveRouteNameInput)
            Button("Save") {
                let name = saveRouteNameInput.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !name.isEmpty else { return }
                Task {
                    await viewModel.saveCurrentRoute(name: name)
                }
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Save this start and destination to your Routes tab for quick reuse.")
        }
        .sheet(item: $shareSheetItem) { item in
            RouteShareSheet(items: [item.url])
                .presentationDetents([.medium, .large])
        }
        .sheet(isPresented: $showNavStopsSheet) {
            NavigationStopsSheetView(
                navigationManager: navigationManager,
                viewModel: viewModel,
                currentLocation: locationManager.currentLocation,
                onPickOnMap: {
                    showNavStopsSheet = false
                    withAnimation {
                        mapSelectionMode = .navNextStop
                    }
                },
                onDismiss: {
                    showNavStopsSheet = false
                }
            )
            .presentationDetents([.medium, .large])
        }
        .confirmationDialog(
            longPressedCoordinate.map { String(format: "%.5f, %.5f", $0.latitude, $0.longitude) } ?? "Map Location",
            isPresented: $showLongPressDialog,
            titleVisibility: .visible
        ) {
            if let coord = longPressedCoordinate {
                Button("Directions from here") {
                    viewModel.setStartLocation(coord)
                }
                if viewModel.canAddWaypoint {
                    Button("Add stop here") {
                        viewModel.addWaypoint(at: coord, kind: .stop)
                    }
                    if viewModel.routeResponse != nil {
                        Button("Route via here") {
                            viewModel.addWaypoint(at: coord, kind: .via)
                        }
                    }
                }
                Button("Directions to here") {
                    viewModel.setEndLocation(coord)
                }
            }
            Button("Cancel", role: .cancel) {}
        }
        .confirmationDialog(
            waypointDialogTitle,
            isPresented: $showWaypointActionDialog,
            titleVisibility: .visible
        ) {
            if let idx = tappedWaypointIndex, viewModel.waypoints.indices.contains(idx) {
                let wp = viewModel.waypoints[idx]
                Button(wp.kind == .via ? "Make named stop" : "Make via shaping point") {
                    viewModel.toggleWaypointKind(at: idx)
                }
                Button("Remove", role: .destructive) {
                    viewModel.removeWaypoint(at: idx)
                }
            }
            Button("Cancel", role: .cancel) {}
        }
    }

    private var waypointDialogTitle: String {
        guard let idx = tappedWaypointIndex, viewModel.waypoints.indices.contains(idx) else {
            return "Waypoint"
        }
        let wp = viewModel.waypoints[idx]
        let trimmed = wp.name.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            return trimmed
        }
        return wp.kind == .via ? "Via shaping point" : "Stop"
    }

    private func syncWaypointSearchTexts() {
        let validIds = Set(viewModel.plannerWaypoints.map(\.id))
        waypointSearchTexts = waypointSearchTexts.filter { validIds.contains($0.key) }
        for slot in viewModel.plannerWaypoints {
            let current = waypointSearchTexts[slot.id] ?? ""
            if focusedField != .waypoint(slot.id) && current != slot.name {
                suppressAutocompleteSlotIds.insert(slot.id)
                waypointSearchTexts[slot.id] = slot.name
            }
        }
    }

    // MARK: - Actions

    private func handleMapTap(at coordinate: CLLocationCoordinate2D) {
        guard let mode = mapSelectionMode else { return }
        withAnimation(.spring()) {
            switch mode {
            case .start:
                viewModel.setStartLocation(coordinate)
            case .end:
                viewModel.setEndLocation(coordinate)
            case .waypoint(let slotId):
                viewModel.setWaypointSlot(id: slotId, coordinate: coordinate)
            case .navNextStop:
                let stop = RouteWaypoint(
                    coordinate: coordinate,
                    name: String(format: "near %.5f, %.5f", coordinate.latitude, coordinate.longitude),
                    kind: .stop
                )
                Task {
                    _ = await navigationManager.addNextStop(stop, from: locationManager.currentLocation)
                }
            }
            mapSelectionMode = nil
        }
    }

    private func handleHomeMapTap(at coordinate: CLLocationCoordinate2D) {
        withAnimation(.spring()) {
            viewModel.updatePendingHomeLocation(coordinate)
        }
    }

    private func seedHomeSelectionFromCurrentLocation() {
        guard viewModel.isSelectingHomeLocation else { return }
        locationManager.requestAuthorization()
        locationManager.startUpdating()

        let coordinate = locationManager.currentLocation?.coordinate ?? viewModel.currentLocation
        if let coordinate {
            if viewModel.pendingHomeCoordinate == nil {
                viewModel.updatePendingHomeLocation(coordinate)
            }
            centerMap(on: coordinate, spanDelta: 0.01)
        }
    }

    private func centerMap(on coordinate: CLLocationCoordinate2D, spanDelta: CLLocationDegrees) {
        withAnimation {
            cameraPosition = .region(
                MKCoordinateRegion(
                    center: coordinate,
                    span: MKCoordinateSpan(latitudeDelta: spanDelta, longitudeDelta: spanDelta)
                )
            )
        }
    }

    private func centerMapOnActiveRegion() {
        guard let region = viewModel.routingRegions.first(where: { $0.id == viewModel.activeRegionId }),
              region.center.count == 2 else { return }
        hasCenteredInitialLocation = true
        let spanDelta: Double
        if region.bbox.count == 4 {
            let latSpan = abs(region.bbox[2] - region.bbox[0])
            let lonSpan = abs(region.bbox[3] - region.bbox[1])
            spanDelta = max(0.04, min(0.14, max(latSpan, lonSpan) * 1.15))
        } else {
            spanDelta = 0.12
        }
        centerMap(
            on: CLLocationCoordinate2D(latitude: region.center[0], longitude: region.center[1]),
            spanDelta: spanDelta
        )
    }

    private func fitMap(to coordinates: [CLLocationCoordinate2D], insets: MapFitInsets) {
        guard let region = RouteMapCamera.region(
            for: coordinates,
            screenSize: UIScreen.main.bounds.size,
            insets: insets
        ) else { return }
        withAnimation { cameraPosition = .region(region) }
    }

    private func routeFitCoordinates(for route: RouteResponse?) -> [CLLocationCoordinate2D] {
        guard let route else { return [] }
        return route.continuousCoordinates + routeMarkerCoordinates
    }

    private func historyFitCoordinates(start: CLLocationCoordinate2D, end: CLLocationCoordinate2D) -> [CLLocationCoordinate2D] {
        let actual = viewModel.selectedHistoryRouteDetails?.actualRouteCoordinatePath ?? []
        return actual
    }

    private var routeMarkerCoordinates: [CLLocationCoordinate2D] {
        [viewModel.startLocation, viewModel.endLocation].compactMap { $0 } + viewModel.waypointCoordinates
    }

    private func currentStartCoordinate() -> CLLocationCoordinate2D? {
        locationManager.currentLocation?.coordinate
    }

    private func locateUser() {
        locationManager.requestAuthorization()
        locationManager.startUpdating()
        
        if let userLoc = locationManager.currentLocation {
            viewModel.currentLocation = userLoc.coordinate
            viewModel.syncAutomaticRegion(forceAuto: true, preferLocation: true)
            centerMap(on: userLoc.coordinate, spanDelta: 0.02)
        } else {
            viewModel.enableAutomaticRegionSelection()
        }
    }

    private func startNavigation() {
        guard let route = viewModel.routeResponse else { return }
        
        let routeCoords = route.continuousCoordinates
        locationManager.setSimulationRoute(routeCoords)
        
        #if targetEnvironment(simulator)
        locationManager.isSimulating = true
        #else
        locationManager.isSimulating = false
        #endif

        let navigationDestinationName = routeTitle == "Custom Route" ? nil : routeTitle
        navigationManager.start(
            segments: route.segments,
            modelContext: modelContext,
            region: viewModel.activeRegionId,
            startNearName: viewModel.selectedStartName,
            endNearName: viewModel.selectedDestinationName,
            destinationName: navigationDestinationName,
            weights: viewModel.effectiveRoutingWeights,
            offsets: viewModel.effectiveRoutingOffsets.isEmpty ? nil : viewModel.effectiveRoutingOffsets,
            waypoints: viewModel.waypoints,
            legs: route.legs ?? [],
            destinationCoordinate: viewModel.endLocation,
            onRouteModified: { updatedResponse, updatedWaypoints, updatedDestination, updatedDestName in
                viewModel.applyNavigationRouteUpdate(
                    response: updatedResponse,
                    waypoints: updatedWaypoints,
                    destination: updatedDestination,
                    destinationName: updatedDestName
                )
                if locationManager.isSimulating {
                    locationManager.setSimulationRoute(updatedResponse.continuousCoordinates)
                }
            }
        )
        isNavigationActive = navigationManager.isActive
        cameraThrottle.reset()
        navCameraFollowState.beginNavigation()
        inspectedBikeRoute = nil
        locationManager.setTrackingMode(navigationManager.isActive ? .navigation : .browsing)
        locationManager.setBackgroundNavigationEnabled(navigationManager.isActive)
        locationManager.startUpdating()
        if let loc = locationManager.currentLocation {
            updateCameraHeading(loc, force: true)
        }
    }

    private func stopNavigation() {
        // Record route in history list
        viewModel.recordCompletedRoute()

        showNavStopsSheet = false
        if mapSelectionMode == .navNextStop {
            mapSelectionMode = nil
        }
        navigationManager.stop()
        cameraThrottle.reset()
        navCameraFollowState.endNavigation()
        isNavigationActive = navigationManager.isActive
        locationManager.setTrackingMode(.browsing)
        locationManager.setBackgroundNavigationEnabled(false)
        locationManager.stopUpdating()
        locationManager.isSimulating = false
        
        // Restore camera
        if let start = viewModel.startLocation {
            withAnimation {
                cameraPosition = .region(
                    MKCoordinateRegion(
                        center: start,
                        span: MKCoordinateSpan(latitudeDelta: 0.04, longitudeDelta: 0.04)
                    )
                )
            }
        }
    }

    private func startDemoReplay() {
        if let preset = viewModel.presets.first {
            viewModel.selectPreset(preset)
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) {
                self.locationManager.isSimulating = true
                self.startNavigation()
            }
        }
    }

    private func handleNavigationUserCameraGesture(forRevision revision: Int) {
        guard navigationManager.isActive, navCameraFollowState.isFollowing else { return }
        withAnimation(.easeInOut(duration: 0.2)) {
            navCameraFollowState.handleUserCameraGesture(forRevision: revision)
        }
    }

    private func recenterNavigationCamera() {
        guard navigationManager.isActive else { return }
        let feedback = UIImpactFeedbackGenerator(style: .light)
        feedback.impactOccurred()
        cameraThrottle.reset()
        withAnimation(.easeInOut(duration: 0.2)) {
            navCameraFollowState.recenter()
        }
        if let loc = locationManager.currentLocation {
            updateCameraHeading(loc, force: true)
        } else if let fallback = viewModel.routeResponse?.continuousCoordinates.first ?? viewModel.startLocation {
            cameraPosition = .camera(
                MapCamera(
                    centerCoordinate: fallback,
                    distance: 350,
                    heading: 0.0,
                    pitch: 0.0
                )
            )
        }
    }

    private func updateCameraHeading(_ location: CLLocation, force: Bool = false) {
        let computedHeading = calculateCameraHeading(for: location)
        if !force {
            guard cameraThrottle.shouldUpdate(location: location, heading: computedHeading) else {
                return
            }
        } else {
            cameraThrottle.reset()
            _ = cameraThrottle.shouldUpdate(location: location, heading: computedHeading)
        }
        // Flat 2D camera (pitch = 0) to conserve GPU/battery during active navigation
        cameraPosition = .camera(
            MapCamera(
                centerCoordinate: location.coordinate,
                distance: 350,
                heading: computedHeading,
                pitch: 0.0
            )
        )
    }

    private func calculateCameraHeading(for location: CLLocation) -> CLLocationDirection {
        let speed = location.speed >= 0 ? location.speed : 0.0
        let gpsCourse = location.course
        let compassHeading = locationManager.currentHeading
        
        // If GPS course is invalid/negative, default to compass heading
        guard gpsCourse >= 0 else {
            return compassHeading
        }
        
        // Define thresholds (in meters per second):
        // 1.5 m/s is ~3.3 MPH
        // 3.5 m/s is ~7.8 MPH
        let minSpeedForGps: Double = 1.5
        let maxSpeedForGps: Double = 3.5
        
        if speed < minSpeedForGps {
            return compassHeading
        } else if speed > maxSpeedForGps {
            return gpsCourse
        } else {
            // Linear blend using unit vectors to avoid 0/360 wrap issues
            let gpsWeight = (speed - minSpeedForGps) / (maxSpeedForGps - minSpeedForGps)
            let compassWeight = 1.0 - gpsWeight
            
            let gpsRad = gpsCourse * .pi / 180.0
            let compassRad = compassHeading * .pi / 180.0
            
            let x = cos(gpsRad) * gpsWeight + cos(compassRad) * compassWeight
            let y = sin(gpsRad) * gpsWeight + sin(compassRad) * compassWeight
            
            var blended = atan2(y, x) * 180.0 / .pi
            if blended < 0 {
                blended += 360.0
            }
            return blended
        }
    }

    // MARK: - Helpers

    private var mapFloatingControls: some View {
        VStack(spacing: 12) {
            Button(action: {
                let next: MapTheme = viewModel.mapTheme == .dark ? .daylight : .dark
                viewModel.setMapTheme(next)
            }) {
                ZStack {
                    Circle()
                        .fill(Color.surfaceElevated.opacity(0.95))
                        .frame(width: 44, height: 44)
                        .shadow(radius: 4)
                        .overlay(Circle().stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))

                    Image(systemName: viewModel.mapTheme == .dark ? "sun.max.fill" : "moon.fill")
                        .foregroundColor(.primaryMint)
                        .font(.title3)
                }
            }
            .accessibilityLabel(viewModel.mapTheme == .dark ? "Switch to Daylight map" : "Switch to Dark map")

            Button(action: locateUser) {
                ZStack {
                    Circle()
                        .fill(Color.surfaceElevated.opacity(0.95))
                        .frame(width: 44, height: 44)
                        .shadow(radius: 4)
                        .overlay(Circle().stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))

                    Image(systemName: "location.fill")
                        .foregroundColor(.primaryMint)
                        .font(.title3)
                }
            }
            .accessibilityLabel("Center on current location")
        }
    }

    private func markerView(color: Color) -> some View {
        Image(systemName: "mappin.circle.fill")
            .font(.title)
            .foregroundColor(color)
            .background(Color.white.clipShape(Circle()))
            .shadow(radius: 4)
    }

    // MARK: - Route Planner Helpers
    
    private var collapsedSearchBar: some View {
        HStack {
            Button(action: {
                withAnimation(.spring()) {
                    isSearchExpanded = true
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
                    focusedField = .destination
                }
            }) {
                if viewModel.routeResponse != nil && viewModel.endLocation != nil {
                    Image(systemName: "magnifyingglass")
                        .font(.system(size: 20, weight: .semibold))
                        .foregroundColor(.primaryMint)
                        .frame(width: 48, height: 48)
                        .background(Color.surfaceElevated.opacity(0.95))
                        .clipShape(Circle())
                        .overlay(Circle().stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
                } else {
                    HStack(spacing: 8) {
                        Image(systemName: "magnifyingglass")
                            .foregroundColor(.primaryMint)

                        Text(viewModel.endLocation == nil ? "Where to?" : "Route Planned")
                            .font(.system(size: 16, weight: .medium))
                            .foregroundColor(viewModel.endLocation == nil ? .onSurfaceVariant : .onSurface)

                        Spacer()
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 10)
                    .background(Color.surfaceElevated.opacity(0.95))
                    .cornerRadius(24)
                    .overlay(RoundedRectangle(cornerRadius: 24).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
                }
            }
            .buttonStyle(.plain)
            .accessibilityLabel("Open route search")

            Spacer()
        }
        .padding(.horizontal, 16)
        .padding(.top, 50)
    }
    
    private var routePlanningPanel: some View {
        VStack(spacing: 14) {
            HStack(spacing: 10) {
                Text("Route Planner")
                    .font(.headline)
                    .foregroundColor(.mintGlow)
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)

                if viewModel.routingRegions.count > 1 {
                    Menu {
                        Button {
                            viewModel.enableAutomaticRegionSelection()
                        } label: {
                            if !viewModel.hasManualRegionSelection {
                                Label("Auto", systemImage: "checkmark")
                            } else {
                                Text("Auto")
                            }
                        }

                        Divider()

                        ForEach(viewModel.routingRegions) { region in
                            Button {
                                viewModel.setActiveRegion(region.id, manual: true)
                            } label: {
                                if viewModel.hasManualRegionSelection && region.id == viewModel.activeRegionId {
                                    Label(region.name, systemImage: "checkmark")
                                } else {
                                    Text(region.name)
                                }
                            }
                        }
                    } label: {
                        HStack(spacing: 4) {
                            Image(systemName: viewModel.regionSelectionSource == .autoLocation ? "location.fill" : "map")
                                .font(.caption2)
                            Text(viewModel.routingRegions.first(where: { $0.id == viewModel.activeRegionId })?.name ?? "Area")
                                .font(.caption.weight(.semibold))
                                .lineLimit(1)
                                .truncationMode(.tail)
                            Image(systemName: "chevron.down")
                                .font(.system(size: 9, weight: .semibold))
                        }
                        .foregroundColor(.primaryMint)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(Color.primaryMint.opacity(0.12))
                        .clipShape(Capsule())
                        .overlay(Capsule().stroke(Color.primaryMint.opacity(0.3), lineWidth: 1))
                    }
                    .accessibilityLabel("Switch map area")
                }

                Spacer()
                
                Button(action: {
                    focusedField = nil
                    withAnimation(.spring()) {
                        isSearchExpanded = false
                    }
                }) {
                    Image(systemName: "xmark")
                        .foregroundColor(.onSurfaceVariant)
                        .padding(6)
                        .background(Color.white.opacity(0.08))
                        .clipShape(Circle())
                }
            }
            
            VStack(spacing: 12) {
                // Start Location Input Row
                HStack(spacing: 10) {
                    Image(systemName: "circle.fill")
                        .font(.system(size: 8))
                        .foregroundColor(.primaryMint)

                    TextField("Start Location", text: $startLocationText, onCommit: {
                        if let coord = parseCoordinate(from: startLocationText) {
                            focusedField = nil
                            viewModel.setStartLocation(coord)
                        }
                    })
                    .focused($focusedField, equals: .start)
                    .onChange(of: startLocationText) { _, newValue in
                        if suppressNextStartAutocomplete {
                            suppressNextStartAutocomplete = false
                            startAutocompleteTask?.cancel()
                            Task { @MainActor in
                                viewModel.clearPlaceSuggestions(target: "start")
                            }
                            return
                        }
                        schedulePlaceAutocomplete(target: "start", query: newValue)
                    }
                    .textFieldStyle(PlainTextFieldStyle())
                    .font(.system(size: 14))
                    .foregroundColor(.onSurface)

                    if !startLocationText.isEmpty {
                        Button(action: {
                            startLocationText = ""
                            viewModel.clearStartLocation()
                            startAutocompleteTask?.cancel()
                            Task { @MainActor in viewModel.clearPlaceSuggestions(target: "start") }
                        }) {
                            Image(systemName: "xmark.circle.fill")
                                .foregroundColor(.onSurfaceVariant)
                                .font(.system(size: 14))
                        }
                        .buttonStyle(.plain)
                    }

                    Spacer()

                    Button(action: {
                        if let userLoc = locationManager.currentLocation {
                            focusedField = nil
                            viewModel.setStartLocation(userLoc.coordinate)
                        }
                    }) {
                        Image(systemName: "location.fill")
                            .foregroundColor(.primaryMint)
                    }

                    Button(action: {
                        if let home = viewModel.homeLocation {
                            focusedField = nil
                            viewModel.setStartLocation(home.coordinate, startName: "Home")
                        }
                    }) {
                        Image(systemName: "house.fill")
                            .foregroundColor(viewModel.homeLocation == nil ? .onSurfaceVariant : .primaryMint)
                    }
                    .disabled(viewModel.homeLocation == nil)

                    Button(action: {
                        focusedField = nil
                        withAnimation {
                            mapSelectionMode = .start
                        }
                    }) {
                        Image(systemName: "mappin.and.ellipse")
                            .foregroundColor(mapSelectionMode == .start ? .mintGlow : .onSurfaceVariant)
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .background(Color.forestDeep.opacity(0.5))
                .cornerRadius(8)
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))

                placeSuggestionList(
                    viewModel.startPlaceSuggestions,
                    target: "start",
                    searchCompleted: viewModel.startPlaceSearchCompleted,
                    query: viewModel.startPlaceSearchQuery
                )

                // Intermediate Waypoints (Named Stops & Via Shaping Points)
                if !viewModel.plannerWaypoints.isEmpty {
                    plannerWaypointsSection
                }
                
                // End Location Input Row
                HStack(spacing: 10) {
                    Image(systemName: "square.fill")
                        .font(.system(size: 8))
                        .foregroundColor(.errorRose)

                    TextField("Destination", text: $endLocationText, onCommit: {
                        if let coord = parseCoordinate(from: endLocationText) {
                            focusedField = nil
                            viewModel.setEndLocation(coord)
                        }
                    })
                    .focused($focusedField, equals: .destination)
                    .onChange(of: endLocationText) { _, newValue in
                        if suppressNextEndAutocomplete {
                            suppressNextEndAutocomplete = false
                            endAutocompleteTask?.cancel()
                            Task { @MainActor in
                                viewModel.clearPlaceSuggestions(target: "end")
                            }
                            return
                        }
                        if showPlaygroundList { showPlaygroundList = false }
                        schedulePlaceAutocomplete(target: "end", query: newValue)
                    }
                    .textFieldStyle(PlainTextFieldStyle())
                    .font(.system(size: 14))
                    .foregroundColor(.onSurface)

                    if !endLocationText.isEmpty {
                        Button(action: {
                            endLocationText = ""
                            viewModel.clearEndLocation()
                            endAutocompleteTask?.cancel()
                            Task { @MainActor in viewModel.clearPlaceSuggestions(target: "end") }
                            showPlaygroundList = false
                        }) {
                            Image(systemName: "xmark.circle.fill")
                                .foregroundColor(.onSurfaceVariant)
                                .font(.system(size: 14))
                        }
                        .buttonStyle(.plain)
                    }

                    Spacer()

                    Button(action: {
                        focusedField = nil
                        activePlaygroundSlotId = nil
                        withAnimation {
                            showPlaygroundList.toggle()
                        }
                    }) {
                        Image(systemName: "figure.play")
                            .foregroundColor(showPlaygroundList && activePlaygroundSlotId == nil ? .mintGlow : .primaryMint)
                    }
                    .accessibilityLabel("Choose playground destination")

                    Button(action: {
                        focusedField = nil
                        viewModel.routeToHome(from: currentStartCoordinate())
                    }) {
                        Image(systemName: "house.fill")
                            .foregroundColor(viewModel.homeLocation == nil ? .onSurfaceVariant : .primaryMint)
                    }
                    .disabled(viewModel.homeLocation == nil)

                    Button(action: {
                        focusedField = nil
                        withAnimation {
                            mapSelectionMode = .end
                        }
                    }) {
                        Image(systemName: "mappin.and.ellipse")
                            .foregroundColor(mapSelectionMode == .end ? .mintGlow : .onSurfaceVariant)
                    }
                    .accessibilityLabel("Choose destination on map")
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .background(Color.forestDeep.opacity(0.5))
                .cornerRadius(8)
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
                .overlay(
                    GeometryReader { geo in
                        Color.clear.preference(key: EndRowBottomKey.self, value: geo.frame(in: .global).maxY)
                    }
                )

                if showPlaygroundList && activePlaygroundSlotId == nil {
                    playgroundSelectionList(forSlotId: nil)
                } else {
                    placeSuggestionList(
                        viewModel.endPlaceSuggestions,
                        target: "end",
                        searchCompleted: viewModel.endPlaceSearchCompleted,
                        query: viewModel.endPlaceSearchQuery
                    )
                }

                // Multi-stop action toolbar (+ Add stop, Reverse, Loop)
                waypointPlannerToolbar

                if viewModel.canSaveCurrentRoute && !showPlaygroundList && viewModel.startPlaceSuggestions.isEmpty && viewModel.endPlaceSuggestions.isEmpty && viewModel.waypointPlaceSuggestions.isEmpty {
                    let isAlreadySaved = viewModel.matchingSavedRoute != nil
                    HStack(spacing: 8) {
                        Button(action: presentSaveRouteAlert) {
                            HStack(spacing: 6) {
                                Image(systemName: isAlreadySaved ? "bookmark.fill" : "bookmark")
                                Text(isAlreadySaved ? "Saved Route" : "Save Route")
                            }
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundColor(.primaryMint)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 9)
                            .background(Color.primaryMint.opacity(isAlreadySaved ? 0.16 : 0.08))
                            .cornerRadius(8)
                            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.primaryMint.opacity(0.35), lineWidth: 1))
                        }
                        .buttonStyle(.plain)

                        Button(action: shareCurrentRoute) {
                            HStack(spacing: 6) {
                                if viewModel.isSharingRoute {
                                    ProgressView()
                                        .scaleEffect(0.75)
                                        .tint(.primaryMint)
                                } else {
                                    Image(systemName: "square.and.arrow.up")
                                }
                                Text("Share")
                            }
                            .font(.system(size: 13, weight: .semibold))
                            .foregroundColor(.onSurface)
                            .padding(.horizontal, 14)
                            .padding(.vertical, 9)
                            .background(Color.white.opacity(0.08))
                            .cornerRadius(8)
                            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.onSurfaceVariant.opacity(0.25), lineWidth: 1))
                        }
                        .buttonStyle(.plain)
                        .disabled(viewModel.isSharingRoute)
                    }
                }
            }
        }
        .padding(16)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(16)
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
        .padding(.horizontal, 16)
        .padding(.top, 50)
    }

    @ViewBuilder
    private func placeSuggestionList(_ suggestions: [PlaceSuggestion], target: String, searchCompleted: Bool, query: String) -> some View {
        if !suggestions.isEmpty || searchCompleted {
            ScrollView {
                VStack(spacing: 0) {
                    if suggestions.isEmpty {
                        Text(query.isEmpty ? "0 results found" : "0 results found for \"\(query)\"")
                            .font(.system(size: 13))
                            .foregroundColor(.onSurfaceVariant)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 10)
                    } else {
                        ForEach(suggestions) { suggestion in
                            Button(action: {
                                focusedField = nil
                                viewModel.selectPlaceSuggestion(suggestion, target: target)
                            }) {
                                HStack(spacing: 10) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(suggestion.name)
                                            .font(.system(size: 13, weight: .semibold))
                                            .foregroundColor(.onSurface)
                                            .lineLimit(1)

                                        Text(suggestion.formattedSubtitle)
                                            .font(.system(size: 11))
                                            .foregroundColor(.onSurfaceVariant)
                                            .lineLimit(1)
                                    }

                                    Spacer()

                                    Image(systemName: "mappin.circle")
                                        .font(.system(size: 14))
                                        .foregroundColor(.primaryMint)
                                }
                                .padding(.horizontal, 12)
                                .padding(.vertical, 9)
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)

                            if suggestion.id != suggestions.last?.id {
                                Divider()
                                    .background(Color.onSurfaceVariant.opacity(0.15))
                            }
                        }
                    }
                }
            }
            .frame(maxHeight: listMaxHeight)
            .background(Color.forestDeep.opacity(0.92))
            .clipShape(RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.primaryMint.opacity(0.16), lineWidth: 1))
        }
    }

    @ViewBuilder
    private var plannerWaypointsSection: some View {
        let slots = viewModel.plannerWaypoints
        let namedSlots = slots.filter { $0.kind == .stop }
        let totalUnified = namedSlots.count + 2 // Start + named stops + Destination
        let needsScroll = slots.count > 3

        let content = VStack(spacing: 8) {
            ForEach(slots) { slot in
                if slot.kind == .stop {
                    let displayNum = (namedSlots.firstIndex(where: { $0.id == slot.id }) ?? 0) + 1
                    let unifiedIdx = displayNum // 0 is Start, 1..namedSlots.count are Stops, last is End
                    namedStopPlannerRow(
                        slot: slot,
                        displayNumber: displayNum,
                        canMoveUp: unifiedIdx > 0,
                        canMoveDown: unifiedIdx < totalUnified - 1
                    )
                } else {
                    viaPointPlannerRow(slot: slot)
                }
            }
        }

        if needsScroll {
            ScrollView {
                content
            }
            .frame(maxHeight: 190)
        } else {
            content
        }
    }

    @ViewBuilder
    private func namedStopPlannerRow(
        slot: PlannerWaypointSlot,
        displayNumber: Int,
        canMoveUp: Bool,
        canMoveDown: Bool
    ) -> some View {
        let textBinding = Binding<String>(
            get: { waypointSearchTexts[slot.id] ?? slot.name },
            set: { newValue in
                waypointSearchTexts[slot.id] = newValue
                viewModel.updateWaypointSlotName(id: slot.id, name: newValue)
                if suppressAutocompleteSlotIds.contains(slot.id) {
                    suppressAutocompleteSlotIds.remove(slot.id)
                    waypointAutocompleteTask?.cancel()
                    return
                }
                if activePlaygroundSlotId == slot.id {
                    activePlaygroundSlotId = nil
                    showPlaygroundList = false
                }
                scheduleWaypointAutocomplete(slotId: slot.id, query: newValue)
            }
        )

        VStack(spacing: 6) {
            HStack(spacing: 8) {
                Text("\(displayNumber)")
                    .font(.system(size: 11, weight: .bold))
                    .foregroundColor(.white)
                    .frame(width: 20, height: 20)
                    .background(Color(red: 0.96, green: 0.62, blue: 0.04))
                    .clipShape(Circle())

                TextField("Add stop \(displayNumber)", text: textBinding, onCommit: {
                    let currentText = waypointSearchTexts[slot.id] ?? slot.name
                    if let coord = parseCoordinate(from: currentText) {
                        focusedField = nil
                        viewModel.setWaypointSlot(id: slot.id, coordinate: coord)
                    }
                })
                .focused($focusedField, equals: .waypoint(slot.id))
                .textFieldStyle(PlainTextFieldStyle())
                .font(.system(size: 14))
                .foregroundColor(.onSurface)

                Button(action: {
                    focusedField = nil
                    withAnimation {
                        mapSelectionMode = .waypoint(slot.id)
                    }
                }) {
                    Image(systemName: "mappin.and.ellipse")
                        .font(.system(size: 14))
                        .foregroundColor(mapSelectionMode == .waypoint(slot.id) ? .mintGlow : .onSurfaceVariant)
                }
                .accessibilityLabel("Choose stop \(displayNumber) on map")

                Menu {
                    if canMoveUp {
                        Button {
                            viewModel.moveNamedStopSlot(id: slot.id, delta: -1)
                        } label: {
                            Label("Move Up", systemImage: "arrow.up")
                        }
                    }
                    if canMoveDown {
                        Button {
                            viewModel.moveNamedStopSlot(id: slot.id, delta: 1)
                        } label: {
                            Label("Move Down", systemImage: "arrow.down")
                        }
                    }
                    Button {
                        focusedField = nil
                        withAnimation {
                            if activePlaygroundSlotId == slot.id && showPlaygroundList {
                                activePlaygroundSlotId = nil
                                showPlaygroundList = false
                            } else {
                                activePlaygroundSlotId = slot.id
                                showPlaygroundList = true
                            }
                        }
                    } label: {
                        Label("Choose Playground", systemImage: "figure.play")
                    }
                    if let home = viewModel.homeLocation {
                        Button {
                            focusedField = nil
                            viewModel.setWaypointSlot(id: slot.id, coordinate: home.coordinate, name: "Home")
                        } label: {
                            Label("Set as Home", systemImage: "house.fill")
                        }
                    }
                    if slot.isResolved {
                        Button {
                            viewModel.toggleWaypointSlotKind(id: slot.id)
                        } label: {
                            Label("Convert to Via Point", systemImage: "smallcircle.filled.circle")
                        }
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .font(.system(size: 15))
                        .foregroundColor(.onSurfaceVariant)
                }
                .accessibilityLabel("Stop \(displayNumber) options")

                Button(action: {
                    if focusedField == .waypoint(slot.id) { focusedField = nil }
                    if activePlaygroundSlotId == slot.id {
                        activePlaygroundSlotId = nil
                        showPlaygroundList = false
                    }
                    viewModel.removeWaypointSlot(id: slot.id)
                }) {
                    Image(systemName: "xmark.circle.fill")
                        .font(.system(size: 15))
                        .foregroundColor(.onSurfaceVariant)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Remove stop \(displayNumber)")
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .background(Color.forestDeep.opacity(0.45))
            .cornerRadius(8)
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color(red: 0.96, green: 0.62, blue: 0.04).opacity(0.35), lineWidth: 1))

            if activePlaygroundSlotId == slot.id && showPlaygroundList {
                playgroundSelectionList(forSlotId: slot.id)
            } else if viewModel.activeWaypointAutocompleteSlotId == slot.id {
                waypointPlaceSuggestionList(slotId: slot.id)
            }
        }
    }

    private func viaPointPlannerRow(slot: PlannerWaypointSlot) -> some View {
        let subtitle: String = {
            let trimmed = slot.name.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { return trimmed }
            if let coord = slot.coordinate {
                return String(format: "%.4f, %.4f", coord.latitude, coord.longitude)
            }
            return "Route shaping point"
        }()

        return HStack(spacing: 8) {
            Circle()
                .fill(Color.white)
                .frame(width: 10, height: 10)
                .overlay(Circle().stroke(Color.primaryMint, lineWidth: 2))

            Text("Via · \(subtitle)")
                .font(.system(size: 12, weight: .medium))
                .foregroundColor(.onSurfaceVariant)
                .lineLimit(1)

            Spacer()

            Button("Make stop") {
                viewModel.toggleWaypointSlotKind(id: slot.id)
            }
            .font(.system(size: 11, weight: .semibold))
            .foregroundColor(.primaryMint)
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(Color.primaryMint.opacity(0.12))
            .clipShape(Capsule())

            Button(action: {
                viewModel.removeWaypointSlot(id: slot.id)
            }) {
                Image(systemName: "xmark")
                    .font(.system(size: 11, weight: .bold))
                    .foregroundColor(.onSurfaceVariant)
                    .padding(4)
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(Color.forestDeep.opacity(0.28))
        .cornerRadius(8)
        .overlay(
            RoundedRectangle(cornerRadius: 8)
                .stroke(style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
                .foregroundColor(Color.primaryMint.opacity(0.35))
        )
    }

    private var waypointPlannerToolbar: some View {
        let count = viewModel.plannerWaypoints.count
        let canReverse = viewModel.startLocation != nil && viewModel.endLocation != nil
        let canLoop: Bool = {
            guard let s = viewModel.startLocation, let e = viewModel.endLocation else { return false }
            return viewModel.canAddWaypoint && coordinateDistance(s, to: e) > 25
        }()

        return HStack(spacing: 8) {
            Button {
                if let newId = viewModel.addEmptyStopBeforeDestination() {
                    waypointSearchTexts[newId] = ""
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) {
                        focusedField = .waypoint(newId)
                    }
                }
            } label: {
                HStack(spacing: 5) {
                    Image(systemName: "plus.circle.fill")
                        .font(.system(size: 12))
                    Text("Add stop")
                        .font(.system(size: 12, weight: .semibold))
                    if count > 0 {
                        Text("\(count)/\(MapViewModel.maxWaypoints)")
                            .font(.system(size: 10, weight: .bold))
                            .foregroundColor(viewModel.canAddWaypoint ? .onSurfaceVariant : .errorRose)
                    }
                }
                .foregroundColor(viewModel.canAddWaypoint ? .primaryMint : .onSurfaceVariant)
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(Color.primaryMint.opacity(viewModel.canAddWaypoint ? 0.12 : 0.05))
                .cornerRadius(8)
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.primaryMint.opacity(0.28), lineWidth: 1))
            }
            .buttonStyle(.plain)
            .disabled(!viewModel.canAddWaypoint)

            Spacer()

            Button {
                focusedField = nil
                viewModel.reverseRoute()
            } label: {
                HStack(spacing: 4) {
                    Image(systemName: "arrow.up.arrow.down")
                        .font(.system(size: 11, weight: .semibold))
                    Text("Reverse")
                        .font(.system(size: 12, weight: .semibold))
                }
                .foregroundColor(canReverse ? .onSurface : .onSurfaceVariant.opacity(0.45))
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(Color.white.opacity(0.06))
                .cornerRadius(8)
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.onSurfaceVariant.opacity(0.2), lineWidth: 1))
            }
            .buttonStyle(.plain)
            .disabled(!canReverse)

            Button {
                focusedField = nil
                viewModel.makeLoopRoute()
            } label: {
                HStack(spacing: 4) {
                    Image(systemName: "arrow.triangle.2.circlepath")
                        .font(.system(size: 11, weight: .semibold))
                    Text("Loop")
                        .font(.system(size: 12, weight: .semibold))
                }
                .foregroundColor(canLoop ? .onSurface : .onSurfaceVariant.opacity(0.45))
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(Color.white.opacity(0.06))
                .cornerRadius(8)
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.onSurfaceVariant.opacity(0.2), lineWidth: 1))
            }
            .buttonStyle(.plain)
            .disabled(!canLoop)
        }
    }

    @ViewBuilder
    private func waypointPlaceSuggestionList(slotId: UUID) -> some View {
        let suggestions = viewModel.waypointPlaceSuggestions
        let completed = viewModel.waypointPlaceSearchCompleted
        let query = viewModel.waypointPlaceSearchQuery
        if !suggestions.isEmpty || completed {
            ScrollView {
                VStack(spacing: 0) {
                    if suggestions.isEmpty {
                        Text(query.isEmpty ? "0 results found" : "0 results found for \"\(query)\"")
                            .font(.system(size: 13))
                            .foregroundColor(.onSurfaceVariant)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 10)
                    } else {
                        ForEach(suggestions) { suggestion in
                            Button(action: {
                                focusedField = nil
                                suppressAutocompleteSlotIds.insert(slotId)
                                waypointSearchTexts[slotId] = suggestion.name
                                viewModel.selectPlaceSuggestionForWaypoint(suggestion, slotId: slotId)
                            }) {
                                HStack(spacing: 10) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(suggestion.name)
                                            .font(.system(size: 13, weight: .semibold))
                                            .foregroundColor(.onSurface)
                                            .lineLimit(1)
                                        Text(suggestion.formattedSubtitle)
                                            .font(.system(size: 11))
                                            .foregroundColor(.onSurfaceVariant)
                                            .lineLimit(1)
                                    }
                                    Spacer()
                                    Image(systemName: "mappin.circle")
                                        .font(.system(size: 14))
                                        .foregroundColor(.primaryMint)
                                }
                                .padding(.horizontal, 12)
                                .padding(.vertical, 9)
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            if suggestion.id != suggestions.last?.id {
                                Divider().background(Color.onSurfaceVariant.opacity(0.15))
                            }
                        }
                    }
                }
            }
            .frame(maxHeight: min(200, listMaxHeight))
            .background(Color.forestDeep.opacity(0.92))
            .clipShape(RoundedRectangle(cornerRadius: 8))
            .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.primaryMint.opacity(0.16), lineWidth: 1))
        }
    }

    private func scheduleWaypointAutocomplete(slotId: UUID, query: String) {
        if let center = cameraPosition.camera?.centerCoordinate ?? cameraPosition.region?.center {
            viewModel.mapViewportCenter = center
        }
        if parseCoordinate(from: query) != nil {
            Task { @MainActor in viewModel.clearWaypointPlaceSuggestions() }
            return
        }
        waypointAutocompleteTask?.cancel()
        waypointAutocompleteTask = Task {
            try? await Task.sleep(nanoseconds: 250_000_000)
            guard !Task.isCancelled else { return }
            await viewModel.searchPlacesForWaypoint(slotId: slotId, query: query)
        }
    }

    @ViewBuilder
    private func playgroundSelectionList(forSlotId slotId: UUID?) -> some View {
        let activeRegionName = viewModel.routingRegions.first(where: { $0.id == viewModel.activeRegionId })?.name
        ScrollView {
            VStack(spacing: 0) {
                if viewModel.playgroundsList.isEmpty {
                    Text(activeRegionName.map { "No playgrounds available in \($0)" } ?? "No playgrounds available")
                        .font(.system(size: 13))
                        .foregroundColor(.onSurfaceVariant)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 10)
                } else {
                    ForEach(viewModel.playgroundsList) { pg in
                        Button(action: {
                            if let slotId {
                                suppressAutocompleteSlotIds.insert(slotId)
                                waypointSearchTexts[slotId] = pg.name
                                viewModel.setWaypointSlot(id: slotId, coordinate: pg.coordinate, name: pg.name)
                                viewModel.clearWaypointPlaceSuggestions()
                                withAnimation(.spring()) {
                                    activePlaygroundSlotId = nil
                                    showPlaygroundList = false
                                }
                            } else {
                                viewModel.selectPlayground(pg)
                                viewModel.clearPlaceSuggestions(target: "end")
                                withAnimation(.spring()) {
                                    showPlaygroundList = false
                                    isSearchExpanded = false
                                }
                            }
                        }) {
                            HStack(spacing: 10) {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(pg.name)
                                        .font(.system(size: 13, weight: .semibold))
                                        .foregroundColor(.onSurface)
                                        .lineLimit(1)

                                    Text(pg.city.map { "Playground · \($0)" } ?? "Playground")
                                        .font(.system(size: 11))
                                        .foregroundColor(.onSurfaceVariant)
                                        .lineLimit(1)
                                }

                                Spacer()

                                Image(systemName: "figure.play")
                                    .font(.system(size: 14))
                                    .foregroundColor(.primaryMint)
                            }
                            .padding(.horizontal, 12)
                            .padding(.vertical, 9)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)

                        if pg.id != viewModel.playgroundsList.last?.id {
                            Divider()
                                .background(Color.onSurfaceVariant.opacity(0.15))
                        }
                    }
                }
            }
        }
        .frame(maxHeight: slotId == nil ? listMaxHeight : min(200, listMaxHeight))
        .background(Color.forestDeep.opacity(0.92))
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.primaryMint.opacity(0.16), lineWidth: 1))
    }

    private func schedulePlaceAutocomplete(target: String, query: String) {
        if let center = cameraPosition.camera?.centerCoordinate ?? cameraPosition.region?.center {
            viewModel.mapViewportCenter = center
        }
        if parseCoordinate(from: query) != nil {
            Task { @MainActor in
                viewModel.clearPlaceSuggestions(target: target)
            }
            return
        }

        if target == "start" {
            startAutocompleteTask?.cancel()
            startAutocompleteTask = Task {
                try? await Task.sleep(nanoseconds: 250_000_000)
                guard !Task.isCancelled else { return }
                await viewModel.searchPlaces(query: query, target: target)
            }
        } else {
            endAutocompleteTask?.cancel()
            endAutocompleteTask = Task {
                try? await Task.sleep(nanoseconds: 250_000_000)
                guard !Task.isCancelled else { return }
                await viewModel.searchPlaces(query: query, target: target)
            }
        }
    }
    
    private func historySelectionBanner(_ route: PastRoute) -> some View {
        let detailDistanceMeters = viewModel.selectedHistoryRouteDetails?.id == route.id
            ? viewModel.selectedHistoryRouteDetails?.actualDistanceMeters
            : nil
        let detailDurationSeconds = viewModel.selectedHistoryRouteDetails?.id == route.id
            ? viewModel.selectedHistoryRouteDetails?.actualDurationSeconds
            : nil
        let distanceMiles = (detailDistanceMeters ?? route.displayedDistanceMeters) / 1609.34
        let durationMinutes = Int((detailDurationSeconds ?? route.displayedDurationSeconds) / 60)

        return HStack(spacing: 12) {
            Image(systemName: "clock.arrow.circlepath")
                .foregroundColor(.mintGlow)
            
            VStack(alignment: .leading, spacing: 2) {
                Text(route.name)
                    .font(.system(size: 14, weight: .bold))
                    .foregroundColor(.onSurface)
                Text(String(format: "Actual: %.2f mi (Time: %d min)", distanceMiles, durationMinutes))
                    .font(.system(size: 11))
                    .foregroundColor(.onSurfaceVariant)
            }
            
            Spacer()
            
            Button("Back") {
                withAnimation {
                    viewModel.clearHistorySelection()
                }
                NotificationCenter.default.post(name: NSNotification.Name("HistoryRouteMapBack"), object: route)
            }
            .font(.system(size: 14, weight: .bold))
            .foregroundColor(.errorRose)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(16)
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
        .padding(.horizontal, 16)
        .padding(.top, 50)
    }

    private var mapSelectionBannerText: String {
        switch mapSelectionMode {
        case .start:
            return "Tap Map to Set Start Location"
        case .end:
            return "Tap Map to Set Destination"
        case .waypoint:
            return "Tap Map to Set Stop Location"
        case .navNextStop:
            return "Tap Map to Add Next Stop"
        case nil:
            return "Tap Map"
        }
    }

    private var mapSelectionBanner: some View {
        HStack(spacing: 12) {
            Image(systemName: "mappin.and.ellipse")
                .foregroundColor(.mintGlow)
            
            Text(mapSelectionBannerText)
                .font(.system(size: 14, weight: .bold))
                .foregroundColor(.onSurface)
            
            Spacer()
            
            Button("Cancel") {
                withAnimation {
                    mapSelectionMode = nil
                }
            }
            .font(.system(size: 14, weight: .bold))
            .foregroundColor(.errorRose)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(24)
        .overlay(RoundedRectangle(cornerRadius: 24).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
        .padding(.horizontal, 16)
        .padding(.top, 50)
    }

    private var homeSelectionBanner: some View {
        HStack(spacing: 12) {
            Image(systemName: "house.fill")
                .foregroundColor(.mintGlow)

            Text("Tap Map to Set Home Location")
                .font(.system(size: 14, weight: .bold))
                .foregroundColor(.onSurface)

            Spacer()

            Button("Cancel") {
                withAnimation {
                    viewModel.cancelHomeLocationSelection()
                }
            }
            .font(.system(size: 14, weight: .bold))
            .foregroundColor(.errorRose)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(24)
        .overlay(RoundedRectangle(cornerRadius: 24).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
        .padding(.horizontal, 16)
        .padding(.top, 50)
    }

    @ViewBuilder
    private var homeSaveCard: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Set Home")
                        .font(.system(size: 16, weight: .bold))
                        .foregroundColor(.onSurface)
                    Text(homePendingText)
                        .font(.system(size: 12))
                        .foregroundColor(.onSurfaceVariant)
                }

                Spacer()
            }

            HStack(spacing: 10) {
                Button("Cancel") {
                    viewModel.cancelHomeLocationSelection()
                }
                .font(.system(size: 14, weight: .bold))
                .foregroundColor(.onSurface)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 12)
                .background(Color.white.opacity(0.08))
                .cornerRadius(12)

                Button(action: {
                    guard let coordinate = viewModel.pendingHomeCoordinate else { return }
                    Task {
                        await viewModel.saveHomeLocation(coordinate)
                        if viewModel.homeLocationError == nil {
                            NotificationCenter.default.post(name: NSNotification.Name("HomeLocationSaved"), object: nil)
                        }
                    }
                }) {
                    Text(viewModel.isSavingHomeLocation ? "Saving..." : "Save")
                        .font(.system(size: 14, weight: .bold))
                        .foregroundColor(.surfaceDim)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 12)
                        .background(viewModel.pendingHomeCoordinate == nil ? Color.onSurfaceVariant : Color.primaryMint)
                        .cornerRadius(12)
                }
                .disabled(viewModel.pendingHomeCoordinate == nil || viewModel.isSavingHomeLocation)
            }
        }
        .padding(16)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(16)
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
        .padding(.horizontal, 16)
        .padding(.bottom, 24)
    }

    private var homePendingText: String {
        guard let coordinate = viewModel.pendingHomeCoordinate else {
            return "Drop a pin on the map."
        }
        return String(format: "%.6f, %.6f", coordinate.latitude, coordinate.longitude)
    }
    
    private var routeTitle: String {
        viewModel.activeSavedRouteName ?? viewModel.selectedPresetName ?? viewModel.selectedDestinationName ?? viewModel.selectedPlayground?.name ?? "Custom Route"
    }

    private func presentSaveRouteAlert() {
        focusedField = nil
        saveRouteNameInput = viewModel.suggestedSavedRouteName()
        showSaveRouteAlert = true
    }

    private func shareCurrentRoute() {
        focusedField = nil
        Task {
            if let url = await viewModel.createShareURLForCurrentRoute() {
                shareSheetItem = ShareURLItem(url: url)
            }
        }
    }

    @ViewBuilder
    private var routeOverviewCard: some View {
        if let route = viewModel.routeResponse {
            let miles = route.totalLengthMeters / 1609.34
            let minutes = Int(miles * 5)
            let isSaved = viewModel.matchingSavedRoute != nil
            VStack(spacing: 16) {
                HStack(spacing: 8) {
                    VStack(alignment: .leading, spacing: 4) {
                        if viewModel.isViewingSharedRoute {
                            Label("Shared Route", systemImage: "link")
                                .font(.system(size: 10, weight: .bold))
                                .foregroundColor(.mintGlow)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 2)
                                .background(Color.primaryMint.opacity(0.14))
                                .clipShape(Capsule())
                        }
                        Text(routeTitle)
                            .font(.system(size: 16, weight: .bold))
                            .foregroundColor(.onSurface)
                            .lineLimit(2)
                        
                        HStack(spacing: 12) {
                            Text("\(minutes) min")
                                .font(.system(size: 18, weight: .bold))
                                .foregroundColor(.primaryMint)
                            
                            Text(String(format: "%.1f miles", miles))
                                .font(.system(size: 14))
                                .foregroundColor(.onSurfaceVariant)
                        }
                    }
                    Spacer()

                    if viewModel.canSaveCurrentRoute {
                        Button(action: shareCurrentRoute) {
                            Group {
                                if viewModel.isSharingRoute {
                                    ProgressView()
                                        .scaleEffect(0.75)
                                        .tint(.primaryMint)
                                } else {
                                    Image(systemName: "square.and.arrow.up")
                                        .font(.system(size: 15, weight: .semibold))
                                        .foregroundColor(.onSurface)
                                }
                            }
                            .frame(width: 40, height: 40)
                            .background(Color.white.opacity(0.08))
                            .clipShape(Circle())
                            .overlay(Circle().stroke(Color.onSurfaceVariant.opacity(0.2), lineWidth: 1))
                        }
                        .disabled(viewModel.isSharingRoute)
                        .accessibilityLabel("Share route link")

                        Button(action: presentSaveRouteAlert) {
                            Image(systemName: isSaved ? "bookmark.fill" : "bookmark")
                                .font(.system(size: 15, weight: .semibold))
                                .foregroundColor(isSaved ? .primaryMint : .onSurface)
                                .frame(width: 40, height: 40)
                                .background(isSaved ? Color.primaryMint.opacity(0.16) : Color.white.opacity(0.08))
                                .clipShape(Circle())
                                .overlay(Circle().stroke(isSaved ? Color.primaryMint.opacity(0.45) : Color.onSurfaceVariant.opacity(0.2), lineWidth: 1))
                        }
                        .accessibilityLabel(isSaved ? "Route saved, tap to save a copy" : "Save route")
                    }
                    
                    Button(action: startNavigation) {
                        HStack(spacing: 6) {
                            Image(systemName: "play.fill")
                            Text("Start")
                        }
                        .font(.system(size: 14, weight: .bold))
                        .foregroundColor(.surfaceDim)
                        .padding(.vertical, 12)
                        .padding(.horizontal, 20)
                        .background(Color.primaryMint)
                        .cornerRadius(24)
                        .shadow(color: Color.primaryMint.opacity(0.3), radius: 6, x: 0, y: 3)
                    }
                }

                let legSummaries = viewModel.visibleLegSummaries
                if !legSummaries.isEmpty {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Button {
                                withAnimation(.easeInOut(duration: 0.2)) {
                                    showLegBreakdown.toggle()
                                }
                            } label: {
                                HStack(spacing: 6) {
                                    Image(systemName: "point.topleft.down.curvedto.point.bottomright.up")
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundColor(Color(red: 0.96, green: 0.62, blue: 0.04))
                                    Text("\(viewModel.namedStopCount) stop\(viewModel.namedStopCount == 1 ? "" : "s") · \(legSummaries.count) legs")
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundColor(.onSurface)
                                    Image(systemName: showLegBreakdown ? "chevron.up" : "chevron.down")
                                        .font(.system(size: 10, weight: .bold))
                                        .foregroundColor(.onSurfaceVariant)
                                }
                            }
                            .buttonStyle(.plain)

                            Spacer()

                            Button {
                                withAnimation(.spring()) {
                                    isSearchExpanded = true
                                }
                            } label: {
                                Text("Edit stops")
                                    .font(.system(size: 12, weight: .semibold))
                                    .foregroundColor(.primaryMint)
                            }
                            .buttonStyle(.plain)
                        }

                        if showLegBreakdown {
                            VStack(spacing: 6) {
                                ForEach(legSummaries) { leg in
                                    HStack(spacing: 8) {
                                        Text("\(leg.id + 1)")
                                            .font(.system(size: 10, weight: .bold))
                                            .foregroundColor(.white)
                                            .frame(width: 18, height: 18)
                                            .background(Color(red: 0.96, green: 0.62, blue: 0.04))
                                            .clipShape(Circle())

                                        Text("\(leg.fromLabel) → \(leg.toLabel)")
                                            .font(.system(size: 12, weight: .medium))
                                            .foregroundColor(.onSurface)
                                            .lineLimit(1)

                                        Spacer()

                                        Text(String(format: "%.1f mi · %d min", leg.distanceMiles, leg.estimatedMinutes)
                                             + (leg.ascentFeet.map { $0 > 0 ? " · +\($0) ft" : "" } ?? ""))
                                            .font(.system(size: 11, weight: .medium))
                                            .foregroundColor(.onSurfaceVariant)
                                    }
                                }
                            }
                            .padding(.top, 2)
                        }
                    }
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(Color.forestDeep.opacity(0.45))
                    .cornerRadius(10)
                    .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
                }

                if let elevSummary = route.elevationSummary {
                    ElevationProfileChartView(
                        summary: elevSummary,
                        profile: route.elevationProfile ?? []
                    )
                }
            }
            .padding(20)
            .background(Color.surfaceElevated.opacity(0.95))
            .cornerRadius(16)
            .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
            .padding(.horizontal, 16)
            .padding(.bottom, 24)
            .transition(.move(edge: .bottom).combined(with: .opacity))
        }
    }
    
    @ViewBuilder
    private func inspectedBikeRouteCard(_ info: InspectedBikeRoute) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 10) {
                Circle()
                    .fill(colorForBikeRouteCategory(info.category))
                    .frame(width: 10, height: 10)
                    .padding(.top, 5)

                VStack(alignment: .leading, spacing: 3) {
                    Text(info.name)
                        .font(.system(size: 16, weight: .bold))
                        .foregroundColor(.onSurface)
                    Text(info.facilityType)
                        .font(.system(size: 13))
                        .foregroundColor(.onSurfaceVariant)
                }

                Spacer()

                Button {
                    inspectedBikeRoute = nil
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 12, weight: .bold))
                        .foregroundColor(.onSurfaceVariant)
                        .padding(6)
                        .background(Color.white.opacity(0.08))
                        .clipShape(Circle())
                }
            }

            HStack(spacing: 10) {
                Button {
                    viewModel.setStartLocation(info.coordinate, startName: info.name)
                    inspectedBikeRoute = nil
                } label: {
                    Label("Set Start", systemImage: "location.fill")
                        .font(.system(size: 12, weight: .semibold))
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .tint(.primaryMint)

                Button {
                    viewModel.setEndLocation(info.coordinate, destinationName: info.name)
                    inspectedBikeRoute = nil
                } label: {
                    Label("Route Here", systemImage: "flag.fill")
                        .font(.system(size: 12, weight: .semibold))
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(.primaryMint)
            }
        }
        .padding(16)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(16)
        .overlay(RoundedRectangle(cornerRadius: 16).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
        .padding(.horizontal, 16)
        .padding(.bottom, 24)
    }

    private func colorForBikeRouteCategory(_ category: String) -> Color {
        BikeRouteDesignation.color(forInspectedCategory: category, theme: viewModel.mapTheme)
    }

    @ViewBuilder
    private func mapCanvas() -> some View {
        MapLibreMapView(
            cameraPosition: $cameraPosition,
            styleURL: viewModel.mapStyleURL,
            styleReloadNonce: viewModel.mapStyleReloadNonce,
            cameraForceApplyNonce: navCameraFollowState.recenterRevision,
            mapTheme: viewModel.mapTheme,
            isNavigationActive: navigationManager.isActive,
            startLocation: viewModel.startLocation,
            endLocation: viewModel.endLocation,
            selectedHistoryActualCoordinates: viewModel.selectedHistoryRouteDetails?.actualRouteCoordinatePath ?? [],
            pendingHomeCoordinate: viewModel.pendingHomeCoordinate,
            userCoordinate: locationManager.currentLocation?.coordinate,
            routeCoordinatePaths: viewModel.routeResponse?.routeCoordinatePaths ?? [],
            styledRoutePolylines: viewModel.routeResponse?.styledRoutePolylines ?? [],
            routeIntersectionMarkers: viewModel.activeRouteIntersectionMarkers,
            waypoints: viewModel.waypoints,
            showOfficialRoutes: viewModel.showOfficialRoutesLayer,
            isSelectingHomeLocation: viewModel.isSelectingHomeLocation,
            mapSelectionMode: mapSelectionMode,
            onMapTap: { coordinate in
                if viewModel.isSelectingHomeLocation {
                    handleHomeMapTap(at: coordinate)
                } else if mapSelectionMode != nil {
                    handleMapTap(at: coordinate)
                }
            },
            onMapLongPress: { coordinate in
                longPressedCoordinate = coordinate
                showLongPressDialog = true
            },
            onWaypointTap: { index in
                guard viewModel.waypoints.indices.contains(index) else { return }
                tappedWaypointIndex = index
                showWaypointActionDialog = true
            },
            onWaypointDragChanged: { index, coordinate in
                viewModel.dragWaypoint(at: index, to: coordinate)
            },
            onWaypointDragEnded: { index, coordinate in
                viewModel.finishDragWaypoint(at: index, to: coordinate)
            },
            onBikeRouteInspect: { inspected in
                inspectedBikeRoute = inspected
            },
            onStartDragChanged: { coordinate in
                viewModel.dragStartLocation(to: coordinate)
            },
            onStartDragEnded: { coordinate in
                viewModel.setStartLocation(coordinate, startName: nil)
            },
            onEndDragChanged: { coordinate in
                viewModel.dragEndLocation(to: coordinate)
            },
            onEndDragEnded: { coordinate in
                viewModel.setEndLocation(coordinate, destinationName: nil)
            },
            onHomeDragChanged: { coordinate in
                viewModel.updatePendingHomeLocation(coordinate)
            },
            onUserCameraGesture: handleNavigationUserCameraGesture
        )
    }
    
    private func parseCoordinate(from text: String) -> CLLocationCoordinate2D? {
        let parts = text.split(separator: ",").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        if parts.count == 2,
           let lat = Double(parts[0]),
           let lon = Double(parts[1]) {
            return CLLocationCoordinate2D(latitude: lat, longitude: lon)
        }
        return nil
    }

    private func coordinateDistance(_ a: CLLocationCoordinate2D, to b: CLLocationCoordinate2D) -> CLLocationDistance {
        CLLocation(latitude: a.latitude, longitude: a.longitude)
            .distance(from: CLLocation(latitude: b.latitude, longitude: b.longitude))
    }
}

// MARK: - HUD Layout State

struct MapHUDLayoutState: Equatable {
    let hasSelectedHistoryRoute: Bool
    let isSelectingHomeLocation: Bool
    let hasMapSelectionMode: Bool
    let isSearchExpanded: Bool
    let isKeyboardVisible: Bool
    let hasFocusedSearchField: Bool
    let hasInspectedBikeRoute: Bool
    let hasRouteResponse: Bool

    var isShowingRoutePlanningPanel: Bool {
        !hasSelectedHistoryRoute && !isSelectingHomeLocation && !hasMapSelectionMode && isSearchExpanded
    }

    var shouldHideRouteOverviewForSearch: Bool {
        isKeyboardVisible && hasFocusedSearchField
    }

    var shouldHideFloatingMapControls: Bool {
        isShowingRoutePlanningPanel || isKeyboardVisible || hasFocusedSearchField
    }

    var hasVisibleBottomCard: Bool {
        isSelectingHomeLocation
            || hasInspectedBikeRoute
            || (!shouldHideRouteOverviewForSearch && hasRouteResponse)
    }

    var floatingControlsBottomPadding: CGFloat {
        hasVisibleBottomCard ? 0 : 40
    }
}

// MARK: - Preference Keys

private struct EndRowBottomKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = max(value, nextValue()) }
}

// MARK: - Subviews: User Location Marker

struct UserLocationMarker: View {
    /// Holds a direct reference to the @Observable LocationManager so that SwiftUI sets up
    /// observation tracking here, inside the annotation's own hosted SwiftUI view.  This
    /// guarantees heading changes re-render the arrow even when MapKit reuses a cached
    /// MKAnnotationView and skips propagating parent-level content updates.
    var locationManager: LocationManager

    var body: some View {
        let heading = locationManager.currentHeading
        ZStack {
            Image(systemName: "triangle.fill")
                .resizable()
                .scaledToFit()
                .frame(width: 14, height: 14)
                .foregroundColor(.primaryMint)
                .opacity(0.7)
                .offset(y: -12)
                .rotationEffect(.degrees(heading))
                .animation(.easeInOut(duration: 0.2), value: heading)

            Circle()
                .fill(Color.white)
                .frame(width: 16, height: 16)
                .shadow(radius: 3)

            Circle()
                .fill(Color.primaryMint)
                .frame(width: 10, height: 10)
        }
    }
}
