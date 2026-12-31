//
//  ColoradoBikeMapTests.swift
//  ColoradoBikeMapTests
//
//  Created by MBP on 6/5/26.
//

import Testing
import Foundation
import SwiftData
import CoreLocation
import MapLibre
@testable import ColoradoBikeMap

struct ColoradoBikeMapTests {

    @Test func example() async throws {
        // Write your test here and use APIs like `#expect(...)` to check expected conditions.
        // Swift Testing Documentation
        // https://developer.apple.com/documentation/testing
    }

    @MainActor @Test func backendConfigDecodesLegacyRegionPayload() throws {
        let payload = """
        {
          "presets": [],
          "weights": [],
          "regions": {
            "boulder": {
              "name": "Boulder",
              "bbox": [39.96, -105.30, 40.09, -105.18]
            }
          }
        }
        """

        let config = try JSONDecoder().decode(BackendConfig.self, from: Data(payload.utf8))

        #expect(config.defaultRegion == "boulder")
        #expect(config.regions["boulder"]?.id == "boulder")
        let center = try #require(config.regions["boulder"]?.center)
        #expect(center.count == 2)
        #expect(abs(center[0] - 40.025) < 1e-9)
        #expect(abs(center[1] - (-105.24)) < 1e-9)
        #expect(config.regions["boulder"]?.capabilities.playgrounds == true)
    }

    @Test func watchNavigationDistanceFormatterUsesFeetForNearbyManeuvers() {
        #expect(WatchNavigationDistanceFormatter.shortDistance(30.48) == "100 ft")
    }

    @Test func watchNavigationDistanceFormatterUsesMilesForLongerDistances() {
        #expect(WatchNavigationDistanceFormatter.shortDistance(1609.34) == "1.0 mi")
    }

    @MainActor @Test func playgroundsFilterBySelectedRegionWithMetadataAndLegacyFallback() {
        let viewModel = MapViewModel()
        let withRegionMetadata = [
            Playground(lat: 40.0095, lon: -105.2327, name: "Arapahoe Ridge Park", region: "boulder", city: "Boulder"),
            Playground(lat: 39.9501, lon: -105.0362, name: "Broadlands East Park", region: "broomfield", city: "Broomfield"),
            Playground(lat: 39.9664, lon: -105.1514, name: "Heritage Park Playground", region: "louisville_lafayette", city: "Louisville"),
            Playground(lat: 39.9929, lon: -105.1141, name: "Waneka Lake Park (playground)", region: "louisville_lafayette", city: "Louisville"),
        ]

        let llFiltered = viewModel.filterPlaygrounds(withRegionMetadata, for: "louisville_lafayette")
        #expect(llFiltered.map(\.name) == ["Heritage Park Playground", "Waneka Lake Park (playground)"])

        let broomfieldFiltered = viewModel.filterPlaygrounds(withRegionMetadata, for: "broomfield")
        #expect(broomfieldFiltered.map(\.name) == ["Broadlands East Park"])

        // Legacy backend payloads without `region` should fall back to the most specific containing region bbox
        let legacyPayloads = withRegionMetadata.map { Playground(lat: $0.lat, lon: $0.lon, name: $0.name) }
        let legacyLL = viewModel.filterPlaygrounds(legacyPayloads, for: "louisville_lafayette")
        #expect(legacyLL.map(\.name) == ["Heritage Park Playground", "Waneka Lake Park (playground)"])

        let legacyBroomfield = viewModel.filterPlaygrounds(legacyPayloads, for: "broomfield")
        #expect(legacyBroomfield.map(\.name) == ["Broadlands East Park"])
    }

    @MainActor @Test func navigationManagerProgressesManeuversSequentially() throws {
        let manager = NavigationManager()
        
        let config = ModelConfiguration(isStoredInMemoryOnly: true)
        let container = try ModelContainer(for: LocalRoute.self, LocalNavigationTick.self, LocalRouteTuningProfile.self, configurations: config)
        let modelContext = ModelContext(container)
        
        // Define route segments
        // Latitude: 1 degree = 111,000 meters.
        // Start: Lat 40.0, Lon -105.27.
        // Turn 1: Lat 40.0009 (~100m distance from start).
        // Destination: Lat 40.00315 (~350m total distance from start).
        let segment1 = RouteSegment(
            coords: [[40.0, -105.27], [40.0009, -105.27]],
            type: "separated_path",
            name: "Walnut St",
            length: 100.0,
            multiplier: 1.0,
            bikestress: nil,
            offstreetType: nil,
            bicyclesAllowed: nil,
            ebikeAllowed: nil
        )
        let segment2 = RouteSegment(
            coords: [[40.0009, -105.27], [40.00315, -105.27]],
            type: "separated_path",
            name: "Maple St",
            length: 250.0,
            multiplier: 1.0,
            bikestress: nil,
            offstreetType: nil,
            bicyclesAllowed: nil,
            ebikeAllowed: nil
        )
        
        // Start navigation
        manager.start(segments: [segment1, segment2], modelContext: modelContext)
        
        // Verify we started correctly
        #expect(manager.isActive)
        #expect(manager.maneuvers.count == 3) // Start Walnut, Turn onto Maple, Destination
        
        // Verify index is 0 initially (Walnut St)
        #expect(manager.currentManeuverIndex == 0)
        #expect(manager.currentBannerManeuver?.instruction.contains("Walnut") == true)
        
        // Send a location update at 0m (user is still at start)
        let startLoc = CLLocation(latitude: 40.0, longitude: -105.27)
        manager.updateLocation(startLoc)
        // With corrected logic, we remain on Maneuver 0 because we haven't traversed 20m yet (passedManeuverDistance)
        #expect(manager.currentManeuverIndex == 0)
        
        // Send location update at 15m along Walnut St (Lat 40.000135)
        let loc15m = CLLocation(latitude: 40.000135, longitude: -105.27)
        manager.updateLocation(loc15m)
        // Still on Maneuver 0 (15m < 20m threshold)
        #expect(manager.currentManeuverIndex == 0)
        
        // Send location update at 25m along Walnut St (Lat 40.000225)
        let loc25m = CLLocation(latitude: 40.000225, longitude: -105.27)
        manager.updateLocation(loc25m)
        // Now traversed >= 20m, should advance to Maneuver 1 (Turn onto Maple St)
        #expect(manager.currentManeuverIndex == 1)
        #expect(manager.currentBannerManeuver?.instruction.contains("Maple") == true)
        
        // Send location update at 115m (15m past the turn onto Maple St, Lat 40.001035)
        let loc115m = CLLocation(latitude: 40.001035, longitude: -105.27)
        manager.updateLocation(loc115m)
        // Turn is at 100m, threshold is 100 + 20 = 120m. Since 115m < 120m, we are still on Maneuver 1
        #expect(manager.currentManeuverIndex == 1)
        
        // Send location update at 125m (25m past the turn onto Maple St, Lat 40.001125)
        let loc125m = CLLocation(latitude: 40.001125, longitude: -105.27)
        manager.updateLocation(loc125m)
        // Now traversed 125m >= 120m threshold, should advance to Maneuver 2 (Destination)
        #expect(manager.currentManeuverIndex == 2)
        #expect(manager.currentBannerManeuver?.instruction.contains("destination") == true)
    }

