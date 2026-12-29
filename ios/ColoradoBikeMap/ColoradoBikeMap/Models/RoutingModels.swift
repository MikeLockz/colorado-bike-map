import Foundation
import CoreLocation
import SwiftUI
import UIKit

extension CLLocationCoordinate2D: @retroactive Equatable {
    public static func == (lhs: CLLocationCoordinate2D, rhs: CLLocationCoordinate2D) -> Bool {
        return lhs.latitude == rhs.latitude && lhs.longitude == rhs.longitude
    }
}

/// Represents a simple geographic coordinate.
struct GeoCoordinate: Codable, Equatable, Hashable {
    let latitude: Double
    let longitude: Double

    init(latitude: Double, longitude: Double) {
        self.latitude = latitude
        self.longitude = longitude
    }

    init(clLocationCoordinate2D coordinate: CLLocationCoordinate2D) {
        self.latitude = coordinate.latitude
        self.longitude = coordinate.longitude
    }

    var clCoordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: latitude, longitude: longitude)
    }
}

enum WaypointKind: String, Codable, Hashable {
    case stop
    case via
}

/// Canonical waypoint model shared across Backend, Web, and iOS.
struct RouteWaypoint: Codable, Hashable, Equatable {
    let lat: Double
    let lon: Double
    let name: String
    let kind: WaypointKind

    init(lat: Double, lon: Double, name: String = "", kind: WaypointKind = .stop) {
        self.lat = lat
        self.lon = lon
        self.name = name
        self.kind = kind
    }

    init(coordinate: CLLocationCoordinate2D, name: String = "", kind: WaypointKind = .stop) {
        self.lat = coordinate.latitude
        self.lon = coordinate.longitude
        self.name = name
        self.kind = kind
    }

    enum CodingKeys: String, CodingKey {
        case lat, lon, name, kind
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        lat = try container.decode(Double.self, forKey: .lat)
        lon = try container.decode(Double.self, forKey: .lon)
        name = try container.decodeIfPresent(String.self, forKey: .name) ?? ""
        kind = try container.decodeIfPresent(WaypointKind.self, forKey: .kind) ?? .stop
    }

    var coordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: lat, longitude: lon)
    }
}

/// Editable waypoint slot used by the Route Planner UI (supports draft empty stops before coordinates are chosen).
struct PlannerWaypointSlot: Identifiable, Equatable {
    let id: UUID
    var lat: Double?
    var lon: Double?
    var name: String
    var kind: WaypointKind

    init(
        id: UUID = UUID(),
        lat: Double? = nil,
        lon: Double? = nil,
        name: String = "",
        kind: WaypointKind = .stop
    ) {
        self.id = id
        self.lat = lat
        self.lon = lon
        self.name = name
        self.kind = kind
    }

    init(id: UUID = UUID(), waypoint: RouteWaypoint) {
        self.id = id
        self.lat = waypoint.lat
        self.lon = waypoint.lon
        self.name = waypoint.name
        self.kind = waypoint.kind
    }

    var coordinate: CLLocationCoordinate2D? {
        guard let lat, let lon else { return nil }
        return CLLocationCoordinate2D(latitude: lat, longitude: lon)
    }

    var isResolved: Bool {
        lat != nil && lon != nil
    }

    var asRouteWaypoint: RouteWaypoint? {
        guard let lat, let lon else { return nil }
        return RouteWaypoint(lat: lat, lon: lon, name: name, kind: kind)
    }
}

/// Aggregated leg summary between visible stops (Start -> Stop 1 -> ... -> Destination).
struct VisibleRouteLegSummary: Identifiable, Equatable {
    let id: Int
    let fromLabel: String
    let toLabel: String
    let distanceMeters: Double
    let ascentMeters: Double?

    var distanceMiles: Double {
        distanceMeters / 1609.34
    }

    var estimatedMinutes: Int {
        max(1, Int((distanceMiles * 5.0).rounded()))
    }

    var ascentFeet: Int? {
        guard let ascentMeters else { return nil }
        return Int((ascentMeters * 3.28084).rounded())
    }
}

/// Request payload for the `/api/route` endpoint.
struct RouteRequest: Codable {
    let region: String
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let waypoints: [RouteWaypoint]
    let weights: [String: Double]
    let offsets: [String: Double]?

    enum CodingKeys: String, CodingKey {
        case region
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case waypoints
        case weights
        case offsets
    }
}

struct AnalyticsSelectedPlace: Codable {
    let id: String?
    let name: String?
}

struct PlaceSearchAnalyticsRequest: Codable {
    let query: String
    let target: String?
    let limit: Int?
    let resultCount: Int?
    let selectedPlace: AnalyticsSelectedPlace?
    let source: String
    let clientSessionId: String
    let metadata: [String: String]?

    enum CodingKeys: String, CodingKey {
        case query
        case target
        case limit
        case resultCount = "result_count"
        case selectedPlace = "selected_place"
        case source
        case clientSessionId = "client_session_id"
        case metadata
    }
}

struct RouteAnalyticsEventRequest: Codable {
    let eventType: String
    let routeType: String?
    let routeId: String?
    let startLat: Double?
    let startLon: Double?
    let endLat: Double?
    let endLon: Double?
    let waypointCount: Int?
    let totalLengthMeters: Double?
    let totalWeight: Double?
    let segmentCount: Int?
    let startPointName: String?
    let endPointName: String?
    let weights: [String: Double]?
    let offsets: [String: Double]?
    let source: String
    let clientSessionId: String
    let metadata: [String: String]?

    enum CodingKeys: String, CodingKey {
        case eventType = "event_type"
        case routeType = "route_type"
        case routeId = "route_id"
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case waypointCount = "waypoint_count"
        case totalLengthMeters = "total_length_meters"
        case totalWeight = "total_weight"
        case segmentCount = "segment_count"
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case weights
        case offsets
        case source
        case clientSessionId = "client_session_id"
        case metadata
    }
}

/// Objective 5-tier route & intersection comfort/quality classification
/// aligned with backend `compute_edge_quality` / `compute_crossing_quality` and Web.
enum RouteQualityTier: String, Codable, CaseIterable, Equatable {
    case great
    case good
    case fair
    case caution
    case poor

