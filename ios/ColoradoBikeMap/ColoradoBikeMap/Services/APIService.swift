import Foundation
import CoreLocation

/// Errors that can occur when calling the Colorado Bike Map routing API.
enum APIError: Error, LocalizedError {
    case invalidURL
    case unauthorized
    case notFound
    case serverError(String)
    case regionError(code: String, message: String)
    case decodingError(Error)
    case requestFailed(Error)

    var errorDescription: String? {
        switch self {
        case .invalidURL:
            return "The API URL is invalid."
        case .unauthorized:
            return "Your session has expired. Please sign in again."
        case .notFound:
            return "The requested resource was not found."
        case .serverError(let message):
            return "Server error: \(message)"
        case .regionError(_, let message):
            return message
        case .decodingError(let error):
            return "Failed to decode server response: \(error.localizedDescription)"
        case .requestFailed(let error):
            return "Network request failed: \(error.localizedDescription)"
        }
    }
}

private struct StructuredAPIErrorResponse: Decodable {
    struct Detail: Decodable {
        let code: String
        let message: String
    }
    let error: Detail
}

private struct OfficialLoopFeatureCollection: Decodable {
    let features: [OfficialLoopFeature]
}

private struct OfficialLoopFeature: Decodable {
    let geometry: OfficialLoopGeometry
}

private struct OfficialLoopGeometry: Decodable {
    let type: String
    let coordinates: [[[Double]]]
}

/// Service that manages connection to the Colorado Bike Map backend service.
class APIService {
    private var baseURLLabel: String = {
        #if targetEnvironment(simulator)
        // Simulator runs on the developer machine, so localhost works
        return "http://localhost:8081"
        #else
        // Physical device (use the production host domain) or production build
        return "https://bike.lockdev.com"
        #endif
    }()

    var analyticsSessionId: String {
        if let existing = UserDefaults.standard.string(forKey: "analytics_session_id") {
            return existing
        }
        let created = UUID().uuidString
        UserDefaults.standard.set(created, forKey: "analytics_session_id")
        return created
    }

    private func applyAnalyticsHeaders(_ request: inout URLRequest) {
        GuestCredentialStore.apply(to: &request)
        request.setValue("ios", forHTTPHeaderField: "X-Client-Source")
        request.setValue(analyticsSessionId, forHTTPHeaderField: "X-Client-Session-Id")
        request.setValue(UUID().uuidString, forHTTPHeaderField: "X-Client-Event-Id")
        AuthSessionStore.shared.applyAuthorization(to: &request)
    }

    /// Set a custom base URL (e.g. localhost for simulator testing)
    func setBaseURL(_ urlString: String) {
        self.baseURLLabel = urlString
    }

    /// Retrieve the current base URL
    func getBaseURL() -> String {
        return baseURLLabel
    }

