import SwiftUI
import UIKit
import MapKit
import CoreLocation
import MapLibre

/// Info returned when the user taps an official bike-route vector feature on the map.
struct InspectedBikeRoute: Equatable, Identifiable {
    let id = UUID()
    let name: String
    let facilityType: String
    let category: String
    let coordinate: CLLocationCoordinate2D

    static func == (lhs: InspectedBikeRoute, rhs: InspectedBikeRoute) -> Bool {
        lhs.name == rhs.name &&
        lhs.facilityType == rhs.facilityType &&
        lhs.category == rhs.category &&
        lhs.coordinate.latitude == rhs.coordinate.latitude &&
        lhs.coordinate.longitude == rhs.coordinate.longitude
    }
}

/// Battery-aware camera throttle for active navigation:
/// allows an update when >= 1.0 s elapsed OR > 3° heading delta OR > 5 m displacement.
struct NavigationCameraThrottle {
    static let minIntervalSeconds: TimeInterval = 1.0
    static let minHeadingDeltaDegrees: Double = 3.0
    static let minDistanceMeters: CLLocationDistance = 5.0

    private(set) var lastTimestamp: Date?
    private(set) var lastHeading: CLLocationDirection?
    private(set) var lastLocation: CLLocation?

    mutating func reset() {
        lastTimestamp = nil
        lastHeading = nil
        lastLocation = nil
    }

    mutating func shouldUpdate(location: CLLocation, heading: CLLocationDirection, now: Date = Date()) -> Bool {
        guard let prevTime = lastTimestamp,
              let prevHeading = lastHeading,
              let prevLocation = lastLocation else {
            record(location: location, heading: heading, now: now)
            return true
        }

        let elapsed = now.timeIntervalSince(prevTime)
        let headingDiff = Self.shortestHeadingDelta(from: prevHeading, to: heading)
        let distance = location.distance(from: prevLocation)

        if elapsed >= Self.minIntervalSeconds ||
            headingDiff > Self.minHeadingDeltaDegrees ||
            distance > Self.minDistanceMeters {
            record(location: location, heading: heading, now: now)
            return true
        }
        return false
    }

    private mutating func record(location: CLLocation, heading: CLLocationDirection, now: Date) {
        lastTimestamp = now
        lastHeading = heading
        lastLocation = location
    }

    static func shortestHeadingDelta(from lhs: CLLocationDirection, to rhs: CLLocationDirection) -> Double {
        let diff = abs((rhs - lhs).truncatingRemainder(dividingBy: 360.0))
        return diff > 180.0 ? 360.0 - diff : diff
    }
}

/// Tracks whether the active-navigation camera is auto-following the rider or
/// paused for free-pan / zoom exploration (Google Maps style).
struct NavigationCameraFollowState: Equatable {
    private(set) var isFollowing: Bool = true
    private(set) var recenterRevision: Int = 0

    func shouldShowRecenterButton(isNavigationActive: Bool, isPickingStopOnMap: Bool) -> Bool {
        isNavigationActive && !isFollowing && !isPickingStopOnMap
    }

    mutating func beginNavigation() {
        isFollowing = true
        recenterRevision &+= 1
    }

    mutating func endNavigation() {
        isFollowing = true
    }

    mutating func handleUserCameraGesture(forRevision revision: Int? = nil) {
        if let revision, revision != recenterRevision {
            return
        }
        isFollowing = false
    }

    mutating func recenter() {
        isFollowing = true
        recenterRevision &+= 1
    }
}

private enum MapLibreAnnotationKind: Equatable {
    case start
    case destination
    case home
    case stop(index: Int, displayNumber: Int)
    case via(index: Int)

    var reuseIdentifier: String {
        switch self {
        case .start: return "cbm-pin-start"
        case .destination: return "cbm-pin-destination"
        case .home: return "cbm-pin-home"
        case .stop: return "cbm-pin-stop"
        case .via: return "cbm-pin-via"
        }
    }

    var signatureKey: String {
        switch self {
        case .start: return "start"
        case .destination: return "destination"
        case .home: return "home"
        case .stop(let index, let displayNumber): return "stop:\(index):\(displayNumber)"
        case .via(let index): return "via:\(index)"
        }
    }
}

private final class MapLibrePinAnnotation: MLNPointAnnotation {
    let kind: MapLibreAnnotationKind

    init(kind: MapLibreAnnotationKind, coordinate: CLLocationCoordinate2D, title: String?) {
        self.kind = kind
        super.init()
        self.coordinate = coordinate
        self.title = title
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }
}

private final class DraggablePinAnnotationView: MLNAnnotationView {
    var onDragStateChange: ((MLNAnnotationViewDragState) -> Void)?
    private let badgeView = UIView()
    private let iconView = UIImageView()
    private let numberLabel = UILabel()

