import Foundation
import CoreLocation
import Observation
import MapLibre

enum MapTheme: String, CaseIterable, Identifiable {
    case dark
    case daylight

    var id: String { rawValue }

    var displayName: String {
        switch self {
        case .dark: return "Dark"
        case .daylight: return "Daylight"
        }
    }

    var systemImageName: String {
        switch self {
        case .dark: return "moon.fill"
        case .daylight: return "sun.max.fill"
        }
    }

    static let userDefaultsKey = "colorado_bike_map_theme"

    static var stored: MapTheme {
        if let raw = UserDefaults.standard.string(forKey: userDefaultsKey),
           let theme = MapTheme(rawValue: raw) {
            return theme
        }
        return .dark
    }
}

/// Manages MapLibre network configuration and the single one-tap "Front Range Bike Map" offline pack.
/// Self-hosted Colorado basemap + bike vector tiles on Cloudflare R2 allow larger regional offline packs
/// (<= 25,000 tiles, <= 250 MB, <= 4 parallel connections, unique User-Agent).
@MainActor
@Observable
final class OfflineMapManager {
    static let shared = OfflineMapManager()

    static let packName = "Front Range Bike Map"
    static let packContextKey = "front_range_bike_map_v1"
    static let coverageRevision = "front_range_2026_self_hosted_basemap_v1"

    // UNIFIED_SERVICE_BBOX = (39.52, -105.30, 40.105, -104.80)
    static let frontRangeServiceBbox: [Double] = [39.52, -105.30, 40.105, -104.80]
    static let frontRangeBounds = MLNCoordinateBounds(
        sw: CLLocationCoordinate2D(latitude: frontRangeServiceBbox[0], longitude: frontRangeServiceBbox[1]),
        ne: CLLocationCoordinate2D(latitude: frontRangeServiceBbox[2], longitude: frontRangeServiceBbox[3])
    )
    static let minZoom: Double = 8
    static let maxZoom: Double = 14

    // Self-hosted R2 basemap offline pack guardrails
    static let maxAllowedTiles: UInt64 = 25_000
    static let maxPackBytes: UInt64 = 250 * 1024 * 1024
    static let maxParallelConnections: Int = 4

    static var userAgent: String {
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "1.0"
        return "ColoradoBikeMap-iOS/\(version) (+https://bike.lockdev.com)"
    }

    private static var networkingConfigured = false

    /// Must be invoked once at app launch BEFORE any MLNMapView or MLNOfflineStorage usage.
    nonisolated static func configureNetworking() {
        let config = URLSessionConfiguration.default
        config.httpMaximumConnectionsPerHost = maxParallelConnections
        var headers = config.httpAdditionalHeaders ?? [:]
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "1.0"
        headers["User-Agent"] = "ColoradoBikeMap-iOS/\(version) (+https://bike.lockdev.com)"
        config.httpAdditionalHeaders = headers
        MLNNetworkConfiguration.sharedManager.sessionConfiguration = config
    }

    enum PackStatus: Equatable {
        case notDownloaded
        case downloading
        case downloaded
        case error(String)
    }

    var status: PackStatus = .notDownloaded
    var progress: Double = 0
    var completedResources: UInt64 = 0
    var expectedResources: UInt64 = 0
    var completedBytes: UInt64 = 0
    var downloadedThemeId: String? = nil
    var downloadedStyleRevision: String? = nil
    var downloadedCoverageRevision: String? = nil
    var lastUpdatedAt: Date? = nil

    private var activePack: MLNOfflinePack?
    private var observersRegistered = false

    private struct PackContext: Codable {
        let key: String
        let name: String
        let themeId: String
        let styleRevision: String?
        let coverageRevision: String?
        let createdAt: Date
    }

    private init() {
        MLNOfflineStorage.shared.setMaximumAllowedMapboxTiles(Self.maxAllowedTiles)
        registerObservers()
        refreshPackState()
    }

    var formattedStorageSize: String {
        guard completedBytes > 0 else { return "0 MB" }
        let formatter = ByteCountFormatter()
        formatter.allowedUnits = [.useMB, .useKB]
        formatter.countStyle = .file
        return formatter.string(fromByteCount: Int64(completedBytes))
    }

