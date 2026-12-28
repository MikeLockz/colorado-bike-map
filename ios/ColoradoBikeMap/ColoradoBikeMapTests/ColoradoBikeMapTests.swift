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
        #expect(config.regions["boulder"]?.center == [40.025, -105.24])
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

    @MainActor @Test func offlineMapManagerEnforcesOpenFreeMapPolicyLimits() {
        #expect(OfflineMapManager.maxAllowedTiles <= 3_000)
        #expect(OfflineMapManager.maxPackBytes <= 50 * 1024 * 1024)
        #expect(OfflineMapManager.maxParallelConnections <= 4)
        #expect(OfflineMapManager.userAgent.hasPrefix("ColoradoBikeMap-iOS/"))
        #expect(OfflineMapManager.userAgent.contains("https://bike.lockdev.com"))
        #expect(OfflineMapManager.minZoom == 8)
        #expect(OfflineMapManager.maxZoom == 14)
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

}