    /// Normalize an HTTP ETag or tile-version header into a URL-safe cache-busting revision token.
    static func normalizeStyleRevision(_ raw: String?) -> String? {
        guard var value = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !value.isEmpty else {
            return nil
        }
        if value.hasPrefix("W/") || value.hasPrefix("w/") {
            value = String(value.dropFirst(2)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        value = value.trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
        let sanitized = String(value.unicodeScalars.filter { allowed.contains($0) })
        return sanitized.isEmpty ? nil : sanitized
    }

    /// Canonical MapLibre style URL for the requested map theme, optionally pinned to a live revision token.
    func mapStyleURL(for theme: MapTheme, revision: String? = nil) -> URL {
        let trimmed = baseURLLabel.hasSuffix("/") ? String(baseURLLabel.dropLast()) : baseURLLabel
        let baseString = "\(trimmed)/map-styles/\(theme.rawValue).json"
        if let token = Self.normalizeStyleRevision(revision),
           var components = URLComponents(string: baseString) {
            components.queryItems = [URLQueryItem(name: "v", value: token)]
            if let versionedURL = components.url {
                return versionedURL
            }
        }
        return URL(string: baseString)
            ?? URL(string: "https://bike.lockdev.com/map-styles/\(theme.rawValue).json")!
    }

    /// Lightweight HEAD probe for the live map style ETag / tile version so iOS automatically
    /// picks up newly deployed styles and PMTiles without manual cache clearing.
    func fetchMapStyleRevision(for theme: MapTheme) async -> String? {
        let url = mapStyleURL(for: theme)
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: 6.0)
        request.httpMethod = "HEAD"
        do {
            let (_, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse,
                  (200...299).contains(http.statusCode) else {
                return nil
            }
            if let etag = Self.normalizeStyleRevision(http.value(forHTTPHeaderField: "ETag")) {
                return etag
            }
            return Self.normalizeStyleRevision(http.value(forHTTPHeaderField: "X-Bike-Tile-Version"))
        } catch {
            return nil
        }
    }

    /// Fetch computed route based on start/end coordinates, waypoints and routing weights
    func fetchRoute(request: RouteRequest) async throws -> RouteResponse {
        guard let baseURL = URL(string: baseURLLabel),
              let routeURL = URL(string: "/api/route", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: routeURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyAnalyticsHeaders(&urlRequest)

        do {
            let encoder = JSONEncoder()
            urlRequest.httpBody = try encoder.encode(request)
        } catch {
            throw APIError.requestFailed(error)
        }

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            if let structured = try? JSONDecoder().decode(StructuredAPIErrorResponse.self, from: data) {
                throw APIError.regionError(code: structured.error.code, message: structured.error.message)
            }
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            let decoder = JSONDecoder()
            let routeResponse = try decoder.decode(RouteResponse.self, from: data)
            if let apiError = routeResponse.error {
                throw APIError.serverError(apiError)
            }
            return routeResponse
        } catch let apiError as APIError {
            throw apiError
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Fetch an official Boulder loop GeoJSON and convert it into the app's route response shape.
    func fetchOfficialLoopRoute(routeType: String) async throws -> RouteResponse {
        guard routeType == "b180" || routeType == "b360",
              let baseURL = URL(string: baseURLLabel),
              let routeURL = URL(string: "/official_\(routeType).json", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: routeURL)
        urlRequest.httpMethod = "GET"

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            let geojson = try JSONDecoder().decode(OfficialLoopFeatureCollection.self, from: data)
            return makeOfficialLoopRouteResponse(from: geojson, routeType: routeType)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    private func makeOfficialLoopRouteResponse(from geojson: OfficialLoopFeatureCollection, routeType: String) -> RouteResponse {
        let name = routeType == "b180" ? "Boulder Loops B-180" : "Boulder Loops B-360"
        var segments: [RouteSegment] = []
        var totalLength = 0.0

        for feature in geojson.features {
            let lines: [[[Double]]]
            if feature.geometry.type == "MultiLineString" {
                lines = feature.geometry.coordinates
            } else if feature.geometry.type == "LineString" {
                lines = [feature.geometry.coordinates.flatMap { $0 }]
            } else {
                lines = []
            }

            for line in lines {
                guard line.count >= 2 else { continue }
                for index in 0..<(line.count - 1) {
                    let from = line[index]
                    let to = line[index + 1]
                    guard from.count >= 2, to.count >= 2 else { continue }

                    let fromLocation = CLLocation(latitude: from[1], longitude: from[0])
                    let toLocation = CLLocation(latitude: to[1], longitude: to[0])
                    let length = fromLocation.distance(from: toLocation)
                    totalLength += length

                    segments.append(RouteSegment(
                        coords: [[from[1], from[0]], [to[1], to[0]]],
                        type: "separated_path",
                        name: name,
                        length: length,
                        multiplier: 1.0,
                        bikestress: "None",
                        offstreetType: "official_loop",
                        bicyclesAllowed: "Yes",
                        ebikeAllowed: "Yes"
                    ))
                }
            }
        }

        return RouteResponse(region: "boulder", segments: segments, totalLengthMeters: totalLength, totalWeight: totalLength, error: nil)
    }

    /// Fetch controlled intersections and crossing signals for the active region.
    func fetchCrossings(region: String) async throws -> [CrossingSignal] {
        guard let baseURL = URL(string: baseURLLabel),
              let crossingsURL = URL(string: "/api/crossings?region=\(region)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: crossingsURL)
        urlRequest.httpMethod = "GET"

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }
        do {
            return try JSONDecoder().decode([CrossingSignal].self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Fetch the list of playgrounds with location data
    func fetchPlaygrounds(region: String) async throws -> [Playground] {
        guard let baseURL = URL(string: baseURLLabel),
              let playgroundsURL = URL(string: "/api/playgrounds?region=\(region)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: playgroundsURL)
        urlRequest.httpMethod = "GET"

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            let decoder = JSONDecoder()
            return try decoder.decode([Playground].self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Fetch place autocomplete suggestions for route planning.
    func fetchPlaceSuggestions(
        query: String,
        target: String? = nil,
        limit: Int = 8,
        near: CLLocationCoordinate2D? = nil,
        region: String? = nil
    ) async throws -> [PlaceSuggestion] {
        guard let baseURL = URL(string: baseURLLabel),
              let autocompleteURL = URL(string: "/api/autocomplete", relativeTo: baseURL)?.absoluteURL,
              var components = URLComponents(url: autocompleteURL, resolvingAgainstBaseURL: false) else {
            throw APIError.invalidURL
        }

        var queryItems = [
            URLQueryItem(name: "q", value: query),
            URLQueryItem(name: "limit", value: String(limit)),
            URLQueryItem(name: "source", value: "ios")
        ]
        if let target {
            queryItems.append(URLQueryItem(name: "target", value: target))
        }
        if let near {
            queryItems.append(URLQueryItem(name: "lat", value: String(format: "%.5f", near.latitude)))
            queryItems.append(URLQueryItem(name: "lng", value: String(format: "%.5f", near.longitude)))
        }
        if let region, !region.isEmpty {
            queryItems.append(URLQueryItem(name: "region", value: region))
        }
        components.queryItems = queryItems

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "GET"
        applyAnalyticsHeaders(&urlRequest)

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode([PlaceSuggestion].self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func sendPlaceSearchAnalytics(_ request: PlaceSearchAnalyticsRequest) async {
        guard let baseURL = URL(string: baseURLLabel),
              let analyticsURL = URL(string: "/api/analytics/place-search", relativeTo: baseURL) else {
            return
        }

        var urlRequest = URLRequest(url: analyticsURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyAnalyticsHeaders(&urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(request)
            _ = try await URLSession.shared.data(for: urlRequest)
        } catch {
            print("[Analytics] Failed to send place search event: \(error.localizedDescription)")
        }
    }

    func sendRouteAnalyticsEvent(_ request: RouteAnalyticsEventRequest) async {
        guard let baseURL = URL(string: baseURLLabel),
              let analyticsURL = URL(string: "/api/analytics/route-event", relativeTo: baseURL) else {
            return
        }

        var urlRequest = URLRequest(url: analyticsURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyAnalyticsHeaders(&urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(request)
            _ = try await URLSession.shared.data(for: urlRequest)
        } catch {
            print("[Analytics] Failed to send route event: \(error.localizedDescription)")
        }
    }

    /// Fetch the full dynamic app configurations (presets, sliders meta)
    func fetchConfig() async throws -> BackendConfig {
        guard let baseURL = URL(string: baseURLLabel),
              let configURL = URL(string: "/api/config", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: configURL)
        urlRequest.httpMethod = "GET"

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            let decoder = JSONDecoder()
            return try decoder.decode(BackendConfig.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Start logging a new navigation route telemetry session.
    func startNavigation(request: NavigationStartRequest) async throws -> String {
        guard let baseURL = URL(string: baseURLLabel),
              let startURL = URL(string: "/api/navigation/start", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: startURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyAnalyticsHeaders(&urlRequest)

        do {
            let encoder = JSONEncoder()
            urlRequest.httpBody = try encoder.encode(request)
        } catch {
            throw APIError.requestFailed(error)
        }

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            let startResponse = try JSONDecoder().decode(NavigationStartResponse.self, from: data)
            return startResponse.routeId
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Send a coordinates telemetry tick update to the backend.
    func sendLocationTick(routeId: String, request: NavigationTickRequest) async throws {
        guard let baseURL = URL(string: baseURLLabel),
              let tickURL = URL(string: "/api/navigation/\(routeId)/tick", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: tickURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        GuestCredentialStore.apply(to: &urlRequest)
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        do {
            let encoder = JSONEncoder()
            urlRequest.httpBody = try encoder.encode(request)
        } catch {
            throw APIError.requestFailed(error)
        }

        let response: URLResponse
        do {
            (_, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }
    }

    /// End route navigation and send final session exit metadata.
    func endNavigation(routeId: String, request: NavigationEndRequest) async throws {
        guard let baseURL = URL(string: baseURLLabel),
              let endURL = URL(string: "/api/navigation/\(routeId)/end", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: endURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyAnalyticsHeaders(&urlRequest)

        do {
            let encoder = JSONEncoder()
            urlRequest.httpBody = try encoder.encode(request)
        } catch {
            throw APIError.requestFailed(error)
        }

        let response: URLResponse
        do {
            (_, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }
    }

    /// Retrieve previous routes navigation history log from the server.
    func fetchHistory(routeIds: [String]? = nil) async throws -> [PastRoute] {
        guard let baseURL = URL(string: baseURLLabel),
              let historyBaseURL = URL(string: "/api/navigation/history", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }
        
        var components = URLComponents(url: historyBaseURL, resolvingAgainstBaseURL: true)
        if let routeIds = routeIds, !routeIds.isEmpty {
            components?.queryItems = [URLQueryItem(name: "route_ids", value: routeIds.joined(separator: ","))]
        }
        
        guard let historyURL = components?.url else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: historyURL)
        urlRequest.httpMethod = "GET"
        GuestCredentialStore.apply(to: &urlRequest)
        
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode([PastRoute].self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Retrieve authenticated route tuning profiles from the backend.
    func fetchRouteTuningProfiles() async throws -> [RouteTuningProfile] {
        guard let baseURL = URL(string: baseURLLabel),
              let profilesURL = URL(string: "/api/route-tuning-profiles", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: profilesURL)
        urlRequest.httpMethod = "GET"
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode([RouteTuningProfile].self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func createRouteTuningProfile(_ profile: RouteTuningProfile) async throws -> RouteTuningProfile {
        try await sendRouteTuningProfile(profile, method: "POST", profileId: nil)
    }

    func updateRouteTuningProfile(_ profile: RouteTuningProfile, serverId: String) async throws -> RouteTuningProfile {
        try await sendRouteTuningProfile(profile, method: "PATCH", profileId: serverId)
    }

    func deleteRouteTuningProfile(serverId: String) async throws {
        guard let baseURL = URL(string: baseURLLabel),
              let profileURL = URL(string: "/api/route-tuning-profiles/\(serverId)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: profileURL)
        urlRequest.httpMethod = "DELETE"
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (_, response): (Data, URLResponse)
        do {
            (_, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }
    }

    private func sendRouteTuningProfile(_ profile: RouteTuningProfile, method: String, profileId: String?) async throws -> RouteTuningProfile {
        let path = profileId.map { "/api/route-tuning-profiles/\($0)" } ?? "/api/route-tuning-profiles"
        guard let baseURL = URL(string: baseURLLabel),
              let profileURL = URL(string: path, relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: profileURL)
        urlRequest.httpMethod = method
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(profile)
        } catch {
            throw APIError.requestFailed(error)
        }

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(RouteTuningProfile.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func fetchSavedRoutes() async throws -> [SavedRoute] {
        guard let baseURL = URL(string: baseURLLabel),
              let url = URL(string: "/api/saved-routes", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "GET"
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode([SavedRoute].self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func createSavedRoute(_ payload: SavedRouteUpsertPayload) async throws -> SavedRoute {
        try await sendSavedRoute(payload, method: "POST", routeId: nil)
    }

    func updateSavedRoute(_ payload: SavedRouteUpsertPayload, serverId: String) async throws -> SavedRoute {
        try await sendSavedRoute(payload, method: "PATCH", routeId: serverId)
    }

    func deleteSavedRoute(serverId: String) async throws {
        guard let baseURL = URL(string: baseURLLabel),
              let url = URL(string: "/api/saved-routes/\(serverId)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "DELETE"
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (_, response): (Data, URLResponse)
        do {
            (_, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) || httpResponse.statusCode == 404 else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }
    }

    private func sendSavedRoute(_ payload: SavedRouteUpsertPayload, method: String, routeId: String?) async throws -> SavedRoute {
        let path = routeId.map { "/api/saved-routes/\($0)" } ?? "/api/saved-routes"
        guard let baseURL = URL(string: baseURLLabel),
              let url = URL(string: path, relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = method
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(payload)
        } catch {
            throw APIError.requestFailed(error)
        }

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard httpResponse.statusCode != 404 else { throw APIError.notFound }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(SavedRoute.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func createSharedRoute(_ payload: SharedRouteCreatePayload) async throws -> SharedRouteResponse {
        guard let baseURL = URL(string: baseURLLabel),
              let url = URL(string: "/api/shared-routes", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        applyAnalyticsHeaders(&urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(payload)
        } catch {
            throw APIError.requestFailed(error)
        }

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(SharedRouteResponse.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func fetchSharedRoute(token: String) async throws -> SharedRouteResponse {
        let encoded = token.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? token
        guard let baseURL = URL(string: baseURLLabel),
              let url = URL(string: "/api/shared-routes/\(encoded)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "GET"
        applyAnalyticsHeaders(&urlRequest)

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 404 else { throw APIError.notFound }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(SharedRouteResponse.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func fetchHomeLocation() async throws -> HomeLocation? {
        guard let baseURL = URL(string: baseURLLabel),
              let homeURL = URL(string: "/api/settings/home", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: homeURL)
        urlRequest.httpMethod = "GET"
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(HomeLocationResponse.self, from: data).home
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func saveHomeLocation(_ coordinate: CLLocationCoordinate2D) async throws -> HomeLocation? {
        guard let baseURL = URL(string: baseURLLabel),
              let homeURL = URL(string: "/api/settings/home", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: homeURL)
        urlRequest.httpMethod = "PUT"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(HomeLocationRequest(lat: coordinate.latitude, lng: coordinate.longitude))
        } catch {
            throw APIError.requestFailed(error)
        }

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(HomeLocationResponse.self, from: data).home
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func deleteHomeLocation() async throws {
        guard let baseURL = URL(string: baseURLLabel),
              let homeURL = URL(string: "/api/settings/home", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: homeURL)
        urlRequest.httpMethod = "DELETE"
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (_, response): (Data, URLResponse)
        do {
            (_, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }
    }

    func fetchMapLayerSettings() async throws -> MapLayerSettings? {
        guard let baseURL = URL(string: baseURLLabel),
              let settingsURL = URL(string: "/api/settings/map-layers", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: settingsURL)
        urlRequest.httpMethod = "GET"
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(MapLayerSettingsResponse.self, from: data).mapLayers
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func saveMapLayerSettings(showOfficialBikeRoutes: Bool) async throws -> MapLayerSettings? {
        guard let baseURL = URL(string: baseURLLabel),
              let settingsURL = URL(string: "/api/settings/map-layers", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: settingsURL)
        urlRequest.httpMethod = "PUT"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(MapLayerSettingsRequest(showOfficialBikeRoutes: showOfficialBikeRoutes))
        } catch {
            throw APIError.requestFailed(error)
        }

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(MapLayerSettingsResponse.self, from: data).mapLayers
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Retrieve full details of a specific route, including all GPS ticks.
    func fetchRouteDetails(routeId: String) async throws -> DetailedRouteResponse {
        guard let baseURL = URL(string: baseURLLabel),
              let detailURL = URL(string: "/api/navigation/\(routeId)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: detailURL)
        urlRequest.httpMethod = "GET"
        GuestCredentialStore.apply(to: &urlRequest)
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(DetailedRouteResponse.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func updateHistoryRoute(routeId: String, request: RouteHistoryUpdateRequest) async throws -> PastRoute {
        guard let baseURL = URL(string: baseURLLabel),
              let routeURL = URL(string: "/api/navigation/\(routeId)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: routeURL)
        urlRequest.httpMethod = "PATCH"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        GuestCredentialStore.apply(to: &urlRequest)
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        do {
            urlRequest.httpBody = try JSONEncoder().encode(request)
        } catch {
            throw APIError.requestFailed(error)
        }

        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else { throw APIError.unauthorized }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(PastRoute.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func deleteHistoryRoute(routeId: String) async throws {
        guard let baseURL = URL(string: baseURLLabel),
              let routeURL = URL(string: "/api/navigation/\(routeId)", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: routeURL)
        urlRequest.httpMethod = "DELETE"
        GuestCredentialStore.apply(to: &urlRequest)
        AuthSessionStore.shared.applyAuthorization(to: &urlRequest)

        let (_, response): (Data, URLResponse)
        do {
            (_, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }
    }

    /// Fetch the nearest recognizable landmark/place for a coordinate.
    func fetchNearestPlace(coordinate: CLLocationCoordinate2D) async throws -> NearestPlaceResponse {
        guard let baseURL = URL(string: baseURLLabel),
              let nearestURL = URL(string: "/api/nearest-place", relativeTo: baseURL)?.absoluteURL,
              var components = URLComponents(url: nearestURL, resolvingAgainstBaseURL: false) else {
            throw APIError.invalidURL
        }

        components.queryItems = [
            URLQueryItem(name: "lat", value: String(coordinate.latitude)),
            URLQueryItem(name: "lng", value: String(coordinate.longitude))
        ]

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "GET"
        applyAnalyticsHeaders(&urlRequest)

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response type")
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(NearestPlaceResponse.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    func householdAuthMethods() async throws -> HouseholdAuthMethods {
        guard let url = URL(string: baseURLLabel + "/pb/api/collections/users/auth-methods") else {
            throw APIError.invalidURL
        }
        let (data, response) = try await URLSession.shared.data(for: URLRequest(url: url, timeoutInterval: 30))
        guard let http = response as? HTTPURLResponse, http.statusCode == 200 else {
            throw APIError.serverError("LockDev sign-in is unavailable.")
        }
        return try JSONDecoder().decode(HouseholdAuthMethods.self, from: data)
    }

    @MainActor
    func signInWithHousehold() async throws -> AuthResponse {
        let methods = try await householdAuthMethods()
        guard let provider = methods.oauth2.providers.first(where: { $0.name == "oidc" }),
              let exchangeURL = URL(string: baseURLLabel + "/pb/api/collections/users/auth-with-oauth2") else {
            throw APIError.serverError("LockDev sign-in is unavailable.")
        }
        let state = try HouseholdOAuthRequest.randomToken()
        let verifier = try HouseholdOAuthRequest.randomToken()
        let url = try HouseholdOAuthRequest.authorizationURL(providerURL: provider.authURL, state: state, verifier: verifier)
        let callback = try await HouseholdOAuth.shared.authenticate(url: url)
        let code = try HouseholdOAuthRequest.authorizationCode(callback: callback, expectedState: state)
        var request = URLRequest(url: exchangeURL, timeoutInterval: 30)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        // Existing-profile linking is permitted only from its authenticated session.
        AuthSessionStore.shared.applyAuthorization(to: &request)
        request.httpBody = try JSONSerialization.data(withJSONObject: [
            "provider": "oidc", "code": code, "codeVerifier": verifier,
            "redirectURL": HouseholdOAuthRequest.redirectURI
        ])
        let (data, response) = try await URLSession.shared.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw APIError.serverError("Invalid response") }
        guard (200...299).contains(http.statusCode) else { throw parsePBError(data: data, httpResponse: http) }
        return try JSONDecoder().decode(AuthResponse.self, from: data)
    }

    /// Retained until real-client SSO and controlled profile linking pass.
    func signIn(email: String, password: String) async throws -> AuthResponse {
        guard let baseURL = URL(string: baseURLLabel),
              let authURL = URL(string: "/pb/api/collections/users/auth-with-password", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: authURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")

        let body: [String: String] = [
            "identity": email,
            "password": password
        ]

        do {
            urlRequest.httpBody = try JSONSerialization.data(withJSONObject: body)
        } catch {
            throw APIError.requestFailed(error)
        }

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response")
        }

        guard (200...299).contains(httpResponse.statusCode) else {
            throw parsePBError(data: data, httpResponse: httpResponse)
        }

        do {
            return try JSONDecoder().decode(AuthResponse.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Exchange a still-valid PocketBase token for a fresh token.
    func refreshAuthentication(token: String) async throws -> AuthResponse {
        guard let baseURL = URL(string: baseURLLabel),
              let refreshURL = URL(string: "/pb/api/collections/users/auth-refresh", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: refreshURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response")
        }
        guard httpResponse.statusCode != 401 else {
            throw APIError.unauthorized
        }
        guard (200...299).contains(httpResponse.statusCode) else {
            throw APIError.serverError("Invalid HTTP status code: \(httpResponse.statusCode)")
        }

        do {
            return try JSONDecoder().decode(AuthResponse.self, from: data)
        } catch {
            throw APIError.decodingError(error)
        }
    }

    /// Create a new user account in PocketBase
    func signUp(email: String, password: String) async throws {
        guard let baseURL = URL(string: baseURLLabel),
              let registerURL = URL(string: "/pb/api/collections/users/records", relativeTo: baseURL) else {
            throw APIError.invalidURL
        }

        var urlRequest = URLRequest(url: registerURL)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")

        let body: [String: Any] = [
            "email": email,
            "password": password,
            "passwordConfirm": password,
            "emailVisibility": true
        ]

        do {
            urlRequest.httpBody = try JSONSerialization.data(withJSONObject: body)
        } catch {
            throw APIError.requestFailed(error)
        }

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await URLSession.shared.data(for: urlRequest)
        } catch {
            throw APIError.requestFailed(error)
        }

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.serverError("Invalid response")
        }

        guard (200...299).contains(httpResponse.statusCode) else {
            throw parsePBError(data: data, httpResponse: httpResponse)
        }
    }

    private func parsePBError(data: Data, httpResponse: HTTPURLResponse) -> Error {
        if let pbError = try? JSONDecoder().decode(PocketBaseError.self, from: data) {
            var details = [String]()
            if let dataDict = pbError.data {
                for (key, detail) in dataDict {
                    details.append("\(key): \(detail.message)")
                }
            }
            let detailsStr = details.joined(separator: ", ")
            let msg = detailsStr.isEmpty ? pbError.message : "\(pbError.message) (\(detailsStr))"
            return APIError.serverError(msg)
        }
        return APIError.serverError("Server returned status \(httpResponse.statusCode)")
    }
}