    func refreshPackState() {
        let packs = MLNOfflineStorage.shared.packs ?? []
        if let pack = packs.first(where: { decodeContext(from: $0.context)?.key == Self.packContextKey }) {
            activePack = pack
            if let ctx = decodeContext(from: pack.context) {
                downloadedThemeId = ctx.themeId
                downloadedStyleRevision = ctx.styleRevision
                downloadedCoverageRevision = ctx.coverageRevision
                lastUpdatedAt = ctx.createdAt
            }
            syncState(from: pack)
        } else {
            activePack = nil
            status = .notDownloaded
            progress = 0
            completedResources = 0
            expectedResources = 0
            completedBytes = 0
            downloadedThemeId = nil
            downloadedStyleRevision = nil
            downloadedCoverageRevision = nil
            lastUpdatedAt = nil
        }
    }

    static func needsUpdate(
        downloadedCoverageRevision: String?,
        downloadedStyleRevision: String?,
        liveStyleRevision: String?
    ) -> Bool {
        if downloadedCoverageRevision != Self.coverageRevision {
            return true
        }
        guard let live = APIService.normalizeStyleRevision(liveStyleRevision) else {
            return false
        }
        return downloadedStyleRevision != live
    }

    func hasUpdateAvailable(liveStyleRevision: String?) -> Bool {
        guard status == .downloaded else {
            return false
        }
        return Self.needsUpdate(
            downloadedCoverageRevision: downloadedCoverageRevision,
            downloadedStyleRevision: downloadedStyleRevision,
            liveStyleRevision: liveStyleRevision
        )
    }

    /// Marks MapLibre's ambient cache stale so the next map render revalidates style JSON and tiles
    /// without removing any downloaded offline pack.
    func invalidateAmbientCache() async {
        await withCheckedContinuation { continuation in
            MLNOfflineStorage.shared.invalidateAmbientCache { _ in
                continuation.resume()
            }
        }
    }

    /// Clears MapLibre's ambient cache (preserving any downloaded offline pack).
    func clearAmbientCache() async {
        await withCheckedContinuation { continuation in
            MLNOfflineStorage.shared.clearAmbientCache { _ in
                continuation.resume()
            }
        }
    }