    var severityRank: Int {
        switch self {
        case .great: return 1
        case .good: return 2
        case .fair: return 3
        case .caution: return 4
        case .poor: return 5
        }
    }

    var label: String {
        switch self {
        case .great: return "Dedicated Path"
        case .good: return "Quiet Street"
        case .fair: return "Moderate"
        case .caution: return "Caution"
        case .poor: return "High-Stress"
        }
    }

    var hexColor: String {
        switch self {
        case .great: return "#00e676"
        case .good: return "#84cc16"
        case .fair: return "#facc15"
        case .caution: return "#ff7a00"
        case .poor: return "#ff1744"
        }
    }

    var isLightColor: Bool {
        switch self {
        case .great, .good, .fair: return true
        case .caution, .poor: return false
        }
    }

    var uiColor: UIColor {
        switch self {
        case .great: return UIColor(red: 0.0, green: 0.902, blue: 0.463, alpha: 1.0)
        case .good: return UIColor(red: 0.518, green: 0.800, blue: 0.086, alpha: 1.0)
        case .fair: return UIColor(red: 0.980, green: 0.800, blue: 0.082, alpha: 1.0)
        case .caution: return UIColor(red: 1.0, green: 0.478, blue: 0.0, alpha: 1.0)
        case .poor: return UIColor(red: 1.0, green: 0.090, blue: 0.267, alpha: 1.0)
        }
    }

    var swiftUIColor: Color {
        Color(uiColor)
    }
}

struct StyledRoutePolyline: Equatable {
    let coordinates: [CLLocationCoordinate2D]
    let quality: RouteQualityTier

    static func == (lhs: StyledRoutePolyline, rhs: StyledRoutePolyline) -> Bool {
        guard lhs.quality == rhs.quality, lhs.coordinates.count == rhs.coordinates.count else {
            return false
        }
        return zip(lhs.coordinates, rhs.coordinates).allSatisfy { a, b in
            abs(a.latitude - b.latitude) < 1e-6 && abs(a.longitude - b.longitude) < 1e-6
        }
    }
}

struct CrossingSignal: Codable, Identifiable, Equatable {
    let id: Int64
    let lat: Double
    let lon: Double
    let crossingType: String
    let description: String?
    var severity: String? = nil
    var qualityColor: String? = nil
    var majorRoadCount: Int? = nil
    var maxSpeedMph: Int? = nil
    var roadNames: [String]? = nil

    enum CodingKeys: String, CodingKey {
        case id, lat, lon, description, severity
        case crossingType = "crossing_type"
        case qualityColor = "quality_color"
        case majorRoadCount = "major_road_count"
        case maxSpeedMph = "max_speed_mph"
        case roadNames = "road_names"
    }

    var coordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: lat, longitude: lon)
    }

    var resolvedQuality: RouteQualityTier {
        if let raw = severity?.lowercased(), let tier = RouteQualityTier(rawValue: raw) {
            return tier
        }
        let majorCount = majorRoadCount ?? 0
        let speed = maxSpeedMph ?? 0
        if crossingType == "crosswalk" {
            return (majorCount >= 1 || speed >= 35) ? .poor : .caution
        }
        if crossingType == "bike_signal" {
            if majorCount >= 2 { return .caution }
            if majorCount == 1 { return .fair }
            return .great
        }
        if majorCount >= 2 { return .poor }
        if majorCount == 1 && speed >= 40 { return .caution }
        if majorCount == 1 { return .fair }
        return .good
    }
}

/// Collapsed single icon representing a controlled intersection or crossing along an active route.
struct RouteIntersectionMarker: Identifiable, Equatable {
    let id: String
    let lat: Double
    let lon: Double
    let crossingType: String
    let quality: RouteQualityTier
    let majorRoadCount: Int
    let maxSpeedMph: Int
    let roadNames: [String]

    var coordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: lat, longitude: lon)
    }
}

/// Filters crossings within 40m of route vertices and collapses nearby intersection nodes (within 52m)
/// into 1 clean marker colored by the worst severity at that intersection.
func buildRouteIntersectionMarkers(
    crossings: [CrossingSignal],
    segments: [RouteSegment]
) -> [RouteIntersectionMarker] {
    guard !crossings.isEmpty, !segments.isEmpty else { return [] }

    var routePoints: [(Double, Double)] = []
    var minLat = Double.greatestFiniteMagnitude
    var maxLat = -Double.greatestFiniteMagnitude
    var minLon = Double.greatestFiniteMagnitude
    var maxLon = -Double.greatestFiniteMagnitude
    for seg in segments {
        for pt in seg.coords where pt.count >= 2 {
            let lat = pt[0]
            let lon = pt[1]
            routePoints.append((lat, lon))
            minLat = min(minLat, lat)
            maxLat = max(maxLat, lat)
            minLon = min(minLon, lon)
            maxLon = max(maxLon, lon)
        }
    }
    guard !routePoints.isEmpty else { return [] }

    let pad = 0.001
    minLat -= pad
    maxLat += pad
    minLon -= pad
    maxLon += pad

    func approxMeters(_ lat1: Double, _ lon1: Double, _ lat2: Double, _ lon2: Double) -> Double {
        let dy = (lat2 - lat1) * 111_000.0
        let cosLat = cos(((lat1 + lat2) * 0.5) * .pi / 180.0)
        let dx = (lon2 - lon1) * 111_000.0 * cosLat
        return hypot(dx, dy)
    }

    var nearby: [CrossingSignal] = []
    for c in crossings {
        if c.lat < minLat || c.lat > maxLat || c.lon < minLon || c.lon > maxLon { continue }
        for pt in routePoints {
            if approxMeters(c.lat, c.lon, pt.0, pt.1) <= 40.0 {
                nearby.append(c)
                break
            }
        }
    }
    guard !nearby.isEmpty else { return [] }

    // Deterministic centroid clustering within 52m so each intersection yields 1 single icon.
    let sorted = nearby.sorted { $0.id < $1.id }
    struct ClusterAcc {
        var members: [CrossingSignal]
        var sumLat: Double
        var sumLon: Double
        var lat: Double { sumLat / Double(members.count) }
        var lon: Double { sumLon / Double(members.count) }
    }

    var clusters: [ClusterAcc] = []
    for item in sorted {
        if let idx = clusters.firstIndex(where: { approxMeters($0.lat, $0.lon, item.lat, item.lon) <= 52.0 }) {
            clusters[idx].members.append(item)
            clusters[idx].sumLat += item.lat
            clusters[idx].sumLon += item.lon
        } else {
            clusters.append(ClusterAcc(members: [item], sumLat: item.lat, sumLon: item.lon))
        }
    }

    let typePriority: [String: Int] = ["bike_signal": 3, "stop_light": 2, "crosswalk": 1]
    return clusters.map { cluster in
        var worstQuality: RouteQualityTier = .great
        var maxMajor = 0
        var maxSpeed = 0
        var roadSet = Set<String>()
        var counts: [String: Int] = [:]

        for m in cluster.members {
            let q = m.resolvedQuality
            if q.severityRank > worstQuality.severityRank {
                worstQuality = q
            }
            maxMajor = max(maxMajor, m.majorRoadCount ?? 0)
            maxSpeed = max(maxSpeed, m.maxSpeedMph ?? 0)
            for name in m.roadNames ?? [] where !name.isEmpty {
                roadSet.insert(name)
            }
            counts[m.crossingType, default: 0] += 1
        }

        let dominantType = counts.max { lhs, rhs in
            if lhs.value != rhs.value { return lhs.value < rhs.value }
            return (typePriority[lhs.key] ?? 0) < (typePriority[rhs.key] ?? 0)
        }?.key ?? "stop_light"

        let idStr = cluster.members.map { String($0.id) }.sorted().joined(separator: ",")
        return RouteIntersectionMarker(
            id: idStr,
            lat: cluster.lat,
            lon: cluster.lon,
            crossingType: dominantType,
            quality: worstQuality,
            majorRoadCount: maxMajor,
            maxSpeedMph: maxSpeed,
            roadNames: roadSet.sorted()
        )
    }
}