    override init(annotation: (any MLNAnnotation)?, reuseIdentifier: String?) {
        super.init(annotation: annotation, reuseIdentifier: reuseIdentifier)
        frame = CGRect(x: 0, y: 0, width: 34, height: 34)
        centerOffset = CGVector(dx: 0, dy: -6)
        backgroundColor = .clear

        badgeView.frame = CGRect(x: 2, y: 2, width: 30, height: 30)
        badgeView.layer.cornerRadius = 15
        badgeView.layer.borderWidth = 2.5
        badgeView.layer.borderColor = UIColor.white.cgColor
        badgeView.layer.shadowColor = UIColor.black.cgColor
        badgeView.layer.shadowOpacity = 0.45
        badgeView.layer.shadowRadius = 4
        badgeView.layer.shadowOffset = CGSize(width: 0, height: 2)
        addSubview(badgeView)

        iconView.frame = CGRect(x: 7, y: 7, width: 16, height: 16)
        iconView.contentMode = .scaleAspectFit
        iconView.tintColor = .white
        badgeView.addSubview(iconView)

        numberLabel.frame = badgeView.bounds
        numberLabel.textAlignment = .center
        numberLabel.font = .systemFont(ofSize: 13, weight: .bold)
        numberLabel.textColor = .white
        numberLabel.isHidden = true
        badgeView.addSubview(numberLabel)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    func configure(for kind: MapLibreAnnotationKind, draggable: Bool) {
        switch kind {
        case .start:
            centerOffset = CGVector(dx: 0, dy: -6)
            badgeView.frame = CGRect(x: 2, y: 2, width: 30, height: 30)
            badgeView.layer.cornerRadius = 15
            badgeView.layer.borderWidth = 2.5
            badgeView.layer.borderColor = UIColor.white.cgColor
            badgeView.backgroundColor = UIColor(Color.primaryMint)
            iconView.frame = CGRect(x: 7, y: 7, width: 16, height: 16)
            iconView.image = UIImage(systemName: "location.fill")
            iconView.isHidden = false
            numberLabel.isHidden = true
        case .destination:
            centerOffset = CGVector(dx: 0, dy: -6)
            badgeView.frame = CGRect(x: 2, y: 2, width: 30, height: 30)
            badgeView.layer.cornerRadius = 15
            badgeView.layer.borderWidth = 2.5
            badgeView.layer.borderColor = UIColor.white.cgColor
            badgeView.backgroundColor = UIColor(Color.errorRose)
            iconView.frame = CGRect(x: 7, y: 7, width: 16, height: 16)
            iconView.image = UIImage(systemName: "mappin")
            iconView.isHidden = false
            numberLabel.isHidden = true
        case .home:
            centerOffset = CGVector(dx: 0, dy: -6)
            badgeView.frame = CGRect(x: 2, y: 2, width: 30, height: 30)
            badgeView.layer.cornerRadius = 15
            badgeView.layer.borderWidth = 2.5
            badgeView.layer.borderColor = UIColor.white.cgColor
            badgeView.backgroundColor = UIColor(Color.mintGlow)
            iconView.frame = CGRect(x: 7, y: 7, width: 16, height: 16)
            iconView.image = UIImage(systemName: "house.fill")
            iconView.isHidden = false
            numberLabel.isHidden = true
        case .stop(_, let displayNumber):
            centerOffset = CGVector(dx: 0, dy: -4)
            badgeView.frame = CGRect(x: 3, y: 3, width: 28, height: 28)
            badgeView.layer.cornerRadius = 14
            badgeView.layer.borderWidth = 2.5
            badgeView.layer.borderColor = UIColor.white.cgColor
            badgeView.backgroundColor = UIColor(red: 0.96, green: 0.62, blue: 0.04, alpha: 1.0)
            iconView.isHidden = true
            numberLabel.frame = badgeView.bounds
            numberLabel.text = "\(displayNumber)"
            numberLabel.isHidden = false
        case .via:
            centerOffset = .zero
            badgeView.frame = CGRect(x: 8, y: 8, width: 18, height: 18)
            badgeView.layer.cornerRadius = 9
            badgeView.layer.borderWidth = 2.5
            badgeView.layer.borderColor = UIColor(Color.primaryMint).cgColor
            badgeView.backgroundColor = UIColor.white
            iconView.isHidden = true
            numberLabel.isHidden = true
        }
        isDraggable = draggable
    }

    override func setDragState(_ dragState: MLNAnnotationViewDragState, animated: Bool) {
        super.setDragState(dragState, animated: animated)
        onDragStateChange?(dragState)
    }
}

struct MapLibreMapView: UIViewRepresentable {
    static let bikeRouteLayerIDs: Set<String> = [
        "bike-routes-designated",
        "bike-routes-sharrows-band",
        "bike-routes-sharrows-fill",
        "bike-routes-sharrows",
        "bike-routes-lanes-casing",
        "bike-routes-lanes",
        "bike-routes-lanes-opposite",
        "bike-routes-lanes-icons",
        "bike-routes-protected-barrier",
        "bike-routes-protected-barrier-opposite",
        "bike-routes-protected",
        "bike-routes-protected-opposite",
        "bike-routes-protected-icons",
        "bike-routes-connectors",
        "bike-routes-soft-trails",
        "bike-routes-sidepaths",
        "bike-routes-paths",
        "bike-routes-featured-halo",
        "bike-routes-featured",
        "bike-routes-featured-labels",
        "bike-routes-labels"
    ]

    static let userInteractionCameraReasons: MLNCameraChangeReason = [
        .gesturePan,
        .gesturePinch,
        .gestureRotate,
        .gestureZoomIn,
        .gestureZoomOut,
        .gestureOneFingerZoom,
        .gestureTilt,
        .resetNorth
    ]

    static func isUserInteractionCameraReason(_ reason: MLNCameraChangeReason) -> Bool {
        !reason.intersection(userInteractionCameraReasons).isEmpty
    }

    @Binding var cameraPosition: MapCameraPosition

    let styleURL: URL
    var styleReloadNonce: Int = 0
    var cameraForceApplyNonce: Int = 0
    let mapTheme: MapTheme
    let isNavigationActive: Bool
    let startLocation: CLLocationCoordinate2D?
    let endLocation: CLLocationCoordinate2D?
    let selectedHistoryActualCoordinates: [CLLocationCoordinate2D]
    let pendingHomeCoordinate: CLLocationCoordinate2D?
    let userCoordinate: CLLocationCoordinate2D?
    let routeCoordinatePaths: [[CLLocationCoordinate2D]]
    var styledRoutePolylines: [StyledRoutePolyline] = []
    var routeIntersectionMarkers: [RouteIntersectionMarker] = []
    let waypoints: [RouteWaypoint]
    let showOfficialRoutes: Bool
    let isSelectingHomeLocation: Bool
    let mapSelectionMode: MapSelectionTarget?
    let onMapTap: (CLLocationCoordinate2D) -> Void
    var onMapLongPress: (CLLocationCoordinate2D) -> Void = { _ in }
    var onWaypointTap: (Int) -> Void = { _ in }
    var onWaypointDragChanged: (Int, CLLocationCoordinate2D) -> Void = { _, _ in }
    var onWaypointDragEnded: (Int, CLLocationCoordinate2D) -> Void = { _, _ in }
    let onBikeRouteInspect: (InspectedBikeRoute?) -> Void
    let onStartDragChanged: (CLLocationCoordinate2D) -> Void
    let onStartDragEnded: (CLLocationCoordinate2D) -> Void
    let onEndDragChanged: (CLLocationCoordinate2D) -> Void
    let onEndDragEnded: (CLLocationCoordinate2D) -> Void
    let onHomeDragChanged: (CLLocationCoordinate2D) -> Void
    var onUserCameraGesture: (Int) -> Void = { _ in }

    func makeCoordinator() -> Coordinator {
        Coordinator(self)
    }