    @Test func locationManagerBatteryModesAndHeadingLifecycle() {
        let manager = LocationManager()

        // Default browsing mode uses lower-power accuracy/distance and keeps compass heading off
        #expect(manager.trackingMode == .browsing)
        #expect(manager.realProviderDesiredAccuracy == kCLLocationAccuracyNearestTenMeters)
        #expect(manager.realProviderDistanceFilter == 25.0)
        #expect(manager.isRealCompassHeadingActive == false)

        manager.startUpdating()
        #expect(manager.isRealCompassHeadingActive == false)

        // Switching to navigation ramps accuracy/distance and activates foreground heading
        manager.setTrackingMode(.navigation)
        #expect(manager.realProviderDesiredAccuracy == kCLLocationAccuracyBest)
        #expect(manager.realProviderDistanceFilter == 5.0)
        #expect(manager.isRealCompassHeadingActive == true)

        // Backgrounding during active navigation turns off compass heading while preserving tracking
        manager.setAppForeground(false)
        #expect(manager.isRealCompassHeadingActive == false)

        // Returning to foreground re-enables compass heading
        manager.setAppForeground(true)
        #expect(manager.isRealCompassHeadingActive == true)

        // Ending navigation returns to low-power browsing settings and turns off heading
        manager.setTrackingMode(.browsing)
        #expect(manager.realProviderDesiredAccuracy == kCLLocationAccuracyNearestTenMeters)
        #expect(manager.realProviderDistanceFilter == 25.0)
        #expect(manager.isRealCompassHeadingActive == false)

        manager.stopUpdating()
    }