/// Represents a single styled path segment on the map.
struct RouteSegment: Codable, Identifiable, Equatable {
    var id: String {
        // Compute simple unique ID based on first coordinate and name/type
        let firstCoord = coords.first ?? [0.0, 0.0]
        return "\(name)-\(type)-\(firstCoord[0])-\(firstCoord[1])"
    }

    var legIndex: Int? = nil
    let coords: [[Double]] // List of [lat, lon] pairs
    let type: String       // e.g., "separated_path", "residential", "crossing_safe"
    let name: String       // Street/path name
    let length: Double     // Distance in meters
    let multiplier: Double // Calculated weight modifier multiplier
    
    // Optional GIS details from OSM / Boulder Open Data
    let bikestress: String?
    let offstreetType: String?
    let bicyclesAllowed: String?
    let ebikeAllowed: String?
    var gradePct: Double? = nil
    var elevationGainM: Double? = nil
    var startElevationM: Double? = nil
    var endElevationM: Double? = nil
    var bikeRouteNetwork: String? = nil
    var bikeRouteName: String? = nil
    var quality: String? = nil
    var qualityColor: String? = nil
    var speedMph: Int? = nil
    var arterialAdjacent: Bool? = nil
    var crossingMajorRoads: Int? = nil

    enum CodingKeys: String, CodingKey {
        case legIndex = "leg_index"
        case coords, type, name, length, multiplier, bikestress
        case offstreetType = "offstreet_type"
        case bicyclesAllowed = "bicycles_allowed"
        case ebikeAllowed = "ebike_allowed"
        case gradePct = "grade_pct"
        case elevationGainM = "elevation_gain_m"
        case startElevationM = "start_elevation_m"
        case endElevationM = "end_elevation_m"
        case bikeRouteNetwork = "bike_route_network"
        case bikeRouteName = "bike_route_name"
        case quality
        case qualityColor = "quality_color"
        case speedMph = "speed_mph"
        case arterialAdjacent = "arterial_adjacent"
        case crossingMajorRoads = "crossing_major_roads"
    }
    
    var clCoordinates: [CLLocationCoordinate2D] {
        coords.map { CLLocationCoordinate2D(latitude: $0[0], longitude: $0[1]) }
    }

    var resolvedQualityTier: RouteQualityTier {
        if let raw = quality?.lowercased(), let tier = RouteQualityTier(rawValue: raw) {
            return tier
        }
        let speed = speedMph ?? 0
        let majorCross = crossingMajorRoads ?? 0
        if bicyclesAllowed == "No" || type == "blocked" || type == "crossing_unsafe" || type == "busy_undesignated" {
            return .poor
        }
        switch type {
        case "crossing_safe":
            if majorCross >= 2 { return .poor }
            if majorCross == 1 { return .caution }
            return speed >= 30 ? .fair : .good
        case "separated_path":
            return .great
        case "residential":
            return .good
        case "sharrow_minor":
            return speed >= 40 ? .caution : .fair
        case "sidewalk":
            return (arterialAdjacent == true || speed >= 40) ? .caution : .fair
        case "sidewalk_forced":
            return speed >= 45 ? .poor : .caution
        case "busy_with_lane":
            if speed > 0 && speed <= 25 { return .good }
            if speed > 0 && speed <= 35 { return .fair }
            if speed >= 40 || bikestress == "High" { return .poor }
            return .caution
        case "busy_with_sharrow":
            return (speed > 0 && speed <= 30) ? .caution : .poor
        default:
            return .good
        }
    }
}

struct ElevationSummary: Codable, Equatable {
    let totalAscentMeters: Double
    let totalDescentMeters: Double
    let minElevationMeters: Double
    let maxElevationMeters: Double
    let maxGradePct: Double

    enum CodingKeys: String, CodingKey {
        case totalAscentMeters = "total_ascent_meters"
        case totalDescentMeters = "total_descent_meters"
        case minElevationMeters = "min_elevation_meters"
        case maxElevationMeters = "max_elevation_meters"
        case maxGradePct = "max_grade_pct"
    }

    var totalAscentFeet: Int { Int((totalAscentMeters * 3.28084).rounded()) }
    var totalDescentFeet: Int { Int((totalDescentMeters * 3.28084).rounded()) }
    var minElevationFeet: Int { Int((minElevationMeters * 3.28084).rounded()) }
    var maxElevationFeet: Int { Int((maxElevationMeters * 3.28084).rounded()) }
}

struct ElevationProfilePoint: Codable, Equatable, Identifiable {
    var id: Double { distanceMeters }