    func makeUIView(context: Context) -> MLNMapView {
        let mapView = MLNMapView(frame: .zero, styleURL: styleURL)
        mapView.delegate = context.coordinator
        mapView.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        mapView.showsUserLocation = false
        mapView.compassView.compassVisibility = .adaptive
        mapView.logoView.isHidden = true
        mapView.attributionButton.isHidden = false
        mapView.allowsRotating = true
        mapView.allowsTilting = false
        mapView.maximumPitch = 0
        mapView.preferredFramesPerSecond = isNavigationActive
            ? MLNMapViewPreferredFramesPerSecond(rawValue: 30)
            : .default

        let tapGesture = UITapGestureRecognizer(target: context.coordinator, action: #selector(Coordinator.handleTap(_:)))
        tapGesture.delegate = context.coordinator
        for recognizer in mapView.gestureRecognizers ?? [] where recognizer is UITapGestureRecognizer {
            tapGesture.require(toFail: recognizer)
        }
        mapView.addGestureRecognizer(tapGesture)

        let longPressGesture = UILongPressGestureRecognizer(
            target: context.coordinator,
            action: #selector(Coordinator.handleLongPress(_:))
        )
        longPressGesture.minimumPressDuration = 0.45
        longPressGesture.allowableMovement = 12
        longPressGesture.delegate = context.coordinator
        mapView.addGestureRecognizer(longPressGesture)

        context.coordinator.lastAppliedStyleURL = styleURL
        context.coordinator.lastStyleReloadNonce = styleReloadNonce
        context.coordinator.lastCameraForceApplyNonce = cameraForceApplyNonce
        context.coordinator.applyCamera(cameraPosition, to: mapView, animated: false)
        return mapView
    }

    func updateUIView(_ mapView: MLNMapView, context: Context) {
        context.coordinator.parent = self

        let targetFPS: MLNMapViewPreferredFramesPerSecond = isNavigationActive
            ? MLNMapViewPreferredFramesPerSecond(rawValue: 30)
            : .default
        if mapView.preferredFramesPerSecond != targetFPS {
            mapView.preferredFramesPerSecond = targetFPS
        }

        if context.coordinator.lastAppliedStyleURL != styleURL {
            context.coordinator.lastAppliedStyleURL = styleURL
            context.coordinator.lastStyleReloadNonce = styleReloadNonce
            context.coordinator.styleLoaded = false
            mapView.styleURL = styleURL
        } else if context.coordinator.lastStyleReloadNonce != styleReloadNonce {
            context.coordinator.lastStyleReloadNonce = styleReloadNonce
            context.coordinator.styleLoaded = false
            mapView.reloadStyle(nil)
        }

        let forceCameraApply = context.coordinator.lastCameraForceApplyNonce != cameraForceApplyNonce
        context.coordinator.lastCameraForceApplyNonce = cameraForceApplyNonce
        context.coordinator.applyCamera(cameraPosition, to: mapView, animated: true, force: forceCameraApply)
        context.coordinator.updateAnnotations(on: mapView)
        if let style = mapView.style, context.coordinator.styleLoaded {
            context.coordinator.syncBikeRoutesVisibility(in: style)
            context.coordinator.updateDynamicLayers(in: style)
        }
    }

    final class Coordinator: NSObject, MLNMapViewDelegate, UIGestureRecognizerDelegate {
        var parent: MapLibreMapView
        var lastAppliedStyleURL: URL?
        var lastStyleReloadNonce: Int = 0
        var lastCameraForceApplyNonce: Int = 0
        var styleLoaded = false

        private var isApplyingCamera = false
        private var isUserCameraGestureActive = false
        private var isActivelyDraggingAnnotation = false
        private var lastCameraSignature: String?
        private var lastPinSignature: String?
        private var pinAnnotations: [MapLibrePinAnnotation] = []
        private var lastRouteOverlaySignature: String?
        private var lastCrossingSignature: String?
        private var lastWaypointSignature: String?
        private var lastUserCoordSignature: String?

        private static let routeCasingSourceID = "cbm-active-route-casing-source"
        private static let routeCasingLayerID = "cbm-active-route-casing-layer"
        private static let routeSourceID = "cbm-active-route-source"
        private static let routeLayerID = "cbm-active-route-layer"
        private static let crossingSourceID = "cbm-route-crossings-source"
        private static let crossingLayerID = "cbm-route-crossings-layer"
        private static let historySourceID = "cbm-history-route-source"
        private static let historyLayerID = "cbm-history-route-layer"
        private static let historyDotSourceID = "cbm-history-dot-source"
        private static let historyDotLayerID = "cbm-history-dot-layer"
        private static let waypointSourceID = "cbm-waypoints-source"
        private static let waypointLayerID = "cbm-waypoints-layer"
        private static let userHaloSourceID = "cbm-user-location-source"
        private static let userHaloLayerID = "cbm-user-halo-layer"
        private static let userDotLayerID = "cbm-user-dot-layer"

        init(_ parent: MapLibreMapView) {
            self.parent = parent
        }

        @objc func handleTap(_ recognizer: UITapGestureRecognizer) {
            guard recognizer.state == .ended,
                  let mapView = recognizer.view as? MLNMapView else { return }

            let point = recognizer.location(in: mapView)
            let coordinate = mapView.convert(point, toCoordinateFrom: mapView)

            if parent.isSelectingHomeLocation || parent.mapSelectionMode != nil {
                parent.onBikeRouteInspect(nil)
                parent.onMapTap(coordinate)
                return
            }

            guard parent.showOfficialRoutes, !parent.isNavigationActive else {
                parent.onBikeRouteInspect(nil)
                return
            }

            let hitRect = CGRect(x: point.x - 14, y: point.y - 14, width: 28, height: 28)
            let features = mapView.visibleFeatures(in: hitRect, styleLayerIdentifiers: MapLibreMapView.bikeRouteLayerIDs)
            if let feature = features.first {
                let attrs = feature.attributes
                let name = (attrs["name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
                let onroadSubtype = (attrs["onroad_subtype"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let rawCategory = (attrs["route_category"] as? String) ?? "other"
                let pathSubtype = (attrs["path_subtype"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let featuredRoute = (attrs["featured_route"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
                let featuredTier = (attrs["featured_tier"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let designation = BikeRouteDesignation.resolve(
                    routeCategory: rawCategory,
                    pathSubtype: pathSubtype,
                    onroadSubtype: onroadSubtype,
                    featuredRoute: featuredRoute,
                    featuredTier: featuredTier
                )
                let category = designation?.rawValue ?? rawCategory
                let rawFacility = (attrs["FACILITYTYPE"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
                let facility: String
                if let designation {
                    facility = designation.inspectionLabel(rawFacilityType: rawFacility)
                } else if let rawFacility, !rawFacility.isEmpty {
                    facility = rawFacility
                } else {
                    facility = "Bike Route"
                }
                let inspected = InspectedBikeRoute(
                    name: (name?.isEmpty == false ? name! : "Official Bike Route"),
                    facilityType: facility,
                    category: category,
                    coordinate: coordinate
                )
                parent.onBikeRouteInspect(inspected)
            } else {
                parent.onBikeRouteInspect(nil)
            }
        }

        @objc func handleLongPress(_ recognizer: UILongPressGestureRecognizer) {
            guard recognizer.state == .began,
                  let mapView = recognizer.view as? MLNMapView else { return }
            guard !parent.isSelectingHomeLocation,
                  !parent.isNavigationActive,
                  parent.mapSelectionMode == nil else { return }

            let point = recognizer.location(in: mapView)
            // Do not intercept long-presses that begin on a draggable pin annotation view.
            var hitView = mapView.hitTest(point, with: nil)
            while let current = hitView, current !== mapView {
                if current is DraggablePinAnnotationView {
                    return
                }
                hitView = current.superview
            }

            let coordinate = mapView.convert(point, toCoordinateFrom: mapView)
            let feedback = UIImpactFeedbackGenerator(style: .medium)
            feedback.impactOccurred()
            parent.onMapLongPress(coordinate)
        }

        func gestureRecognizer(_ gestureRecognizer: UIGestureRecognizer, shouldRecognizeSimultaneouslyWith otherGestureRecognizer: UIGestureRecognizer) -> Bool {
            true
        }

        // MARK: - MLNMapViewDelegate

        func mapView(_ mapView: MLNMapView, didFinishLoading style: MLNStyle) {
            styleLoaded = true
            lastRouteOverlaySignature = nil
            lastWaypointSignature = nil
            lastUserCoordSignature = nil
            syncBikeRoutesVisibility(in: style)
            ensureDynamicLayers(in: style)
            updateDynamicLayers(in: style)
            updateAnnotations(on: mapView)
        }

        func mapView(_ mapView: MLNMapView, regionWillChangeWith reason: MLNCameraChangeReason, animated: Bool) {
            let isUserGesture = MapLibreMapView.isUserInteractionCameraReason(reason)
            if isUserGesture && !isApplyingCamera && !reason.contains(.transitionCancelled) {
                isUserCameraGestureActive = true
                if parent.isNavigationActive {
                    let gestureRevision = parent.cameraForceApplyNonce
                    let callback = parent.onUserCameraGesture
                    DispatchQueue.main.async {
                        callback(gestureRevision)
                    }
                }
            }
        }

        func mapView(_ mapView: MLNMapView, regionDidChangeWith reason: MLNCameraChangeReason, animated: Bool) {
            isUserCameraGestureActive = false

            guard !isApplyingCamera else { return }
            let cam = mapView.camera
            lastCameraSignature = String(
                format: "c:%.6f:%.6f:%.1f:%.1f:%.1f",
                cam.centerCoordinate.latitude,
                cam.centerCoordinate.longitude,
                cam.altitude,
                cam.heading,
                0.0
            )
            parent.cameraPosition = .camera(
                MapCamera(
                    centerCoordinate: cam.centerCoordinate,
                    distance: cam.altitude,
                    heading: cam.heading,
                    pitch: 0.0
                )
            )
        }

        func mapView(_ mapView: MLNMapView, viewFor annotation: any MLNAnnotation) -> MLNAnnotationView? {
            guard let pin = annotation as? MapLibrePinAnnotation else { return nil }
            let reuseID = pin.kind.reuseIdentifier
            let view = (mapView.dequeueReusableAnnotationView(withIdentifier: reuseID) as? DraggablePinAnnotationView)
                ?? DraggablePinAnnotationView(annotation: pin, reuseIdentifier: reuseID)
            view.annotation = pin
            let allowDrag = !parent.isNavigationActive && (pin.kind == .home || !parent.isSelectingHomeLocation)
            view.configure(for: pin.kind, draggable: allowDrag)
            view.onDragStateChange = { [weak self, weak pin] dragState in
                guard let self, let pin else { return }
                switch dragState {
                case .starting:
                    self.isActivelyDraggingAnnotation = true
                case .dragging:
                    self.isActivelyDraggingAnnotation = true
                    self.handleDrag(pin, ended: false)
                case .ending, .canceling:
                    self.isActivelyDraggingAnnotation = false
                    self.handleDrag(pin, ended: true)
                case .none:
                    self.isActivelyDraggingAnnotation = false
                @unknown default:
                    self.isActivelyDraggingAnnotation = false
                }
            }
            return view
        }

        func mapView(_ mapView: MLNMapView, didSelect annotation: any MLNAnnotation) {
            guard !parent.isNavigationActive,
                  !parent.isSelectingHomeLocation,
                  parent.mapSelectionMode == nil,
                  let pin = annotation as? MapLibrePinAnnotation else { return }
            switch pin.kind {
            case .stop(let index, _), .via(let index):
                mapView.deselectAnnotation(annotation, animated: false)
                parent.onWaypointTap(index)
            default:
                break
            }
        }

        private func handleDrag(_ annotation: MapLibrePinAnnotation, ended: Bool) {
            switch annotation.kind {
            case .start:
                ended ? parent.onStartDragEnded(annotation.coordinate) : parent.onStartDragChanged(annotation.coordinate)
            case .destination:
                ended ? parent.onEndDragEnded(annotation.coordinate) : parent.onEndDragChanged(annotation.coordinate)
            case .home:
                parent.onHomeDragChanged(annotation.coordinate)
            case .stop(let index, _), .via(let index):
                ended
                    ? parent.onWaypointDragEnded(index, annotation.coordinate)
                    : parent.onWaypointDragChanged(index, annotation.coordinate)
            }
        }

        // MARK: - Camera

        func applyCamera(_ position: MapCameraPosition, to mapView: MLNMapView, animated: Bool, force: Bool = false) {
            if isUserCameraGestureActive && !force {
                return
            }
            let signature = cameraSignature(for: position)
            guard force || signature != lastCameraSignature else { return }
            if force {
                isUserCameraGestureActive = false
            }
            lastCameraSignature = signature
            isApplyingCamera = true
            defer { isApplyingCamera = false }

            if let camera = position.camera {
                // Enforce flat 2D camera (pitch = 0) for battery efficiency & readability
                let mlnCamera = MLNMapCamera(
                    lookingAtCenter: camera.centerCoordinate,
                    altitude: max(120, camera.distance),
                    pitch: 0,
                    heading: camera.heading
                )
                mapView.setCamera(mlnCamera, withDuration: animated ? 0.35 : 0, animationTimingFunction: nil)
            } else if let region = position.region {
                let halfLat = max(0.0005, region.span.latitudeDelta / 2.0)
                let halfLon = max(0.0005, region.span.longitudeDelta / 2.0)
                let sw = CLLocationCoordinate2D(
                    latitude: max(-85.0, region.center.latitude - halfLat),
                    longitude: max(-180.0, region.center.longitude - halfLon)
                )
                let ne = CLLocationCoordinate2D(
                    latitude: min(85.0, region.center.latitude + halfLat),
                    longitude: min(180.0, region.center.longitude + halfLon)
                )
                let bounds = MLNCoordinateBounds(sw: sw, ne: ne)
                mapView.setVisibleCoordinateBounds(bounds, edgePadding: .zero, animated: animated, completionHandler: nil)
            }
        }

        private func cameraSignature(for position: MapCameraPosition) -> String {
            if let camera = position.camera {
                return String(
                    format: "c:%.6f:%.6f:%.1f:%.1f:%.1f",
                    camera.centerCoordinate.latitude,
                    camera.centerCoordinate.longitude,
                    camera.distance,
                    camera.heading,
                    0.0
                )
            }
            if let region = position.region {
                return String(
                    format: "r:%.6f:%.6f:%.6f:%.6f",
                    region.center.latitude,
                    region.center.longitude,
                    region.span.latitudeDelta,
                    region.span.longitudeDelta
                )
            }
            return "unknown"
        }

        // MARK: - Style Layers

        func syncBikeRoutesVisibility(in style: MLNStyle) {
            for layer in style.layers where layer.identifier.hasPrefix("bike-routes-") || MapLibreMapView.bikeRouteLayerIDs.contains(layer.identifier) {
                layer.isVisible = parent.showOfficialRoutes
            }
        }

        private func ensureDynamicLayers(in style: MLNStyle) {
            let emptyCollection = MLNShapeCollectionFeature(shapes: [])

            func ensureSource(_ id: String) -> MLNShapeSource {
                if let existing = style.source(withIdentifier: id) as? MLNShapeSource {
                    return existing
                }
                let src = MLNShapeSource(identifier: id, shape: emptyCollection, options: nil)
                style.addSource(src)
                return src
            }

            let casingSrc = ensureSource(Self.routeCasingSourceID)
            if style.layer(withIdentifier: Self.routeCasingLayerID) == nil {
                let layer = MLNLineStyleLayer(identifier: Self.routeCasingLayerID, source: casingSrc)
                layer.lineColor = NSExpression(forConstantValue: parent.mapTheme == .daylight ? UIColor.white : UIColor(red: 0.03, green: 0.04, blue: 0.07, alpha: 1.0))
                layer.lineWidth = NSExpression(forConstantValue: 10.5)
                layer.lineOpacity = NSExpression(forConstantValue: 0.85)
                layer.lineCap = NSExpression(forConstantValue: "round")
                layer.lineJoin = NSExpression(forConstantValue: "round")
                style.addLayer(layer)
            }

            let routeSrc = ensureSource(Self.routeSourceID)
            if style.layer(withIdentifier: Self.routeLayerID) == nil {
                let layer = MLNLineStyleLayer(identifier: Self.routeLayerID, source: routeSrc)
                let colorStops: [NSExpression: NSExpression] = [
                    NSExpression(forConstantValue: RouteQualityTier.great.rawValue): NSExpression(forConstantValue: RouteQualityTier.great.uiColor),
                    NSExpression(forConstantValue: RouteQualityTier.good.rawValue): NSExpression(forConstantValue: RouteQualityTier.good.uiColor),
                    NSExpression(forConstantValue: RouteQualityTier.fair.rawValue): NSExpression(forConstantValue: RouteQualityTier.fair.uiColor),
                    NSExpression(forConstantValue: RouteQualityTier.caution.rawValue): NSExpression(forConstantValue: RouteQualityTier.caution.uiColor),
                    NSExpression(forConstantValue: RouteQualityTier.poor.rawValue): NSExpression(forConstantValue: RouteQualityTier.poor.uiColor),
                ]
                layer.lineColor = NSExpression(
                    forMLNMatchingKey: NSExpression(forKeyPath: "quality"),
                    in: colorStops,
                    default: NSExpression(forConstantValue: UIColor(Color.primaryMint))
                )
                layer.lineWidth = NSExpression(forConstantValue: 6.5)
                layer.lineOpacity = NSExpression(forConstantValue: 0.96)
                layer.lineCap = NSExpression(forConstantValue: "round")
                layer.lineJoin = NSExpression(forConstantValue: "round")
                style.addLayer(layer)
            }

            let crossingSrc = ensureSource(Self.crossingSourceID)
            if style.layer(withIdentifier: Self.crossingLayerID) == nil {
                registerCrossingBadgeImages(in: style)
                let layer = MLNSymbolStyleLayer(identifier: Self.crossingLayerID, source: crossingSrc)
                layer.iconImageName = NSExpression(forKeyPath: "icon")
                layer.iconAllowsOverlap = NSExpression(forConstantValue: true)
                layer.iconIgnoresPlacement = NSExpression(forConstantValue: true)
                style.addLayer(layer)
            }

            let historySrc = ensureSource(Self.historySourceID)
            if style.layer(withIdentifier: Self.historyLayerID) == nil {
                let layer = MLNLineStyleLayer(identifier: Self.historyLayerID, source: historySrc)
                layer.lineColor = NSExpression(forConstantValue: UIColor(Color.primaryMint))
                layer.lineWidth = NSExpression(forConstantValue: 5.0)
                layer.lineOpacity = NSExpression(forConstantValue: 0.95)
                layer.lineCap = NSExpression(forConstantValue: "round")
                layer.lineJoin = NSExpression(forConstantValue: "round")
                style.addLayer(layer)
            }

            let historyDotSrc = ensureSource(Self.historyDotSourceID)
            if style.layer(withIdentifier: Self.historyDotLayerID) == nil {
                let layer = MLNCircleStyleLayer(identifier: Self.historyDotLayerID, source: historyDotSrc)
                layer.circleRadius = NSExpression(forConstantValue: 6.0)
                layer.circleColor = NSExpression(forConstantValue: UIColor(Color.primaryMint))
                layer.circleStrokeColor = NSExpression(forConstantValue: UIColor.white)
                layer.circleStrokeWidth = NSExpression(forConstantValue: 2.0)
                style.addLayer(layer)
            }

            let wpSrc = ensureSource(Self.waypointSourceID)
            if style.layer(withIdentifier: Self.waypointLayerID) == nil {
                let layer = MLNCircleStyleLayer(identifier: Self.waypointLayerID, source: wpSrc)
                layer.circleRadius = NSExpression(forConstantValue: 5.5)
                layer.circleColor = NSExpression(forConstantValue: UIColor(red: 1.0, green: 0.70, blue: 0.0, alpha: 1.0))
                layer.circleOpacity = NSExpression(forConstantValue: 0.85)
                layer.circleStrokeColor = NSExpression(forConstantValue: UIColor.white)
                layer.circleStrokeWidth = NSExpression(forConstantValue: 2.0)
                style.addLayer(layer)
            }

            let userSrc = ensureSource(Self.userHaloSourceID)
            if style.layer(withIdentifier: Self.userHaloLayerID) == nil {
                let halo = MLNCircleStyleLayer(identifier: Self.userHaloLayerID, source: userSrc)
                halo.circleRadius = NSExpression(forConstantValue: 13.0)
                halo.circleColor = NSExpression(forConstantValue: UIColor(red: 0.26, green: 0.52, blue: 0.96, alpha: 0.28))
                style.addLayer(halo)
            }
            if style.layer(withIdentifier: Self.userDotLayerID) == nil {
                let dot = MLNCircleStyleLayer(identifier: Self.userDotLayerID, source: userSrc)
                dot.circleRadius = NSExpression(forConstantValue: 7.0)
                dot.circleColor = NSExpression(forConstantValue: UIColor(red: 0.26, green: 0.52, blue: 0.96, alpha: 1.0))
                dot.circleStrokeColor = NSExpression(forConstantValue: UIColor.white)
                dot.circleStrokeWidth = NSExpression(forConstantValue: 2.5)
                style.addLayer(dot)
            }
        }

        func updateDynamicLayers(in style: MLNStyle) {
            ensureDynamicLayers(in: style)

            let routeSig = routeOverlaySignature()
            if routeSig != lastRouteOverlaySignature {
                lastRouteOverlaySignature = routeSig

                var casingShapes: [MLNPolylineFeature] = []
                for path in parent.routeCoordinatePaths where path.count >= 2 {
                    var mutable = path
                    casingShapes.append(MLNPolylineFeature(coordinates: &mutable, count: UInt(mutable.count)))
                }

                var coloredRouteShapes: [MLNPolylineFeature] = []
                if !parent.styledRoutePolylines.isEmpty {
                    for styled in parent.styledRoutePolylines where styled.coordinates.count >= 2 {
                        var mutable = styled.coordinates
                        let feature = MLNPolylineFeature(coordinates: &mutable, count: UInt(mutable.count))
                        feature.attributes = ["quality": styled.quality.rawValue]
                        coloredRouteShapes.append(feature)
                    }
                } else {
                    coloredRouteShapes = casingShapes
                }

                (style.source(withIdentifier: Self.routeCasingSourceID) as? MLNShapeSource)?.shape = MLNShapeCollectionFeature(shapes: casingShapes)
                (style.source(withIdentifier: Self.routeSourceID) as? MLNShapeSource)?.shape = MLNShapeCollectionFeature(shapes: coloredRouteShapes)

                var historyLineShapes: [MLNPolylineFeature] = []
                var historyDotShapes: [MLNPointFeature] = []
                if parent.routeCoordinatePaths.isEmpty {
                    if parent.selectedHistoryActualCoordinates.count >= 2 {
                        var mutable = parent.selectedHistoryActualCoordinates
                        historyLineShapes.append(MLNPolylineFeature(coordinates: &mutable, count: UInt(mutable.count)))
                    } else if parent.selectedHistoryActualCoordinates.count == 1,
                              let single = parent.selectedHistoryActualCoordinates.first {
                        let pt = MLNPointFeature()
                        pt.coordinate = single
                        historyDotShapes.append(pt)
                    }
                }
                (style.source(withIdentifier: Self.historySourceID) as? MLNShapeSource)?.shape = MLNShapeCollectionFeature(shapes: historyLineShapes)
                (style.source(withIdentifier: Self.historyDotSourceID) as? MLNShapeSource)?.shape = MLNShapeCollectionFeature(shapes: historyDotShapes)
            }

            // Update single colored controlled-intersection icons along the active route
            let crossingSig = parent.routeIntersectionMarkers
                .map { "\($0.id):\($0.crossingType):\($0.quality.rawValue)" }
                .joined(separator: "|")
            if crossingSig != lastCrossingSignature {
                lastCrossingSignature = crossingSig
                var crossingShapes: [MLNPointFeature] = []
                for marker in parent.routeIntersectionMarkers {
                    let pt = MLNPointFeature()
                    pt.coordinate = marker.coordinate
                    pt.attributes = ["icon": Self.crossingBadgeImageName(type: marker.crossingType, quality: marker.quality)]
                    crossingShapes.append(pt)
                }
                (style.source(withIdentifier: Self.crossingSourceID) as? MLNShapeSource)?.shape = MLNShapeCollectionFeature(shapes: crossingShapes)
            }

            // Waypoints are rendered as interactive draggable MLNPointAnnotations; keep the circle layer empty.
            if lastWaypointSignature != "empty" {
                lastWaypointSignature = "empty"
                (style.source(withIdentifier: Self.waypointSourceID) as? MLNShapeSource)?.shape = MLNShapeCollectionFeature(shapes: [])
            }

            let userSig = parent.userCoordinate.map { "\(rounded($0.latitude)),\(rounded($0.longitude))" } ?? "none"
            if userSig != lastUserCoordSignature {
                lastUserCoordSignature = userSig
                var userShapes: [MLNPointFeature] = []
                if let coord = parent.userCoordinate {
                    let pt = MLNPointFeature()
                    pt.coordinate = coord
                    userShapes.append(pt)
                }
                (style.source(withIdentifier: Self.userHaloSourceID) as? MLNShapeSource)?.shape = MLNShapeCollectionFeature(shapes: userShapes)
            }
        }

        // MARK: - Draggable Annotations

        func updateAnnotations(on mapView: MLNMapView) {
            guard !isActivelyDraggingAnnotation else { return }
            let nextPins = makePinAnnotations()
            let sig = "\(parent.isNavigationActive):" + nextPins
                .map { "\($0.kind.signatureKey):\(rounded($0.coordinate.latitude)):\(rounded($0.coordinate.longitude))" }
                .joined(separator: "|")
            guard sig != lastPinSignature else { return }
            lastPinSignature = sig

            if !pinAnnotations.isEmpty {
                mapView.removeAnnotations(pinAnnotations)
            }
            pinAnnotations = nextPins
            if !pinAnnotations.isEmpty {
                mapView.addAnnotations(pinAnnotations)
            }
        }

        private func makePinAnnotations() -> [MapLibrePinAnnotation] {
            var list: [MapLibrePinAnnotation] = []
            if !parent.isSelectingHomeLocation {
                if let start = parent.startLocation {
                    list.append(MapLibrePinAnnotation(kind: .start, coordinate: start, title: "Start"))
                } else if let first = parent.selectedHistoryActualCoordinates.first {
                    list.append(MapLibrePinAnnotation(kind: .start, coordinate: first, title: "Start"))
                }

                var stopNumber = 0
                for (idx, wp) in parent.waypoints.enumerated() {
                    if wp.kind == .stop {
                        stopNumber += 1
                        let label = wp.name.trimmingCharacters(in: .whitespacesAndNewlines)
                        list.append(MapLibrePinAnnotation(
                            kind: .stop(index: idx, displayNumber: stopNumber),
                            coordinate: wp.coordinate,
                            title: label.isEmpty ? "Stop \(stopNumber)" : label
                        ))
                    } else {
                        list.append(MapLibrePinAnnotation(
                            kind: .via(index: idx),
                            coordinate: wp.coordinate,
                            title: "Via point"
                        ))
                    }
                }

                if let end = parent.endLocation {
                    list.append(MapLibrePinAnnotation(kind: .destination, coordinate: end, title: "Destination"))
                } else if parent.selectedHistoryActualCoordinates.count >= 2,
                          let last = parent.selectedHistoryActualCoordinates.last {
                    list.append(MapLibrePinAnnotation(kind: .destination, coordinate: last, title: "Destination"))
                }
            }

            if let pendingHome = parent.pendingHomeCoordinate {
                list.append(MapLibrePinAnnotation(kind: .home, coordinate: pendingHome, title: "Home"))
            }
            return list
        }

        private static func crossingBadgeImageName(type: String, quality: RouteQualityTier) -> String {
            let normalizedType = (type == "bike_signal" || type == "flashing_beacon" || type == "crosswalk") ? type : "stop_light"
            return "cbm-crossing-\(normalizedType)-\(quality.rawValue)"
        }

        private func registerCrossingBadgeImages(in style: MLNStyle) {
            let types: [(String, String)] = [
                ("stop_light", "lightbulb.fill"),
                ("bike_signal", "bicycle"),
                ("flashing_beacon", "bolt.fill"),
                ("crosswalk", "figure.walk")
            ]
            let size = CGSize(width: 24, height: 24)
            let renderer = UIGraphicsImageRenderer(size: size)

            for (typeKey, fallbackSymbol) in types {
                let symbolName: String
                if typeKey == "stop_light" {
                    symbolName = UIImage(systemName: "trafficlight.fill") != nil ? "trafficlight.fill" : fallbackSymbol
                } else if typeKey == "flashing_beacon" {
                    symbolName = UIImage(systemName: "light.beacon.max.fill") != nil ? "light.beacon.max.fill" : fallbackSymbol
                } else {
                    symbolName = fallbackSymbol
                }
                for tier in RouteQualityTier.allCases {
                    let imgName = Self.crossingBadgeImageName(type: typeKey, quality: tier)
                    if style.image(forName: imgName) != nil { continue }
                    let badge = renderer.image { ctx in
                        let rect = CGRect(origin: .zero, size: size).insetBy(dx: 1.5, dy: 1.5)
                        let path = UIBezierPath(ovalIn: rect)
                        tier.uiColor.setFill()
                        path.fill()
                        UIColor.white.setStroke()
                        path.lineWidth = 2.0
                        path.stroke()

                        let glyphTint: UIColor = tier.isLightColor
                            ? UIColor(red: 0.06, green: 0.09, blue: 0.16, alpha: 1.0)
                            : .white
                        let cfg = UIImage.SymbolConfiguration(pointSize: 10.5, weight: .bold)
                        if let glyph = UIImage(systemName: symbolName, withConfiguration: cfg)?
                            .withTintColor(glyphTint, renderingMode: .alwaysOriginal) {
                            let gSize = glyph.size
                            let drawRect = CGRect(
                                x: (size.width - gSize.width) * 0.5,
                                y: (size.height - gSize.height) * 0.5,
                                width: gSize.width,
                                height: gSize.height
                            )
                            glyph.draw(in: drawRect)
                        }
                    }
                    style.setImage(badge, forName: imgName)
                }
            }
        }

        private func routeOverlaySignature() -> String {
            let styledSig = parent.styledRoutePolylines.map { poly in
                "\(poly.quality.rawValue):\(poly.coordinates.count)"
            }.joined(separator: ",")
            let routes = parent.routeCoordinatePaths.map { path in
                let first = path.first.map { "\(rounded($0.latitude)),\(rounded($0.longitude))" } ?? ""
                let mid = path.isEmpty ? "" : "\(rounded(path[path.count / 2].latitude)),\(rounded(path[path.count / 2].longitude))"
                let last = path.last.map { "\(rounded($0.latitude)),\(rounded($0.longitude))" } ?? ""
                return "\(path.count):\(first):\(mid):\(last)"
            }.joined(separator: ";")
            let history = parent.selectedHistoryActualCoordinates
            let historySig: String
            if history.isEmpty {
                historySig = "0"
            } else {
                let first = "\(rounded(history[0].latitude)),\(rounded(history[0].longitude))"
                let mid = "\(rounded(history[history.count / 2].latitude)),\(rounded(history[history.count / 2].longitude))"
                let last = "\(rounded(history[history.count - 1].latitude)),\(rounded(history[history.count - 1].longitude))"
                historySig = "\(history.count):\(first):\(mid):\(last)"
            }
            return "\(routes)|\(styledSig)|\(historySig)"
        }

        private func rounded(_ value: CLLocationDegrees) -> String {
            String(format: "%.6f", value)
        }
    }
}

/// Non-interactive MapLibre route preview card used inside `HistoryTabView`.
struct MapLibreHistoryPreviewView: UIViewRepresentable {
    let styleURL: URL
    let coordinates: [CLLocationCoordinate2D]
    let fallbackCoordinate: CLLocationCoordinate2D

    func makeCoordinator() -> Coordinator {
        Coordinator(self)
    }

    func makeUIView(context: Context) -> MLNMapView {
        let mapView = MLNMapView(frame: .zero, styleURL: styleURL)
        mapView.delegate = context.coordinator
        mapView.isUserInteractionEnabled = false
        mapView.allowsScrolling = false
        mapView.allowsZooming = false
        mapView.allowsRotating = false
        mapView.allowsTilting = false
        mapView.compassView.isHidden = true
        mapView.logoView.isHidden = true
        mapView.attributionButton.isHidden = true
        mapView.preferredFramesPerSecond = MLNMapViewPreferredFramesPerSecond(rawValue: 30)
        context.coordinator.lastStyleURL = styleURL
        context.coordinator.fitCamera(on: mapView)
        return mapView
    }

    func updateUIView(_ mapView: MLNMapView, context: Context) {
        context.coordinator.parent = self
        if context.coordinator.lastStyleURL != styleURL {
            context.coordinator.lastStyleURL = styleURL
            context.coordinator.styleLoaded = false
            mapView.styleURL = styleURL
        }
        if let style = mapView.style, context.coordinator.styleLoaded {
            context.coordinator.applyRoute(to: style)
        }
        context.coordinator.fitCamera(on: mapView)
    }

    final class Coordinator: NSObject, MLNMapViewDelegate {
        var parent: MapLibreHistoryPreviewView
        var lastStyleURL: URL?
        var styleLoaded = false
        private var lastFitSignature: String?

        private static let lineSourceID = "cbm-preview-line-source"
        private static let lineLayerID = "cbm-preview-line-layer"
        private static let startSourceID = "cbm-preview-start-source"
        private static let startLayerID = "cbm-preview-start-layer"
        private static let endSourceID = "cbm-preview-end-source"
        private static let endLayerID = "cbm-preview-end-layer"

        init(_ parent: MapLibreHistoryPreviewView) {
            self.parent = parent
        }

        func mapView(_ mapView: MLNMapView, didFinishLoading style: MLNStyle) {
            styleLoaded = true
            for layer in style.layers where layer.identifier.hasPrefix("bike-routes-") || MapLibreMapView.bikeRouteLayerIDs.contains(layer.identifier) {
                layer.isVisible = false
            }
            applyRoute(to: style)
            fitCamera(on: mapView)
        }

        func applyRoute(to style: MLNStyle) {
            let coords = parent.coordinates
            var lineShapes: [MLNPolylineFeature] = []
            if coords.count >= 2 {
                var mutable = coords
                lineShapes.append(MLNPolylineFeature(coordinates: &mutable, count: UInt(mutable.count)))
            }
            let lineCollection = MLNShapeCollectionFeature(shapes: lineShapes)
            if let src = style.source(withIdentifier: Self.lineSourceID) as? MLNShapeSource {
                src.shape = lineCollection
            } else {
                let src = MLNShapeSource(identifier: Self.lineSourceID, shape: lineCollection, options: nil)
                style.addSource(src)
                let layer = MLNLineStyleLayer(identifier: Self.lineLayerID, source: src)
                layer.lineColor = NSExpression(forConstantValue: UIColor(Color.mintGlow))
                layer.lineWidth = NSExpression(forConstantValue: 4.5)
                layer.lineCap = NSExpression(forConstantValue: "round")
                layer.lineJoin = NSExpression(forConstantValue: "round")
                style.addLayer(layer)
            }

            var startShapes: [MLNPointFeature] = []
            if let first = coords.first {
                let pt = MLNPointFeature()
                pt.coordinate = first
                startShapes.append(pt)
            }
            let startCollection = MLNShapeCollectionFeature(shapes: startShapes)
            if let src = style.source(withIdentifier: Self.startSourceID) as? MLNShapeSource {
                src.shape = startCollection
            } else {
                let src = MLNShapeSource(identifier: Self.startSourceID, shape: startCollection, options: nil)
                style.addSource(src)
                let layer = MLNCircleStyleLayer(identifier: Self.startLayerID, source: src)
                layer.circleRadius = NSExpression(forConstantValue: 6.0)
                layer.circleColor = NSExpression(forConstantValue: UIColor(Color.primaryMint))
                layer.circleStrokeColor = NSExpression(forConstantValue: UIColor.white)
                layer.circleStrokeWidth = NSExpression(forConstantValue: 2.0)
                style.addLayer(layer)
            }

            var endShapes: [MLNPointFeature] = []
            if coords.count >= 2, let last = coords.last {
                let pt = MLNPointFeature()
                pt.coordinate = last
                endShapes.append(pt)
            }
            let endCollection = MLNShapeCollectionFeature(shapes: endShapes)
            if let src = style.source(withIdentifier: Self.endSourceID) as? MLNShapeSource {
                src.shape = endCollection
            } else {
                let src = MLNShapeSource(identifier: Self.endSourceID, shape: endCollection, options: nil)
                style.addSource(src)
                let layer = MLNCircleStyleLayer(identifier: Self.endLayerID, source: src)
                layer.circleRadius = NSExpression(forConstantValue: 6.0)
                layer.circleColor = NSExpression(forConstantValue: UIColor(Color.errorRose))
                layer.circleStrokeColor = NSExpression(forConstantValue: UIColor.white)
                layer.circleStrokeWidth = NSExpression(forConstantValue: 2.0)
                style.addLayer(layer)
            }
        }

        func fitCamera(on mapView: MLNMapView) {
            let coords = parent.coordinates
            let sig = "\(coords.count):\(coords.first?.latitude ?? parent.fallbackCoordinate.latitude):\(coords.last?.longitude ?? parent.fallbackCoordinate.longitude)"
            guard sig != lastFitSignature else { return }
            lastFitSignature = sig

            if coords.count >= 2 {
                let lats = coords.map(\.latitude)
                let lons = coords.map(\.longitude)
                if let minLat = lats.min(), let maxLat = lats.max(),
                   let minLon = lons.min(), let maxLon = lons.max() {
                    let bounds = MLNCoordinateBounds(
                        sw: CLLocationCoordinate2D(latitude: minLat, longitude: minLon),
                        ne: CLLocationCoordinate2D(latitude: maxLat, longitude: maxLon)
                    )
                    mapView.setVisibleCoordinateBounds(
                        bounds,
                        edgePadding: UIEdgeInsets(top: 22, left: 22, bottom: 22, right: 22),
                        animated: false,
                        completionHandler: nil
                    )
                    return
                }
            }
            let center = coords.first ?? parent.fallbackCoordinate
            mapView.setCenter(center, zoomLevel: 14, animated: false)
        }
    }
}