    @Test func apiServiceBuildsAbsoluteMapStyleURLs() {
        let apiService = APIService()
        let darkURL = apiService.mapStyleURL(for: .dark)
        let daylightURL = apiService.mapStyleURL(for: .daylight)
        #expect(darkURL.absoluteString.hasSuffix("/map-styles/dark.json"))
        #expect(daylightURL.absoluteString.hasSuffix("/map-styles/daylight.json"))
        #expect(darkURL.scheme == "http" || darkURL.scheme == "https")

        apiService.setBaseURL("https://bike.lockdev.com")
        #expect(apiService.mapStyleURL(for: .dark).absoluteString == "https://bike.lockdev.com/map-styles/dark.json")
        #expect(apiService.mapStyleURL(for: .daylight).absoluteString == "https://bike.lockdev.com/map-styles/daylight.json")
        #expect(
            apiService.mapStyleURL(for: .dark, revision: "W/\"abc123_def-456\"").absoluteString
                == "https://bike.lockdev.com/map-styles/dark.json?v=abc123_def-456"
        )
        #expect(APIService.normalizeStyleRevision("\"f342209a48b058d74d33123a\"") == "f342209a48b058d74d33123a")
        #expect(APIService.normalizeStyleRevision("   ") == nil)
    }

    @Test func navigationCameraThrottleEnforcesIntervalHeadingAndDistanceThresholds() {
        var throttle = NavigationCameraThrottle()
        let t0 = Date(timeIntervalSince1970: 1_000)
        let loc0 = CLLocation(latitude: 40.015, longitude: -105.270)

        // First update always allowed
        #expect(throttle.shouldUpdate(location: loc0, heading: 90, now: t0) == true)

        // Small jitter within 1s, <= 3 deg, <= 5m is suppressed
        let locJitter = CLLocation(latitude: 40.01501, longitude: -105.270) // ~1.1m
        #expect(throttle.shouldUpdate(location: locJitter, heading: 92, now: t0.addingTimeInterval(0.4)) == false)

        // Heading delta > 3 deg triggers update immediately (including 359 -> 4 wraparound)
        #expect(throttle.shouldUpdate(location: locJitter, heading: 94.5, now: t0.addingTimeInterval(0.5)) == true)

        // Distance > 5m triggers update immediately
        let locMoved = CLLocation(latitude: 40.01510, longitude: -105.270) // ~11m
        #expect(throttle.shouldUpdate(location: locMoved, heading: 94.5, now: t0.addingTimeInterval(0.7)) == true)

        // Interval >= 1.0s triggers update even when stationary
        #expect(throttle.shouldUpdate(location: locMoved, heading: 94.5, now: t0.addingTimeInterval(1.8)) == true)

        // Wrap-around heading delta helper check
        #expect(abs(NavigationCameraThrottle.shortestHeadingDelta(from: 358, to: 2) - 4.0) < 1e-6)
    }

    @Test func navigationCameraFollowStatePausesOnUserGestureAndRecenters() {
        var follow = NavigationCameraFollowState()
        #expect(follow.isFollowing == true)
        #expect(follow.shouldShowRecenterButton(isNavigationActive: true, isPickingStopOnMap: false) == false)

        follow.beginNavigation()
        let initialRev = follow.recenterRevision
        #expect(follow.isFollowing == true)

        // User drags or pinches map during active navigation -> follow pauses & Re-center shows
        follow.handleUserCameraGesture()
        #expect(follow.isFollowing == false)
        #expect(follow.shouldShowRecenterButton(isNavigationActive: true, isPickingStopOnMap: false) == true)

        // Re-center stays hidden during map stop-picking or when nav is inactive
        #expect(follow.shouldShowRecenterButton(isNavigationActive: true, isPickingStopOnMap: true) == false)
        #expect(follow.shouldShowRecenterButton(isNavigationActive: false, isPickingStopOnMap: false) == false)

        // Tapping Re-center resumes follow, bumps revision, and hides the button
        follow.recenter()
        #expect(follow.isFollowing == true)
        #expect(follow.recenterRevision == initialRev + 1)
        #expect(follow.shouldShowRecenterButton(isNavigationActive: true, isPickingStopOnMap: false) == false)

        // A stale queued gesture callback from before Re-center must NOT pause follow again
        follow.handleUserCameraGesture(forRevision: initialRev)
        #expect(follow.isFollowing == true)
        #expect(follow.shouldShowRecenterButton(isNavigationActive: true, isPickingStopOnMap: false) == false)

        // A fresh gesture matching the current revision DOES pause follow
        follow.handleUserCameraGesture(forRevision: follow.recenterRevision)
        #expect(follow.isFollowing == false)

        // Ending navigation resets follow state for the next session
        follow.endNavigation()
        #expect(follow.isFollowing == true)
    }

    @Test func mapLibreUserInteractionCameraReasonsClassifyGesturesVsProgrammatic() {
        #expect(MapLibreMapView.isUserInteractionCameraReason(.gesturePan) == true)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.gesturePinch) == true)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.gestureRotate) == true)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.gestureZoomIn) == true)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.gestureZoomOut) == true)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.gestureOneFingerZoom) == true)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.resetNorth) == true)
        #expect(MapLibreMapView.isUserInteractionCameraReason([.programmatic, .resetNorth]) == true)

        #expect(MapLibreMapView.isUserInteractionCameraReason([]) == false)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.programmatic) == false)
        #expect(MapLibreMapView.isUserInteractionCameraReason(.transitionCancelled) == false)
    }

    @MainActor @Test func offlineMapManagerEnforcesOpenFreeMapPolicyLimits() {
        // Self-hosted Colorado basemap on Cloudflare R2 lifts the old 3,000-tile / 50 MB OpenFreeMap cap.
        #expect(OfflineMapManager.maxAllowedTiles == 25_000)
        #expect(OfflineMapManager.maxPackBytes == 250 * 1024 * 1024)
        #expect(OfflineMapManager.maxParallelConnections <= 4)
        #expect(OfflineMapManager.userAgent.hasPrefix("ColoradoBikeMap-iOS/"))
        #expect(OfflineMapManager.userAgent.contains("https://bike.lockdev.com"))
        #expect(OfflineMapManager.minZoom == 8)
        #expect(OfflineMapManager.maxZoom == 14)

        // Legacy packs without coverageRevision or from older coverage revisions must flag an update
        // even when liveStyleRevision is absent (offline) or matches the downloaded style revision.
        #expect(OfflineMapManager.needsUpdate(downloadedCoverageRevision: nil, downloadedStyleRevision: "rev1", liveStyleRevision: nil) == true)
        #expect(OfflineMapManager.needsUpdate(downloadedCoverageRevision: nil, downloadedStyleRevision: "rev1", liveStyleRevision: "rev1") == true)
        #expect(OfflineMapManager.needsUpdate(downloadedCoverageRevision: "front_range_2026_south_denver_v1", downloadedStyleRevision: "rev1", liveStyleRevision: "rev1") == true)
        #expect(OfflineMapManager.needsUpdate(downloadedCoverageRevision: "front_range_2026_self_hosted_v1", downloadedStyleRevision: "rev1", liveStyleRevision: "rev1") == true)
        #expect(OfflineMapManager.frontRangeServiceBbox == [39.52, -105.30, 40.42, -104.70])

        // Current-coverage packs only flag updates when the live style revision differs
        #expect(OfflineMapManager.needsUpdate(downloadedCoverageRevision: OfflineMapManager.coverageRevision, downloadedStyleRevision: "rev1", liveStyleRevision: nil) == false)
        #expect(OfflineMapManager.needsUpdate(downloadedCoverageRevision: OfflineMapManager.coverageRevision, downloadedStyleRevision: "rev1", liveStyleRevision: "rev1") == false)
        #expect(OfflineMapManager.needsUpdate(downloadedCoverageRevision: OfflineMapManager.coverageRevision, downloadedStyleRevision: "rev1", liveStyleRevision: "rev2") == true)
    }

    @Test func routeResponseDecodesLegacyAndElevationPayloadsSafely() throws {
        let legacyJSON = """
        {
          "region": "front_range",
          "total_length_meters": 1609.34,
          "total_weight": 800.0,
          "segments": [
            {
              "coords": [[40.015, -105.279], [40.016, -105.270]],
              "type": "separated_path",
              "name": "Boulder Creek Path",
              "length": 1609.34,
              "multiplier": 0.5
            }
          ]
        }
        """.data(using: .utf8)!
        let legacy = try JSONDecoder().decode(RouteResponse.self, from: legacyJSON)
        #expect(legacy.elevationSummary == nil)
        #expect(legacy.elevationProfile == nil)
        #expect(legacy.segments.first?.gradePct == nil)

        let phase1JSON = """
        {
          "region": "front_range",
          "total_length_meters": 3218.68,
          "total_weight": 2100.5,
          "elevation_summary": {
            "total_ascent_meters": 238.8,
            "total_descent_meters": 30.0,
            "min_elevation_meters": 1643.8,
            "max_elevation_meters": 1862.5,
            "max_grade_pct": 11.6
          },
          "elevation_profile": [
            { "distance_meters": 0.0, "elevation_meters": 1643.8, "grade_pct": 2.1 },
            { "distance_meters": 3218.7, "elevation_meters": 1862.5, "grade_pct": 8.4 }
          ],
          "segments": [
            {
              "coords": [[39.985, -105.249], [39.978, -105.275]],
              "type": "residential",
              "name": "Table Mesa Dr",
              "length": 3218.68,
              "multiplier": 1.2,
              "grade_pct": 6.8,
              "bike_route_network": "rcn",
              "bike_route_name": "NCAR Climb"
            }
          ]
        }
        """.data(using: .utf8)!
        let phase1 = try JSONDecoder().decode(RouteResponse.self, from: phase1JSON)
        #expect(phase1.elevationSummary?.totalAscentFeet == 783)
        #expect(phase1.elevationSummary?.maxGradePct == 11.6)
        #expect(phase1.elevationProfile?.count == 2)
        #expect(phase1.segments.first?.bikeRouteNetwork == "rcn")
        #expect(phase1.segments.first?.bikeRouteName == "NCAR Climb")
        #expect(phase1.segments.first?.gradePct == 6.8)
    }

    @Test func mapHUDLayoutHidesFloatingControlsWhenRoutePlannerOrKeyboardIsActive() {
        // Default browsing: floating map controls visible with bottom clearance above attribution.
        let browsing = MapHUDLayoutState(
            hasSelectedHistoryRoute: false,
            isSelectingHomeLocation: false,
            hasMapSelectionMode: false,
            isSearchExpanded: false,
            isKeyboardVisible: false,
            hasFocusedSearchField: false,
            hasInspectedBikeRoute: false,
            hasRouteResponse: false
        )
        #expect(browsing.shouldHideFloatingMapControls == false)
        #expect(browsing.hasVisibleBottomCard == false)
        #expect(browsing.floatingControlsBottomPadding == 40)

        // Active route with search collapsed: floating controls stack cleanly above route card.
        let activeRoute = MapHUDLayoutState(
            hasSelectedHistoryRoute: false,
            isSelectingHomeLocation: false,
            hasMapSelectionMode: false,
            isSearchExpanded: false,
            isKeyboardVisible: false,
            hasFocusedSearchField: false,
            hasInspectedBikeRoute: false,
            hasRouteResponse: true
        )
        #expect(activeRoute.shouldHideFloatingMapControls == false)
        #expect(activeRoute.hasVisibleBottomCard == true)
        #expect(activeRoute.floatingControlsBottomPadding == 0)

        // Route planner open with keyboard & active route (the reported overlap case):
        // hide both route overview and floating controls so destination pin button is unobstructed.
        let plannerWithKeyboard = MapHUDLayoutState(
            hasSelectedHistoryRoute: false,
            isSelectingHomeLocation: false,
            hasMapSelectionMode: false,
            isSearchExpanded: true,
            isKeyboardVisible: true,
            hasFocusedSearchField: true,
            hasInspectedBikeRoute: false,
            hasRouteResponse: true
        )
        #expect(plannerWithKeyboard.isShowingRoutePlanningPanel == true)
        #expect(plannerWithKeyboard.shouldHideRouteOverviewForSearch == true)
        #expect(plannerWithKeyboard.shouldHideFloatingMapControls == true)
        #expect(plannerWithKeyboard.hasVisibleBottomCard == false)

        // Route planner open even after dismissing keyboard (e.g. playground dropdown):
        // keep floating controls hidden so they never cover the panel or lists.
        let plannerNoKeyboard = MapHUDLayoutState(
            hasSelectedHistoryRoute: false,
            isSelectingHomeLocation: false,
            hasMapSelectionMode: false,
            isSearchExpanded: true,
            isKeyboardVisible: false,
            hasFocusedSearchField: false,
            hasInspectedBikeRoute: false,
            hasRouteResponse: false
        )
        #expect(plannerNoKeyboard.isShowingRoutePlanningPanel == true)
        #expect(plannerNoKeyboard.shouldHideFloatingMapControls == true)

        // Tapping the destination pin button enters map selection mode:
        // planner collapses to slim banner and floating controls return.
        let mapPinSelection = MapHUDLayoutState(
            hasSelectedHistoryRoute: false,
            isSelectingHomeLocation: false,
            hasMapSelectionMode: true,
            isSearchExpanded: true,
            isKeyboardVisible: false,
            hasFocusedSearchField: false,
            hasInspectedBikeRoute: false,
            hasRouteResponse: false
        )
        #expect(mapPinSelection.isShowingRoutePlanningPanel == false)
        #expect(mapPinSelection.shouldHideFloatingMapControls == false)

        // Inspected bike route card or Home selection card lifts floating controls above the card.
        let inspectedRoute = MapHUDLayoutState(
            hasSelectedHistoryRoute: false,
            isSelectingHomeLocation: false,
            hasMapSelectionMode: false,
            isSearchExpanded: false,
            isKeyboardVisible: false,
            hasFocusedSearchField: false,
            hasInspectedBikeRoute: true,
            hasRouteResponse: false
        )
        #expect(inspectedRoute.shouldHideFloatingMapControls == false)
        #expect(inspectedRoute.hasVisibleBottomCard == true)
        #expect(inspectedRoute.floatingControlsBottomPadding == 0)
    }

    @Test func savedRouteDecodesPayloadAndFormatsSubtitle() throws {
        let payload = """
        {
          "id": "sr_123",
          "name": "Creek Commute",
          "start_lat": 40.015,
          "start_lon": -105.270,
          "end_lat": 40.030,
          "end_lon": -105.234,
          "start_point_name": "Home",
          "end_point_name": "Valmont Bike Park",
          "waypoints": [{"lat": 40.021, "lon": -105.252, "name": "Creek Path", "kind": "stop"}],
          "region": "boulder",
          "total_length_meters": 4828.02,
          "notes": ""
        }
        """

        let route = try JSONDecoder().decode(SavedRoute.self, from: Data(payload.utf8))
        #expect(route.id == "sr_123")
        #expect(route.name == "Creek Commute")
        #expect(route.waypointCoordinates.count == 1)
        #expect(route.formattedSubtitle == "Home → Valmont Bike Park · 3.0 mi")
    }

    @MainActor @Test func mapViewModelSavesRenamesAndDeletesRouteLocally() async throws {
        let config = ModelConfiguration(isStoredInMemoryOnly: true)
        let container = try ModelContainer(
            for: LocalRoute.self, LocalNavigationTick.self, LocalRouteTuningProfile.self, LocalSavedRoute.self,
            configurations: config
        )
        let viewModel = MapViewModel()
        viewModel.pocketbaseToken = nil
        viewModel.currentUserId = nil
        viewModel.modelContext = ModelContext(container)

        #expect(viewModel.canSaveCurrentRoute == false)

        viewModel.startLocation = CLLocationCoordinate2D(latitude: 40.015, longitude: -105.270)
        viewModel.selectedStartName = "Pearl St"
        viewModel.endLocation = CLLocationCoordinate2D(latitude: 40.030, longitude: -105.234)
        viewModel.selectedDestinationName = "Valmont Bike Park"

        #expect(viewModel.canSaveCurrentRoute == true)
        #expect(viewModel.suggestedSavedRouteName() == "Pearl St to Valmont Bike Park")

        await viewModel.saveCurrentRoute(name: "Morning Ride")
        #expect(viewModel.savedRoutes.count == 1)
        #expect(viewModel.savedRoutes.first?.name == "Morning Ride")
        #expect(viewModel.matchingSavedRoute?.name == "Morning Ride")

        let saved = try #require(viewModel.savedRoutes.first)
        await viewModel.renameSavedRoute(saved, newName: "Evening Ride")
        #expect(viewModel.savedRoutes.first?.name == "Evening Ride")

        let renamed = try #require(viewModel.savedRoutes.first)
        await viewModel.deleteSavedRoute(renamed)
        #expect(viewModel.savedRoutes.isEmpty)
        #expect(viewModel.matchingSavedRoute == nil)
    }

    @MainActor @Test func mapViewModelBuildsAndParsesStatelessShareURLWithoutAccount() async throws {
        let viewModel = MapViewModel()
        viewModel.pocketbaseToken = nil
        viewModel.currentUserId = nil

        let url = try #require(viewModel.buildStatelessShareURL(
            name: "Creek Ride",
            startLat: 40.015,
            startLon: -105.270,
            endLat: 40.030,
            endLon: -105.234,
            startPointName: "Pearl St",
            endPointName: "Valmont Bike Park",
            waypoints: [RouteWaypoint(lat: 40.021, lon: -105.252, name: "Creek Path", kind: .stop)],
            region: "boulder"
        ))
        #expect(url.absoluteString.contains("start=40.015000,-105.270000"))
        #expect(url.absoluteString.contains("end=40.030000,-105.234000"))

        let handled = await viewModel.handleIncomingShareURL(url)
        #expect(handled == true)
        #expect(viewModel.isViewingSharedRoute == true)
        #expect(viewModel.activeSavedRouteName == "Creek Ride")
        #expect(viewModel.selectedStartName == "Pearl St")
        #expect(viewModel.selectedDestinationName == "Valmont Bike Park")
        #expect(viewModel.waypoints.count == 1)
    }

    @MainActor @Test func mapViewModelClearsPresetWaypointsWhenUserChangesEndpoints() async throws {
        let viewModel = MapViewModel()
        let preset = PresetConfig(
            name: "Broomfield Commons Tour",
            desc: "2.8 mi paved trail loop around Broomfield County Commons Park",
            start: [39.93577, -105.05090],
            end: [39.93577, -105.05090],
            waypoints: [
                RouteWaypoint(lat: 39.93486, lon: -105.03598, kind: .via),
                RouteWaypoint(lat: 39.92907, lon: -105.04047, kind: .via),
                RouteWaypoint(lat: 39.93046, lon: -105.05112, kind: .via)
            ],
            routeType: "broomfield_loop",
            region: "broomfield"
        )

        viewModel.selectPreset(preset)
        #expect(viewModel.waypoints.count == 3)
        #expect(viewModel.isWeightsLocked == true)

        // Setting a custom start clears preset waypoints and unlocks weights
        viewModel.setStartLocation(
            CLLocationCoordinate2D(latitude: 39.932, longitude: -105.059),
            startName: "Custom Start"
        )
        #expect(viewModel.waypoints.isEmpty)
        #expect(viewModel.isWeightsLocked == false)
        #expect(viewModel.selectedPresetName == nil)

        // Re-select preset, then set a custom destination
        viewModel.selectPreset(preset)
        #expect(viewModel.waypoints.count == 3)
        viewModel.setEndLocation(
            CLLocationCoordinate2D(latitude: 39.927, longitude: -105.080),
            destinationName: "Custom End"
        )
        #expect(viewModel.waypoints.isEmpty)
        #expect(viewModel.isWeightsLocked == false)

        // Re-select preset, then drag start pin
        viewModel.selectPreset(preset)
        #expect(viewModel.waypoints.count == 3)
        viewModel.dragStartLocation(to: CLLocationCoordinate2D(latitude: 39.933, longitude: -105.060))
        #expect(viewModel.waypoints.isEmpty)
        #expect(viewModel.isWeightsLocked == false)

        // Re-select preset, then clear destination
        viewModel.selectPreset(preset)
        #expect(viewModel.waypoints.count == 3)
        viewModel.clearEndLocation()
        #expect(viewModel.waypoints.isEmpty)
        #expect(viewModel.endLocation == nil)
        #expect(viewModel.isWeightsLocked == false)
    }

    @MainActor @Test func mapViewModelManagesMultiStopWaypointsAndPreservesUserStops() {
        let viewModel = MapViewModel()
        let startCoord = CLLocationCoordinate2D(latitude: 40.015, longitude: -105.270)
        let stop1Coord = CLLocationCoordinate2D(latitude: 40.020, longitude: -105.260)
        let stop2Coord = CLLocationCoordinate2D(latitude: 40.025, longitude: -105.250)
        let viaCoord = CLLocationCoordinate2D(latitude: 40.022, longitude: -105.255)
        let endCoord = CLLocationCoordinate2D(latitude: 40.030, longitude: -105.234)

        viewModel.startLocation = startCoord
        viewModel.selectedStartName = "Pearl St"
        viewModel.endLocation = endCoord
        viewModel.selectedDestinationName = "Valmont Bike Park"

        // + Add stop inserts before destination (after previous waypoints)
        let id1 = viewModel.addWaypoint(at: stop1Coord, name: "Coffee Shop", kind: .stop)
        #expect(id1 != nil)
        let id2 = viewModel.addEmptyStopBeforeDestination()
        #expect(id2 != nil)
        if let id2 {
            viewModel.setWaypointSlot(id: id2, coordinate: stop2Coord, name: "Bakery")
        }
        #expect(viewModel.waypoints.map(\.name) == ["Coffee Shop", "Bakery"])

        // User-added stops are preserved when changing custom start/end endpoints
        let newStart = CLLocationCoordinate2D(latitude: 40.014, longitude: -105.272)
        viewModel.setStartLocation(newStart, startName: "New Start")
        #expect(viewModel.waypoints.map(\.name) == ["Coffee Shop", "Bakery"])

        // Add a via shaping point and verify reorder clears via points (Google Maps behavior)
        _ = viewModel.addWaypoint(at: viaCoord, name: "", kind: .via, insertAt: 1)
        #expect(viewModel.waypoints.count == 3)
        #expect(viewModel.viaWaypointCount == 1)

        // Move Stop 1 ("Coffee Shop", unified index 1) to Start (unified index 0)
        viewModel.reorderAllEndpointsAndStops(fromIndex: 1, toIndex: 0)
        #expect(viewModel.selectedStartName == "Coffee Shop")
        #expect(viewModel.viaWaypointCount == 0)
        #expect(viewModel.waypoints.map(\.name) == ["New Start", "Bakery"])

        // Reverse route swaps Start <-> End and reverses named stops
        viewModel.reverseRoute()
        #expect(viewModel.selectedStartName == "Valmont Bike Park")
        #expect(viewModel.selectedDestinationName == "Coffee Shop")
        #expect(viewModel.waypoints.map(\.name) == ["Bakery", "New Start"])

        // Make loop turns current Destination into a named stop and loops back to Start
        viewModel.makeLoopRoute()
        #expect(viewModel.selectedDestinationName == "Valmont Bike Park")
        #expect(viewModel.waypoints.map(\.name) == ["Bakery", "New Start", "Coffee Shop"])

        // Visible leg summaries group consecutive via-split legs between visible stops
        viewModel.waypoints = [
            RouteWaypoint(lat: 40.020, lon: -105.260, name: "Coffee Shop", kind: .stop),
            RouteWaypoint(lat: 40.022, lon: -105.255, name: "", kind: .via)
        ]
        viewModel.selectedStartName = "Start"
        viewModel.selectedDestinationName = "End"
        viewModel.routeResponse = RouteResponse(
            region: "boulder",
            segments: [],
            legs: [
                RouteLeg(legIndex: 0, segmentStart: 0, segmentEnd: 1, distanceMeters: 1000, totalWeight: 500, elevationSummary: ElevationSummary(totalAscentMeters: 10, totalDescentMeters: 0, minElevationMeters: 1600, maxElevationMeters: 1610, maxGradePct: 2)),
                RouteLeg(legIndex: 1, segmentStart: 1, segmentEnd: 2, distanceMeters: 800, totalWeight: 400, elevationSummary: ElevationSummary(totalAscentMeters: 15, totalDescentMeters: 0, minElevationMeters: 1610, maxElevationMeters: 1625, maxGradePct: 3)),
                RouteLeg(legIndex: 2, segmentStart: 2, segmentEnd: 3, distanceMeters: 700, totalWeight: 350, elevationSummary: ElevationSummary(totalAscentMeters: 5, totalDescentMeters: 0, minElevationMeters: 1625, maxElevationMeters: 1630, maxGradePct: 1))
            ],
            totalLengthMeters: 2500,
            totalWeight: 1250,
            error: nil
        )
        let summaries = viewModel.visibleLegSummaries
        #expect(summaries.count == 2)
        #expect(summaries[0].fromLabel == "Start")
        #expect(summaries[0].toLabel == "Coffee Shop")
        #expect(summaries[0].distanceMeters == 1000)
        #expect(summaries[1].fromLabel == "Coffee Shop")
        #expect(summaries[1].toLabel == "End")
        #expect(summaries[1].distanceMeters == 1500)
        #expect(summaries[1].ascentMeters == 20)

        // Enforce 25-waypoint cap
        let capViewModel = MapViewModel()
        for i in 0..<25 {
            let added = capViewModel.addWaypoint(
                at: CLLocationCoordinate2D(latitude: 40.0 + Double(i) * 0.001, longitude: -105.27),
                name: "Stop \(i + 1)",
                kind: .stop
            )
            #expect(added != nil)
        }
        #expect(capViewModel.canAddWaypoint == false)
        #expect(capViewModel.addEmptyStopBeforeDestination() == nil)
        #expect(capViewModel.addWaypoint(at: CLLocationCoordinate2D(latitude: 40.05, longitude: -105.27), name: "Overflow") == nil)
    }

    @MainActor @Test func navigationManagerHandlesMultiStopManeuversAndActiveNavMutations() async throws {
        let manager = NavigationManager()
        let config = ModelConfiguration(isStoredInMemoryOnly: true)
        let container = try ModelContainer(for: LocalRoute.self, LocalNavigationTick.self, LocalRouteTuningProfile.self, configurations: config)
        let modelContext = ModelContext(container)

        let seg0 = RouteSegment(
            legIndex: 0,
            coords: [[40.000, -105.270], [40.002, -105.270]],
            type: "separated_path",
            name: "Creek Path",
            length: 222.0,
            multiplier: 1.0,
            bikestress: nil,
            offstreetType: nil,
            bicyclesAllowed: nil,
            ebikeAllowed: nil
        )
        let seg1 = RouteSegment(
            legIndex: 1,
            coords: [[40.002, -105.270], [40.004, -105.270]],
            type: "residential",
            name: "Pearl St",
            length: 222.0,
            multiplier: 1.0,
            bikestress: nil,
            offstreetType: nil,
            bicyclesAllowed: nil,
            ebikeAllowed: nil
        )
        let seg2 = RouteSegment(
            legIndex: 2,
            coords: [[40.004, -105.270], [40.006, -105.270]],
            type: "residential",
            name: "Spruce St",
            length: 222.0,
            multiplier: 1.0,
            bikestress: nil,
            offstreetType: nil,
            bicyclesAllowed: nil,
            ebikeAllowed: nil
        )

        let stopCoffee = RouteWaypoint(lat: 40.002, lon: -105.270, name: "Coffee Shop", kind: .stop)
        let viaBend = RouteWaypoint(lat: 40.004, lon: -105.270, name: "", kind: .via)
        let destCoord = CLLocationCoordinate2D(latitude: 40.006, longitude: -105.270)

        var capturedRequests: [RouteRequest] = []
        manager.routeFetcher = { request in
            capturedRequests.append(request)
            return RouteResponse(
                region: request.region,
                segments: [seg0, seg1, seg2],
                legs: [
                    RouteLeg(legIndex: 0, segmentStart: 0, segmentEnd: 1, distanceMeters: 222.0, totalWeight: 100),
                    RouteLeg(legIndex: 1, segmentStart: 1, segmentEnd: 2, distanceMeters: 222.0, totalWeight: 100),
                    RouteLeg(legIndex: 2, segmentStart: 2, segmentEnd: 3, distanceMeters: 222.0, totalWeight: 100)
                ],
                totalLengthMeters: 666.0,
                totalWeight: 300.0,
                error: nil
            )
        }

        manager.start(
            segments: [seg0, seg1, seg2],
            modelContext: modelContext,
            destinationName: "Valmont Bike Park",
            waypoints: [stopCoffee, viaBend],
            destinationCoordinate: destCoord
        )

        // Named stop gets an arrival maneuver; via point passes through silently
        let stopManeuvers = manager.maneuvers.filter(\.isStopArrival)
        #expect(stopManeuvers.count == 1)
        #expect(stopManeuvers.first?.instruction == "Arrive at Stop 1: Coffee Shop")
        #expect(manager.maneuvers.last?.instruction == "Arrive at destination")
        #expect(manager.nextStopSummary?.name == "Coffee Shop")
        #expect(manager.remainingStopItems.map(\.name) == ["Coffee Shop", "Valmont Bike Park"])

        // Adding a stop mid-ride inserts as NEXT immediate stop (index 0, Google Maps behavior)
        let bakery = RouteWaypoint(lat: 40.001, lon: -105.269, name: "Bakery", kind: .stop)
        let added = await manager.addNextStop(bakery, from: CLLocation(latitude: 40.000, longitude: -105.270))
        #expect(added == true)
        #expect(capturedRequests.last?.waypoints.map(\.name) == ["Bakery", "Coffee Shop", ""])
        #expect(manager.nextStopSummary?.name == "Bakery")

        // Reordering remaining stops clears via shaping points and can promote a stop to final destination
        let reordered = await manager.reorderRemainingStops(
            fromVisibleIndex: 0, // Bakery
            toVisibleIndex: 2,   // after Valmont Bike Park
            from: CLLocation(latitude: 40.000, longitude: -105.270)
        )
        #expect(reordered == true)
        #expect(manager.remainingViaCount == 0)
        #expect(manager.destinationName == "Bakery")
        #expect(capturedRequests.last?.waypoints.map(\.name) == ["Coffee Shop", "Valmont Bike Park"])

        // Removing a remaining stop reroutes cleanly
        let removed = await manager.removeRemainingWaypoint(at: 0, from: CLLocation(latitude: 40.000, longitude: -105.270))
        #expect(removed == true)
        #expect(capturedRequests.last?.waypoints.map(\.name) == ["Valmont Bike Park"])
    }

    @Test func bikeRouteDesignationPaletteMatchesDarkAndDaylightStyles() async throws {
        // Every bike designation present in dark.json / daylight.json must appear in the iOS legend
        #expect(BikeRouteDesignation.allCases.count == 10)
        #expect(BikeRouteDesignation.regionalSpine.hexColor(for: .dark) == "#22d3ee")
        #expect(BikeRouteDesignation.regionalSpine.hexColor(for: .daylight) == "#0369a1")
        #expect(BikeRouteDesignation.officialLoop.hexColor(for: .dark) == "#f59e0b")
        #expect(BikeRouteDesignation.officialLoop.hexColor(for: .daylight) == "#d97706")
        #expect(BikeRouteDesignation.multiUsePath.hexColor(for: .dark) == "#2dd4bf")
        #expect(BikeRouteDesignation.multiUsePath.hexColor(for: .daylight) == "#0d9488")
        #expect(BikeRouteDesignation.protectedLane.hexColor(for: .dark) == "#818cf8")
        #expect(BikeRouteDesignation.protectedLane.hexColor(for: .daylight) == "#4f46e5")
        #expect(BikeRouteDesignation.protectedLane.barrierHexColor(for: .dark) == "#f8fafc")
        #expect(BikeRouteDesignation.protectedLane.barrierHexColor(for: .daylight) == "#0f172a")
        #expect(BikeRouteDesignation.bikeLane.hexColor(for: .dark) == "#38bdf8")
        #expect(BikeRouteDesignation.bikeLane.hexColor(for: .daylight) == "#0284c7")
        #expect(BikeRouteDesignation.sidepath.hexColor(for: .dark) == "#7fa9a0")
        #expect(BikeRouteDesignation.sidepath.hexColor(for: .daylight) == "#58938a")
        #expect(BikeRouteDesignation.softTrail.hexColor(for: .dark) == "#e2b07e")
        #expect(BikeRouteDesignation.softTrail.hexColor(for: .daylight) == "#b45309")
        #expect(BikeRouteDesignation.sharrow.hexColor(for: .dark) == "#a78bfa")
        #expect(BikeRouteDesignation.sharrow.hexColor(for: .daylight) == "#8b5cf6")
        #expect(BikeRouteDesignation.sharrow.glyphHexColor(for: .dark) == "#d8b4fe")
        #expect(BikeRouteDesignation.sharrow.glyphHexColor(for: .daylight) == "#6d28d9")
        #expect(BikeRouteDesignation.designatedStreet.hexColor(for: .dark) == "#c084fc")
        #expect(BikeRouteDesignation.designatedStreet.hexColor(for: .daylight) == "#7c3aed")
        #expect(BikeRouteDesignation.connector.hexColor(for: .dark) == "#94a3b8")
        #expect(BikeRouteDesignation.connector.hexColor(for: .daylight) == "#475569")

        // Feature attribute resolution prioritizes featured tiers, sharrow subtype, and path subtypes
        #expect(BikeRouteDesignation.resolve(
            routeCategory: "paths",
            pathSubtype: "paved",
            onroadSubtype: nil,
            featuredRoute: "b180",
            featuredTier: "loop"
        ) == .officialLoop)
        #expect(BikeRouteDesignation.resolve(
            routeCategory: "paths",
            pathSubtype: "paved",
            onroadSubtype: nil,
            featuredRoute: "boulder_creek",
            featuredTier: "signature"
        ) == .regionalSpine)
        #expect(BikeRouteDesignation.resolve(
            routeCategory: "designated",
            pathSubtype: nil,
            onroadSubtype: "sharrow",
            featuredRoute: "",
            featuredTier: ""
        ) == .sharrow)
        #expect(BikeRouteDesignation.resolve(
            routeCategory: "paths",
            pathSubtype: "sidepath",
            onroadSubtype: nil,
            featuredRoute: nil,
            featuredTier: nil
        ) == .sidepath)
        #expect(BikeRouteDesignation.resolve(
            routeCategory: "connectors",
            pathSubtype: nil,
            onroadSubtype: nil,
            featuredRoute: nil,
            featuredTier: nil
        ) == .connector)

        // Inspection labels preserve physical facility type alongside featured tier designations
        #expect(BikeRouteDesignation.regionalSpine.inspectionLabel(rawFacilityType: "Multi-Use Path") == "Regional Spine · Multi-Use Path")
        #expect(BikeRouteDesignation.regionalSpine.inspectionLabel(rawFacilityType: "") == "Regional Spine Trail")
        #expect(BikeRouteDesignation.officialLoop.inspectionLabel(rawFacilityType: "Multi-Use Path") == "Official Loop · Multi-Use Path")
        #expect(BikeRouteDesignation.sharrow.inspectionLabel(rawFacilityType: "Designated Bike Route") == "Shared Lane (Sharrow)")
        #expect(BikeRouteDesignation.multiUsePath.inspectionLabel(rawFacilityType: "Multi-Use Path") == "Multi-Use Path")
    }

    @Test @MainActor func autoRegionResolvesOverlappingBboxesAndCorridor() {
        let vm = MapViewModel()
        vm.unifiedRoutingEnabled = true

        // Overlapping towns inside Broomfield's larger bbox should resolve to their specific town
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 40.015, longitude: -105.24)) == "boulder")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.94, longitude: -105.075)) == "broomfield")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.978, longitude: -105.132)) == "louisville_lafayette")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.952, longitude: -105.168)) == "superior")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 40.025, longitude: -105.050)) == "erie")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.895, longitude: -105.055)) == "westminster")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.810, longitude: -105.100)) == "arvada")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.755, longitude: -105.221)) == "golden")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.725, longitude: -105.095)) == "lakewood")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.745, longitude: -104.990)) == "denver")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.648, longitude: -104.988)) == "englewood")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.608, longitude: -105.017)) == "littleton")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.617, longitude: -104.915)) == "greenwood_village")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.579, longitude: -104.900)) == "centennial")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.553, longitude: -104.970)) == "highlands_ranch")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.7294, longitude: -104.8319)) == "aurora")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.8855, longitude: -104.9811)) == "thornton_northglenn")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.9853, longitude: -104.8206)) == "brighton_commerce_city")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 40.1672, longitude: -105.1019)) == "longmont")
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 40.3978, longitude: -105.0750)) == "loveland_berthoud")

        // Corridor coordinate (Davidson Mesa) falls back to nearest named region within service area
        let corridorRegion = vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 39.970, longitude: -105.175))
        #expect(corridorRegion != nil)

        // South Denver Metro corridor point inside unified serviceBbox but outside every named region box
        let southCorridor = CLLocationCoordinate2D(latitude: 39.54, longitude: -105.08)
        #expect(vm.serviceBbox == OfflineMapManager.frontRangeServiceBbox)
        #expect(vm.isWithinServiceArea(southCorridor) == true)
        #expect(vm.resolveNamedRegionId(for: southCorridor) != nil)

        // Outside Front Range returns nil
        #expect(vm.resolveNamedRegionId(for: CLLocationCoordinate2D(latitude: 0, longitude: 0)) == nil)
    }

    @Test @MainActor func autoRegionReactsToUserLocationRouteAndManualOverride() {
        let vm = MapViewModel()
        vm.unifiedRoutingEnabled = true

        let boulderCoord = CLLocationCoordinate2D(latitude: 40.015, longitude: -105.24)
        let louisvilleCoord = CLLocationCoordinate2D(latitude: 39.978, longitude: -105.132)
        let erieCoord = CLLocationCoordinate2D(latitude: 40.050, longitude: -105.050)
        let superiorCoord = CLLocationCoordinate2D(latitude: 39.946, longitude: -105.162)

        // 1. User location auto-selects without firing manual camera jump token
        vm.selectAutomaticRegion(for: louisvilleCoord)
        #expect(vm.activeRegionId == "louisville_lafayette")
        #expect(vm.regionSelectionSource == .autoLocation)
        #expect(vm.hasManualRegionSelection == false)
        #expect(vm.consumePendingRegionCameraFocus() == false)

        // 2. Manual selection holds against ambient GPS ticks and triggers camera focus
        vm.setActiveRegion("erie", manual: true)
        #expect(vm.activeRegionId == "erie")
        #expect(vm.hasManualRegionSelection == true)
        #expect(vm.consumePendingRegionCameraFocus() == true)

        vm.selectAutomaticRegion(for: louisvilleCoord)
        #expect(vm.activeRegionId == "erie")
        #expect(vm.hasManualRegionSelection == true)

        // 3. Setting a route point re-engages auto mode and follows the route location
        vm.setStartLocation(boulderCoord, startName: "Boulder")
        #expect(vm.activeRegionId == "boulder")
        #expect(vm.regionSelectionSource == .autoRoute)
        #expect(vm.hasManualRegionSelection == false)
        #expect(vm.consumePendingRegionCameraFocus() == false)

        // Ambient GPS tick in Louisville does not override active route in Boulder
        vm.selectAutomaticRegion(for: louisvilleCoord)
        #expect(vm.activeRegionId == "boulder")
        #expect(vm.regionSelectionSource == .autoRoute)

        // Setting a destination in Superior reactively switches to Superior
        vm.setEndLocation(superiorCoord, destinationName: "Superior")
        #expect(vm.activeRegionId == "superior")
        #expect(vm.regionSelectionSource == .autoRoute)

        // Clearing destination snaps back to start (Boulder)
        vm.clearEndLocation()
        #expect(vm.activeRegionId == "boulder")
        #expect(vm.regionSelectionSource == .autoRoute)

        // Clearing start snaps back to user location (Louisville & Lafayette)
        vm.clearStartLocation()
        #expect(vm.activeRegionId == "louisville_lafayette")
        #expect(vm.regionSelectionSource == .autoLocation)

        // Active navigation follows live GPS across borders even with a route set
        vm.setStartLocation(boulderCoord, startName: "Boulder")
        #expect(vm.activeRegionId == "boulder")
        vm.currentLocation = erieCoord
        vm.syncAutomaticRegion(isNavigating: true)
        #expect(vm.activeRegionId == "erie")
        #expect(vm.regionSelectionSource == .autoLocation)

        // Tapping Auto clears manual override
        vm.setActiveRegion("westminster", manual: true)
        #expect(vm.activeRegionId == "westminster")
        vm.enableAutomaticRegionSelection()
        #expect(vm.hasManualRegionSelection == false)
        #expect(vm.activeRegionId == "boulder")
    }

    @Test func routeQualityMergesContiguousTiersAndCollapsesIntersectionsToSingleIcon() {
        let seg1 = RouteSegment(
            coords: [[39.9200, -105.0500], [39.9210, -105.0500]],
            type: "separated_path",
            name: "Broomfield Trail",
            length: 110,
            multiplier: 0.32,
            bikestress: "Low",
            offstreetType: "Multi-Use Path",
            bicyclesAllowed: "Yes",
            ebikeAllowed: "Yes",
            quality: "great",
            qualityColor: "#00e676"
        )
        let seg2 = RouteSegment(
            coords: [[39.9210, -105.0500], [39.9220, -105.0500]],
            type: "separated_path",
            name: "Broomfield Trail",
            length: 110,
            multiplier: 0.32,
            bikestress: "Low",
            offstreetType: "Multi-Use Path",
            bicyclesAllowed: "Yes",
            ebikeAllowed: "Yes",
            quality: "great",
            qualityColor: "#00e676"
        )
        let seg3 = RouteSegment(
            coords: [[39.9220, -105.0500], [39.9230, -105.0500]],
            type: "sidewalk",
            name: "Sheridan Sidewalk",
            length: 110,
            multiplier: 4.8,
            bikestress: "None",
            offstreetType: "None",
            bicyclesAllowed: "Yes",
            ebikeAllowed: "Yes",
            speedMph: 45,
            arterialAdjacent: true
        )
        let seg4 = RouteSegment(
            coords: [[39.9230, -105.0500], [39.9240, -105.0500]],
            type: "busy_with_lane",
            name: "Sheridan Boulevard",
            length: 110,
            multiplier: 13.5,
            bikestress: "High",
            offstreetType: "None",
            bicyclesAllowed: "Yes",
            ebikeAllowed: "Yes",
            speedMph: 45
        )
        let response = RouteResponse(
            region: "broomfield",
            segments: [seg1, seg2, seg3, seg4],
            totalLengthMeters: 440,
            totalWeight: 2000,
            error: nil
        )

        let styled = response.styledRoutePolylines
        #expect(styled.count == 3)
        #expect(styled[0].quality == .great)
        #expect(styled[0].coordinates.count == 3)
        #expect(styled[1].quality == .caution)
        #expect(styled[2].quality == .poor)

        // Two signal nodes 14m apart at Sheridan & 120th collapse to 1 single red intersection icon
        let crossings = [
            CrossingSignal(
                id: 101,
                lat: 39.9220,
                lon: -105.0500,
                crossingType: "stop_light",
                description: "Signalized Crossing (Stop Light)",
                severity: "caution",
                qualityColor: "#ff7a00",
                majorRoadCount: 1,
                maxSpeedMph: 40,
                roadNames: ["Sheridan Boulevard"]
            ),
            CrossingSignal(
                id: 102,
                lat: 39.9221,
                lon: -105.0501,
                crossingType: "stop_light",
                description: "Signalized Crossing (Stop Light)",
                severity: "poor",
                qualityColor: "#ff1744",
                majorRoadCount: 2,
                maxSpeedMph: 50,
                roadNames: ["Sheridan Boulevard", "West 120th Avenue"]
            )
        ]

        let markers = buildRouteIntersectionMarkers(crossings: crossings, segments: response.segments)
        #expect(markers.count == 1)
        #expect(markers[0].quality == .poor)
        #expect(markers[0].majorRoadCount == 2)
        #expect(markers[0].maxSpeedMph == 50)
    }

}