    let distanceMeters: Double
    let elevationMeters: Double
    let gradePct: Double

    enum CodingKeys: String, CodingKey {
        case distanceMeters = "distance_meters"
        case elevationMeters = "elevation_meters"
        case gradePct = "grade_pct"
    }

    var distanceMiles: Double { distanceMeters / 1609.344 }
    var elevationFeet: Double { elevationMeters * 3.28084 }
}

struct RouteLeg: Codable, Equatable {
    let legIndex: Int
    let segmentStart: Int
    let segmentEnd: Int
    let distanceMeters: Double
    let totalWeight: Double
    var startSnapDistMeters: Double? = nil
    var endSnapDistMeters: Double? = nil
    var elevationSummary: ElevationSummary? = nil

    enum CodingKeys: String, CodingKey {
        case legIndex = "leg_index"
        case segmentStart = "segment_start"
        case segmentEnd = "segment_end"
        case distanceMeters = "distance_meters"
        case totalWeight = "total_weight"
        case startSnapDistMeters = "start_snap_dist_meters"
        case endSnapDistMeters = "end_snap_dist_meters"
        case elevationSummary = "elevation_summary"
    }
}

/// Response payload from the `/api/route` endpoint.
struct RouteResponse: Codable, Equatable {
    var region: String? = nil
    let segments: [RouteSegment]
    var legs: [RouteLeg]? = nil
    let totalLengthMeters: Double
    let totalWeight: Double
    let error: String?
    var elevationSummary: ElevationSummary? = nil
    var elevationProfile: [ElevationProfilePoint]? = nil

    enum CodingKeys: String, CodingKey {
        case region, segments, legs
        case totalLengthMeters = "total_length_meters"
        case totalWeight = "total_weight"
        case error
        case elevationSummary = "elevation_summary"
        case elevationProfile = "elevation_profile"
    }

    var continuousCoordinates: [CLLocationCoordinate2D] {
        routeCoordinatePaths.flatMap { $0 }
    }

    var routeCoordinatePaths: [[CLLocationCoordinate2D]] {
        mergeRoutePaths(segments.map { $0.clCoordinates })
    }

    /// Merges consecutive contiguous route segments that share the same quality tier
    /// into smooth polylines for quality-colored map rendering.
    var styledRoutePolylines: [StyledRoutePolyline] {
        var result: [StyledRoutePolyline] = []
        let epsilon = 1e-6

        for seg in segments {
            let pts = seg.clCoordinates
            guard pts.count >= 2 else { continue }
            let tier = seg.resolvedQualityTier
            if var last = result.last,
               last.quality == tier,
               let tail = last.coordinates.last,
               let head = pts.first,
               abs(tail.latitude - head.latitude) < epsilon,
               abs(tail.longitude - head.longitude) < epsilon {
                var merged = last.coordinates
                merged.append(contentsOf: pts.dropFirst())
                result[result.count - 1] = StyledRoutePolyline(coordinates: merged, quality: tier)
            } else {
                result.append(StyledRoutePolyline(coordinates: pts, quality: tier))
            }
        }
        return result
    }
}

/// Configuration representing a routing weight parameter from the backend.
struct WeightConfig: Codable, Identifiable, Hashable {
    var id: String { key }
    
    let key: String
    let name: String
    let description: String
    let webIcon: String
    let iosIcon: String
    let min: Double
    let max: Double
    let step: Double
    let `default`: Double

    enum CodingKeys: String, CodingKey {
        case key, name, description, min, max, step, `default`
        case webIcon = "web_icon"
        case iosIcon = "ios_icon"
    }
}

/// Configuration representing a preset route from the backend.
struct PresetConfig: Codable, Identifiable, Hashable {
    var id: String { name }

    let name: String
    let desc: String
    let start: [Double]
    let end: [Double]
    let waypoints: [RouteWaypoint]
    let routeType: String?
    var region: String? = nil

    enum CodingKeys: String, CodingKey {
        case name, desc, start, end, waypoints, region
        case routeType = "route_type"
    }

    var startCoordinate: CLLocationCoordinate2D {
        guard start.count >= 2 else { return CLLocationCoordinate2D() }
        return CLLocationCoordinate2D(latitude: start[0], longitude: start[1])
    }

    var endCoordinate: CLLocationCoordinate2D {
        guard end.count >= 2 else { return CLLocationCoordinate2D() }
        return CLLocationCoordinate2D(latitude: end[0], longitude: end[1])
    }

    var waypointCoordinates: [CLLocationCoordinate2D] {
        waypoints.map(\.coordinate)
    }
}

struct RoutingRegionCapabilities: Codable, Hashable {
    let playgrounds: Bool
    let officialRoutes: Bool

    enum CodingKeys: String, CodingKey {
        case playgrounds
        case officialRoutes = "official_routes"
    }

    init(playgrounds: Bool, officialRoutes: Bool) {
        self.playgrounds = playgrounds
        self.officialRoutes = officialRoutes
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        playgrounds = try container.decodeIfPresent(Bool.self, forKey: .playgrounds) ?? false
        officialRoutes = try container.decodeIfPresent(Bool.self, forKey: .officialRoutes) ?? true
    }
}

struct RoutingRegion: Codable, Identifiable, Hashable {
    let id: String
    let name: String
    let bbox: [Double]
    let center: [Double]
    let defaultZoom: Int
    let capabilities: RoutingRegionCapabilities
    let displayOrder: Int?

    enum CodingKeys: String, CodingKey {
        case id, name, bbox, center, capabilities
        case defaultZoom = "default_zoom"
        case displayOrder = "display_order"
    }

    init(
        id: String,
        name: String,
        bbox: [Double],
        center: [Double],
        defaultZoom: Int,
        capabilities: RoutingRegionCapabilities,
        displayOrder: Int? = nil
    ) {
        self.id = id
        self.name = name
        self.bbox = bbox
        self.center = center
        self.defaultZoom = defaultZoom
        self.capabilities = capabilities
        self.displayOrder = displayOrder
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decodeIfPresent(String.self, forKey: .id) ?? ""
        name = try container.decode(String.self, forKey: .name)
        bbox = try container.decode([Double].self, forKey: .bbox)
        center = try container.decodeIfPresent([Double].self, forKey: .center)
            ?? Self.center(of: bbox)
        defaultZoom = try container.decodeIfPresent(Int.self, forKey: .defaultZoom) ?? 13
        capabilities = try container.decodeIfPresent(RoutingRegionCapabilities.self, forKey: .capabilities)
            ?? RoutingRegionCapabilities(playgrounds: false, officialRoutes: true)
        displayOrder = try container.decodeIfPresent(Int.self, forKey: .displayOrder)
    }