    func downloadPack(styleURL: URL, theme: MapTheme, styleRevision: String? = nil) {
        if let existing = activePack {
            // Remove previous pack first, then re-download cleanly for the requested style/version
            MLNOfflineStorage.shared.removePack(existing) { [weak self] error in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if let error {
                        self.status = .error("Failed to replace existing pack: \(error.localizedDescription)")
                        return
                    }
                    self.activePack = nil
                    self.startFreshDownload(styleURL: styleURL, theme: theme, styleRevision: styleRevision)
                }
            }
        } else {
            startFreshDownload(styleURL: styleURL, theme: theme, styleRevision: styleRevision)
        }
    }

    func updatePack(styleURL: URL, theme: MapTheme, styleRevision: String? = nil) {
        downloadPack(styleURL: styleURL, theme: theme, styleRevision: styleRevision)
    }

    func deletePack() {
        guard let pack = activePack else {
            refreshPackState()
            return
        }
        pack.suspend()
        MLNOfflineStorage.shared.removePack(pack) { [weak self] error in
            Task { @MainActor [weak self] in
                guard let self else { return }
                if let error {
                    self.status = .error("Delete failed: \(error.localizedDescription)")
                    return
                }
                self.activePack = nil
                self.status = .notDownloaded
                self.progress = 0
                self.completedResources = 0
                self.expectedResources = 0
                self.completedBytes = 0
                self.downloadedThemeId = nil
                self.downloadedStyleRevision = nil
                self.downloadedCoverageRevision = nil
                self.lastUpdatedAt = nil
            }
        }
    }

    private func startFreshDownload(styleURL: URL, theme: MapTheme, styleRevision: String?) {
        MLNOfflineStorage.shared.setMaximumAllowedMapboxTiles(Self.maxAllowedTiles)

        let region = MLNTilePyramidOfflineRegion(
            styleURL: styleURL,
            bounds: Self.frontRangeBounds,
            fromZoomLevel: Self.minZoom,
            toZoomLevel: Self.maxZoom
        )

        let normalizedRev = APIService.normalizeStyleRevision(styleRevision)
        let context = PackContext(
            key: Self.packContextKey,
            name: Self.packName,
            themeId: theme.rawValue,
            styleRevision: normalizedRev,
            coverageRevision: Self.coverageRevision,
            createdAt: Date()
        )
        guard let contextData = try? JSONEncoder().encode(context) else {
            status = .error("Could not encode offline pack metadata.")
            return
        }

        status = .downloading
        progress = 0
        completedResources = 0
        expectedResources = 0
        completedBytes = 0
        downloadedThemeId = theme.rawValue
        downloadedStyleRevision = normalizedRev
        downloadedCoverageRevision = Self.coverageRevision
        lastUpdatedAt = context.createdAt

        MLNOfflineStorage.shared.addPack(for: region, withContext: contextData) { [weak self] pack, error in
            Task { @MainActor [weak self] in
                guard let self else { return }
                if let error {
                    self.status = .error(error.localizedDescription)
                    return
                }
                guard let pack else {
                    self.status = .error("Unable to initialize offline pack.")
                    return
                }
                self.activePack = pack
                pack.resume()
                self.syncState(from: pack)
            }
        }
    }

    private func registerObservers() {
        guard !observersRegistered else { return }
        observersRegistered = true

        NotificationCenter.default.addObserver(
            forName: NSNotification.Name.MLNOfflinePackProgressChanged,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            guard let pack = notification.object as? MLNOfflinePack else { return }
            Task { @MainActor [weak self] in
                guard let self else { return }
                guard self.decodeContext(from: pack.context)?.key == Self.packContextKey else { return }
                self.activePack = pack
                self.syncState(from: pack)
            }
        }

        NotificationCenter.default.addObserver(
            forName: NSNotification.Name.MLNOfflinePackError,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            guard let pack = notification.object as? MLNOfflinePack else { return }
            let err = notification.userInfo?[MLNOfflinePackUserInfoKey.error] as? NSError
            let message = err?.localizedDescription ?? "Offline download error."
            Task { @MainActor [weak self] in
                guard let self else { return }
                guard self.decodeContext(from: pack.context)?.key == Self.packContextKey else { return }
                self.status = .error(message)
            }
        }

        NotificationCenter.default.addObserver(
            forName: NSNotification.Name.MLNOfflinePackMaximumMapboxTilesReached,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            guard let pack = notification.object as? MLNOfflinePack else { return }
            Task { @MainActor [weak self] in
                guard let self else { return }
                guard self.decodeContext(from: pack.context)?.key == Self.packContextKey else { return }
                pack.suspend()
                self.status = .error("Tile limit (\(Self.maxAllowedTiles) tiles) reached.")
            }
        }
    }

    private func syncState(from pack: MLNOfflinePack) {
        let p = pack.progress
        completedResources = p.countOfResourcesCompleted
        expectedResources = p.countOfResourcesExpected
        completedBytes = p.countOfBytesCompleted

        if completedBytes > Self.maxPackBytes && pack.state == .active {
            pack.suspend()
            let limitMB = Self.maxPackBytes / (1024 * 1024)
            status = .error("Offline pack exceeded \(limitMB) MB size policy.")
            return
        }

        if p.countOfResourcesExpected > 0 {
            progress = min(1.0, Double(p.countOfResourcesCompleted) / Double(p.countOfResourcesExpected))
        } else {
            progress = 0
        }

        switch pack.state {
        case .complete:
            progress = 1.0
            status = .downloaded
        case .active:
            status = .downloading
        case .inactive:
            status = p.countOfResourcesExpected > 0 && p.countOfResourcesCompleted >= p.countOfResourcesExpected
                ? .downloaded
                : .notDownloaded
        case .invalid, .unknown:
            status = .notDownloaded
        @unknown default:
            status = .notDownloaded
        }
    }

    private func decodeContext(from data: Data) -> PackContext? {
        try? JSONDecoder().decode(PackContext.self, from: data)
    }
}