    private static func center(of bbox: [Double]) -> [Double] {
        guard bbox.count == 4 else { return [] }
        return [(bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2]
    }

    func contains(_ coordinate: CLLocationCoordinate2D) -> Bool {
        guard bbox.count == 4 else { return false }
        return coordinate.latitude >= bbox[0] && coordinate.latitude <= bbox[2]
            && coordinate.longitude >= bbox[1] && coordinate.longitude <= bbox[3]
    }
}

/// Dynamic bootstrapper configuration payload.
struct BackendConfig: Codable {
    let presets: [PresetConfig]
    let weights: [WeightConfig]
    let regions: [String: RoutingRegion]
    let defaultRegion: String
    let unifiedRouting: Bool
    let graphId: String?
    let serviceBbox: [Double]?

    enum CodingKeys: String, CodingKey {
        case presets, weights, regions
        case defaultRegion = "default_region"
        case unifiedRouting = "unified_routing"
        case graphId = "graph_id"
        case serviceBbox = "service_bbox"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        presets = try container.decode([PresetConfig].self, forKey: .presets)
        weights = try container.decode([WeightConfig].self, forKey: .weights)

        let decodedRegions = try container.decode([String: RoutingRegion].self, forKey: .regions)
        regions = Dictionary(uniqueKeysWithValues: decodedRegions.map { regionKey, region in
            let regionId = region.id.isEmpty ? regionKey : region.id
            let capabilities = region.id.isEmpty && regionId == "boulder"
                ? RoutingRegionCapabilities(playgrounds: true, officialRoutes: true)
                : region.capabilities
            let normalizedRegion = RoutingRegion(
                id: regionId,
                name: region.name,
                bbox: region.bbox,
                center: region.center,
                defaultZoom: region.defaultZoom,
                capabilities: capabilities,
                displayOrder: region.displayOrder
            )
            return (regionKey, normalizedRegion)
        })
        defaultRegion = try container.decodeIfPresent(String.self, forKey: .defaultRegion)
            ?? (regions["boulder"] != nil ? "boulder" : regions.keys.sorted().first ?? "")
        unifiedRouting = try container.decodeIfPresent(Bool.self, forKey: .unifiedRouting) ?? false
        graphId = try container.decodeIfPresent(String.self, forKey: .graphId)
        serviceBbox = try container.decodeIfPresent([Double].self, forKey: .serviceBbox)
    }
}

/// Search result returned by `/api/autocomplete`.
struct PlaceSuggestion: Codable, Identifiable, Hashable {
    let id: String
    let name: String
    let type: String
    let lat: Double
    let lng: Double
    let source: String?
    let city: String?
    let subtitle: String?

    var coordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: lat, longitude: lng)
    }

    var formattedSubtitle: String {
        if let subtitle, !subtitle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return subtitle
        }
        let formattedType = type
            .replacingOccurrences(of: "_", with: " ")
            .split(separator: " ")
            .map { $0.prefix(1).uppercased() + $0.dropFirst() }
            .joined(separator: " ")
        let typeLabel = formattedType.isEmpty ? "Place" : formattedType
        if let city, !city.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return "\(typeLabel) · \(city)"
        }
        return typeLabel
    }
}

/// User-managed routing weights and offsets profile.
struct RouteTuningProfile: Codable, Identifiable, Hashable {
    let id: String
    let localId: String?
    let serverId: String?
    let name: String
    let weights: [String: Double]
    let offsets: [String: Double]
    let isDefault: Bool
    let userId: String?
    let synced: Bool?

    enum CodingKeys: String, CodingKey {
        case id
        case localId = "local_id"
        case serverId = "server_id"
        case name
        case weights
        case offsets
        case isDefault = "is_default"
        case userId = "user"
        case synced
    }
}

/// Authenticated home location setting stored as lat/lng coordinates.
struct HomeLocation: Codable, Identifiable, Hashable {
    let id: String?
    let lat: Double
    let lng: Double
    let created: String?
    let updated: String?

    var coordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: lat, longitude: lng)
    }
}

struct HomeLocationResponse: Codable {
    let home: HomeLocation?
}

struct HomeLocationRequest: Codable {
    let lat: Double
    let lng: Double
}

/// Authenticated map layer preferences.
struct MapLayerSettings: Codable, Identifiable, Hashable {
    let id: String?
    let showOfficialBikeRoutes: Bool
    let created: String?
    let updated: String?

    enum CodingKeys: String, CodingKey {
        case id
        case showOfficialBikeRoutes = "show_official_bike_routes"
        case created
        case updated
    }
}

struct MapLayerSettingsResponse: Codable {
    let mapLayers: MapLayerSettings?

    enum CodingKeys: String, CodingKey {
        case mapLayers = "map_layers"
    }
}

struct MapLayerSettingsRequest: Codable {
    let showOfficialBikeRoutes: Bool

    enum CodingKeys: String, CodingKey {
        case showOfficialBikeRoutes = "show_official_bike_routes"
    }
}

/// Represents a completed route in the navigation history log.
struct PastRoute: Codable, Identifiable, Hashable {
    let id: String
    var region: String? = nil
    let displayName: String?
    let notes: String?
    let startPointName: String
    let endPointName: String
    let startNearName: String?
    let endNearName: String?
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let totalLengthMeters: Double
    let totalEstimatedTimeSeconds: Double
    let status: String
    let startedAt: String
    let endedAt: String?
    let endedLat: Double?
    let endedLon: Double?
    let actualDistanceMeters: Double?
    let actualDurationSeconds: Double?
    let averageSpeed: Double?
    var displayDistanceMeters: Double? = nil
    var displayDurationSeconds: Double? = nil
    var displayAverageSpeed: Double? = nil
    let deviceType: String?
    let weights: [String: Double]?

    enum CodingKeys: String, CodingKey {
        case id
        case displayName = "display_name"
        case notes
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case startNearName = "start_near_name"
        case endNearName = "end_near_name"
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case totalLengthMeters = "total_length_meters"
        case totalEstimatedTimeSeconds = "total_estimated_time_seconds"
        case status
        case startedAt = "started_at"
        case endedAt = "ended_at"
        case endedLat = "ended_lat"
        case endedLon = "ended_lon"
        case actualDistanceMeters = "actual_distance_meters"
        case actualDurationSeconds = "actual_duration_seconds"
        case averageSpeed = "average_speed"
        case displayDistanceMeters = "display_distance_meters"
        case displayDurationSeconds = "display_duration_seconds"
        case displayAverageSpeed = "display_average_speed"
        case deviceType = "device_type"
        case weights
    }

    // Compatibility Computed Properties for existing Views
    var name: String {
        if let displayName, !displayName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return displayName
        }
        let destination = endPointName.trimmingCharacters(in: .whitespacesAndNewlines)
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "MMMM d"
        return "Ride to \(destination.isEmpty ? "Destination" : destination) on \(formatter.string(from: date))"
    }
    
    var date: Date {
        Self.parseRouteDate(startedAt) ?? Date.distantPast
    }

    var endDate: Date? {
        guard let endedAt else { return nil }
        return Self.parseRouteDate(endedAt)
    }

    var displayedDistanceMeters: Double {
        actualDistanceMeters ?? 0
    }

    var displayedDurationSeconds: Double {
        actualDurationSeconds ?? 0
    }

    var displayedAverageSpeedMetersPerSecond: Double? {
        if let averageSpeed {
            return averageSpeed
        }
        let duration = displayedDurationSeconds
        guard duration > 0 else { return 0 }
        return displayedDistanceMeters / duration
    }

    private static func parseRouteDate(_ value: String) -> Date? {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = formatter.date(from: value) {
            return d
        }

        let internetFormatter = ISO8601DateFormatter()
        if let d = internetFormatter.date(from: value) {
            return d
        }

        let fallbackFormatter = DateFormatter()
        fallbackFormatter.locale = Locale(identifier: "en_US_POSIX")
        fallbackFormatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss.SSSZ"
        if let d = fallbackFormatter.date(from: value) {
            return d
        }

        fallbackFormatter.dateFormat = "yyyy-MM-dd HH:mm:ss.SSSZ"
        if let d = fallbackFormatter.date(from: value) {
            return d
        }

        let cleaned = value.replacingOccurrences(of: " ", with: "T")
        if cleaned.count >= 19 {
            return internetFormatter.date(from: String(cleaned.prefix(19)) + "Z")
        }
        return nil
    }
    
    var distanceMiles: Double {
        displayedDistanceMeters / 1609.34
    }
    
    var durationSeconds: Int {
        Int(displayedDurationSeconds.rounded())
    }
}

// MARK: - Telemetry Models

struct GeoJSONGeometry: Codable {
    let type: String
    let coordinates: [[[Double]]]
}

struct GeoJSONFeature: Codable {
    let type: String
    let geometry: GeoJSONGeometry
    let properties: [String: String]
}

struct GeoJSONFeatureCollection: Codable {
    let type: String
    let features: [GeoJSONFeature]
}

struct NavigationStartRequest: Codable {
    let region: String
    let displayName: String?
    let notes: String?
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let startPointName: String
    let endPointName: String
    let startNearName: String?
    let endNearName: String?
    let routeGeojson: GeoJSONFeatureCollection
    let totalLengthMeters: Double
    let totalEstimatedTimeSeconds: Double
    let deviceType: String
    let weights: [String: Double]
    let waypoints: [RouteWaypoint]?

    init(
        region: String,
        displayName: String?,
        notes: String?,
        startLat: Double,
        startLon: Double,
        endLat: Double,
        endLon: Double,
        startPointName: String,
        endPointName: String,
        startNearName: String?,
        endNearName: String?,
        routeGeojson: GeoJSONFeatureCollection,
        totalLengthMeters: Double,
        totalEstimatedTimeSeconds: Double,
        deviceType: String,
        weights: [String: Double],
        waypoints: [RouteWaypoint]? = nil
    ) {
        self.region = region
        self.displayName = displayName
        self.notes = notes
        self.startLat = startLat
        self.startLon = startLon
        self.endLat = endLat
        self.endLon = endLon
        self.startPointName = startPointName
        self.endPointName = endPointName
        self.startNearName = startNearName
        self.endNearName = endNearName
        self.routeGeojson = routeGeojson
        self.totalLengthMeters = totalLengthMeters
        self.totalEstimatedTimeSeconds = totalEstimatedTimeSeconds
        self.deviceType = deviceType
        self.weights = weights
        self.waypoints = waypoints
    }

    enum CodingKeys: String, CodingKey {
        case region
        case displayName = "display_name"
        case notes
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case startNearName = "start_near_name"
        case endNearName = "end_near_name"
        case routeGeojson = "route_geojson"
        case totalLengthMeters = "total_length_meters"
        case totalEstimatedTimeSeconds = "total_estimated_time_seconds"
        case deviceType = "device_type"
        case weights
        case waypoints
    }
}

struct NavigationStartResponse: Codable {
    let status: String
    let routeId: String
    let startedAt: String

    enum CodingKeys: String, CodingKey {
        case status
        case routeId = "route_id"
        case startedAt = "started_at"
    }
}

struct NavigationTickRequest: Codable {
    let lat: Double
    let lon: Double
    let speed: Double
    let direction: Double
    let accuracy: Double
    let altitude: Double
    let timestamp: String
    let batteryLevel: Double?

    enum CodingKeys: String, CodingKey {
        case lat, lon, speed, direction, accuracy, altitude, timestamp
        case batteryLevel = "battery_level"
    }
}

struct NavigationEndRequest: Codable {
    let status: String
    let endedLat: Double?
    let endedLon: Double?
    let endedAt: String
    let ticks: [NavigationTickRequest]

    enum CodingKeys: String, CodingKey {
        case status
        case endedLat = "ended_lat"
        case endedLon = "ended_lon"
        case endedAt = "ended_at"
        case ticks
    }
}

struct NavigationTick: Codable, Identifiable, Hashable {
    var id: String { "\(timestamp)-\(lat)-\(lon)" }
    
    let lat: Double
    let lon: Double
    let speed: Double?
    let direction: Double?
    let accuracy: Double?
    let altitude: Double?
    let timestamp: String
    let batteryLevel: Double?

    enum CodingKeys: String, CodingKey {
        case lat, lon, speed, direction, accuracy, altitude, timestamp
        case batteryLevel = "battery_level"
    }
    
    var clCoordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: lat, longitude: lon)
    }
}

struct DetailedRouteResponse: Codable {
    let id: String
    let displayName: String?
    let notes: String?
    let startPointName: String
    let endPointName: String
    let startNearName: String?
    let endNearName: String?
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let totalLengthMeters: Double
    let totalEstimatedTimeSeconds: Double
    let status: String
    let startedAt: String
    let endedAt: String?
    let endedLat: Double?
    let endedLon: Double?
    let actualDistanceMeters: Double?
    let actualDurationSeconds: Double?
    let averageSpeed: Double?
    var displayDistanceMeters: Double? = nil
    var displayDurationSeconds: Double? = nil
    var displayAverageSpeed: Double? = nil
    let deviceType: String?
    let weights: [String: Double]?
    let routeGeojson: GeoJSONFeatureCollection?
    let ticks: [NavigationTick]

    enum CodingKeys: String, CodingKey {
        case id
        case displayName = "display_name"
        case notes
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case startNearName = "start_near_name"
        case endNearName = "end_near_name"
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case totalLengthMeters = "total_length_meters"
        case totalEstimatedTimeSeconds = "total_estimated_time_seconds"
        case status
        case startedAt = "started_at"
        case endedAt = "ended_at"
        case endedLat = "ended_lat"
        case endedLon = "ended_lon"
        case actualDistanceMeters = "actual_distance_meters"
        case actualDurationSeconds = "actual_duration_seconds"
        case averageSpeed = "average_speed"
        case displayDistanceMeters = "display_distance_meters"
        case displayDurationSeconds = "display_duration_seconds"
        case displayAverageSpeed = "display_average_speed"
        case deviceType = "device_type"
        case weights
        case routeGeojson = "route_geojson"
        case ticks
    }
    
    var plannedRouteCoordinates: [[CLLocationCoordinate2D]] {
        guard let geojson = routeGeojson else { return [] }
        return geojson.features.compactMap { feature -> [CLLocationCoordinate2D]? in
            guard !feature.geometry.coordinates.isEmpty else { return nil }
            let coords = feature.geometry.coordinates[0]
            return coords.map { pair in
                if abs(pair[0]) <= 90, abs(pair[1]) > 90 {
                    return CLLocationCoordinate2D(latitude: pair[0], longitude: pair[1])
                }
                return CLLocationCoordinate2D(latitude: pair[1], longitude: pair[0])
            }
        }
    }

    var plannedRouteCoordinatePaths: [[CLLocationCoordinate2D]] {
        mergeRoutePaths(plannedRouteCoordinates)
    }

    /// The recorded GPS trace, ordered chronologically and stripped of invalid points.
    /// History maps should prefer this over `routeGeojson`, which is the original plan.
    var actualRouteCoordinatePath: [CLLocationCoordinate2D] {
        let coordinates = ticks
            .filter {
                $0.lat.isFinite && $0.lon.isFinite &&
                (-90.0...90.0).contains($0.lat) &&
                (-180.0...180.0).contains($0.lon)
            }
            .sorted { $0.timestamp < $1.timestamp }
            .map(\.clCoordinate)

        if coordinates.count < 2 {
            return coordinates
        }
        return mergeRoutePaths([coordinates]).first ?? []
    }
}

private func mergeRoutePaths(_ paths: [[CLLocationCoordinate2D]]) -> [[CLLocationCoordinate2D]] {
    // Join adjacent segments at their shared endpoints first
    let merged = paths.reduce(into: [[CLLocationCoordinate2D]]()) { mergedPaths, path in
        guard path.count >= 2 else { return }
        guard !mergedPaths.isEmpty else { mergedPaths.append(path); return }
        if mergedPaths[mergedPaths.count - 1].last?.isSameRoutePoint(as: path[0]) == true {
            mergedPaths[mergedPaths.count - 1].append(contentsOf: path.dropFirst())
        } else {
            mergedPaths.append(path)
        }
    }
    // Remove points within ~1 m of each other to prevent MapKit stroke triangulation failures
    return merged.compactMap { path in
        let deduped = path.reduce(into: [CLLocationCoordinate2D]()) { result, coord in
            guard let last = result.last else { result.append(coord); return }
            if abs(last.latitude - coord.latitude) > 0.00001 || abs(last.longitude - coord.longitude) > 0.00001 {
                result.append(coord)
            }
        }
        return deduped.count >= 2 ? deduped : nil
    }
}

private extension CLLocationCoordinate2D {
    func isSameRoutePoint(as other: CLLocationCoordinate2D) -> Bool {
        abs(latitude - other.latitude) < 0.0000001 && abs(longitude - other.longitude) < 0.0000001
    }
}

struct RouteHistoryUpdateRequest: Codable {
    let displayName: String?
    let notes: String?
    let startPointName: String?
    let endPointName: String?

    enum CodingKeys: String, CodingKey {
        case displayName = "display_name"
        case notes
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
    }
}

// MARK: - User Authentication Models

/// Response containing the PocketBase user auth token and user details.
struct AuthResponse: Codable {
    let token: String
    let record: UserRecord
}

/// Details of the authenticated user.
struct UserRecord: Codable {
    let id: String
    let email: String
    let householdLinked: Bool?

    enum CodingKeys: String, CodingKey {
        case id
        case email
        case householdLinked = "household_linked"
    }

    init(id: String, email: String, householdLinked: Bool? = nil) {
        self.id = id
        self.email = email
        self.householdLinked = householdLinked
    }
}

/// Detailed PocketBase response on validation failures or generic server errors.
struct PocketBaseError: Codable {
    let code: Int
    let message: String
    let data: [String: PocketBaseErrorDetail]?
}

struct PocketBaseErrorDetail: Codable {
    let code: String
    let message: String
}

// MARK: - Geocoding Models

struct ResolvedPlace: Codable, Equatable, Hashable {
    let id: String?
    let name: String
    let type: String?
    let lat: Double
    let lng: Double
    let distanceMeters: Double?

    enum CodingKeys: String, CodingKey {
        case id, name, type, lat, lng
        case distanceMeters = "distance_meters"
    }
}

struct NearestPlaceResponse: Codable, Equatable, Hashable {
    let place: ResolvedPlace?
    let displayName: String

    enum CodingKeys: String, CodingKey {
        case place
        case displayName = "display_name"
    }
}

// MARK: - Saved Routes Models

struct SavedRoute: Codable, Identifiable, Hashable {
    let id: String
    let localId: String?
    let serverId: String?
    let name: String
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let startPointName: String
    let endPointName: String
    let waypoints: [RouteWaypoint]
    let region: String
    let totalLengthMeters: Double?
    let notes: String
    let userId: String?
    let synced: Bool

    enum CodingKeys: String, CodingKey {
        case id
        case localId = "local_id"
        case serverId = "server_id"
        case name
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case waypoints
        case region
        case totalLengthMeters = "total_length_meters"
        case notes
        case userId = "user"
        case synced
    }

    init(
        id: String,
        localId: String? = nil,
        serverId: String? = nil,
        name: String,
        startLat: Double,
        startLon: Double,
        endLat: Double,
        endLon: Double,
        startPointName: String = "",
        endPointName: String = "",
        waypoints: [RouteWaypoint] = [],
        region: String = "",
        totalLengthMeters: Double? = nil,
        notes: String = "",
        userId: String? = nil,
        synced: Bool = true
    ) {
        self.id = id
        self.localId = localId
        self.serverId = serverId
        self.name = name
        self.startLat = startLat
        self.startLon = startLon
        self.endLat = endLat
        self.endLon = endLon
        self.startPointName = startPointName
        self.endPointName = endPointName
        self.waypoints = waypoints
        self.region = region
        self.totalLengthMeters = totalLengthMeters
        self.notes = notes
        self.userId = userId
        self.synced = synced
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        localId = try container.decodeIfPresent(String.self, forKey: .localId)
        serverId = try container.decodeIfPresent(String.self, forKey: .serverId) ?? id
        name = try container.decodeIfPresent(String.self, forKey: .name) ?? "Saved Route"
        startLat = try container.decode(Double.self, forKey: .startLat)
        startLon = try container.decode(Double.self, forKey: .startLon)
        endLat = try container.decode(Double.self, forKey: .endLat)
        endLon = try container.decode(Double.self, forKey: .endLon)
        startPointName = try container.decodeIfPresent(String.self, forKey: .startPointName) ?? ""
        endPointName = try container.decodeIfPresent(String.self, forKey: .endPointName) ?? ""
        waypoints = try container.decodeIfPresent([RouteWaypoint].self, forKey: .waypoints) ?? []
        region = try container.decodeIfPresent(String.self, forKey: .region) ?? ""
        totalLengthMeters = try container.decodeIfPresent(Double.self, forKey: .totalLengthMeters)
        notes = try container.decodeIfPresent(String.self, forKey: .notes) ?? ""
        userId = try container.decodeIfPresent(String.self, forKey: .userId)
        synced = try container.decodeIfPresent(Bool.self, forKey: .synced) ?? true
    }

    var startCoordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: startLat, longitude: startLon)
    }

    var endCoordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: endLat, longitude: endLon)
    }

    var waypointCoordinates: [CLLocationCoordinate2D] {
        waypoints.map(\.coordinate)
    }

    var formattedSubtitle: String {
        let startLabel = startPointName.isEmpty ? String(format: "%.4f, %.4f", startLat, startLon) : startPointName
        let endLabel = endPointName.isEmpty ? String(format: "%.4f, %.4f", endLat, endLon) : endPointName
        let endpoints = "\(startLabel) → \(endLabel)"
        if let meters = totalLengthMeters, meters > 0 {
            return String(format: "%@ · %.1f mi", endpoints, meters / 1609.34)
        }
        return endpoints
    }
}

struct SavedRouteUpsertPayload: Codable {
    let name: String
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let startPointName: String
    let endPointName: String
    let waypoints: [RouteWaypoint]
    let region: String
    let totalLengthMeters: Double?
    let notes: String

    enum CodingKeys: String, CodingKey {
        case name
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case waypoints
        case region
        case totalLengthMeters = "total_length_meters"
        case notes
    }
}

// MARK: - Public Shared Routes Models

struct SharedRouteCreatePayload: Codable {
    let name: String
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let startPointName: String
    let endPointName: String
    let waypoints: [RouteWaypoint]
    let region: String
    let weights: [String: Double]?
    let offsets: [String: Double]?
    let totalLengthMeters: Double?
    let elevationGainMeters: Double?

    enum CodingKeys: String, CodingKey {
        case name
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case waypoints
        case region
        case weights
        case offsets
        case totalLengthMeters = "total_length_meters"
        case elevationGainMeters = "elevation_gain_meters"
    }
}

struct SharedRouteResponse: Codable, Hashable {
    let shareToken: String
    let shareUrl: String
    let previewImageUrl: String?
    let name: String
    let startLat: Double
    let startLon: Double
    let endLat: Double
    let endLon: Double
    let startPointName: String
    let endPointName: String
    let waypoints: [RouteWaypoint]
    let region: String
    let weights: [String: Double]?
    let offsets: [String: Double]?
    let totalLengthMeters: Double?
    let elevationGainMeters: Double?

    enum CodingKeys: String, CodingKey {
        case shareToken = "share_token"
        case shareUrl = "share_url"
        case previewImageUrl = "preview_image_url"
        case name
        case startLat = "start_lat"
        case startLon = "start_lon"
        case endLat = "end_lat"
        case endLon = "end_lon"
        case startPointName = "start_point_name"
        case endPointName = "end_point_name"
        case waypoints
        case region
        case weights
        case offsets
        case totalLengthMeters = "total_length_meters"
        case elevationGainMeters = "elevation_gain_meters"
    }

    var startCoordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: startLat, longitude: startLon)
    }

    var endCoordinate: CLLocationCoordinate2D {
        CLLocationCoordinate2D(latitude: endLat, longitude: endLon)
    }

    var waypointCoordinates: [CLLocationCoordinate2D] {
        waypoints.map(\.coordinate)
    }
}
