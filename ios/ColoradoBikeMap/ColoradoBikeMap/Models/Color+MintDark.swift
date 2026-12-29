import SwiftUI

extension Color {
    init(hex: String) {
        let hex = hex.trimmingCharacters(in: CharacterSet.alphanumerics.inverted)
        var int: UInt64 = 0
        Scanner(string: hex).scanHexInt64(&int)
        let a, r, g, b: UInt64
        switch hex.count {
        case 3: // RGB (12-bit)
            (a, r, g, b) = (255, (int >> 8) * 17, (int >> 4 & 0xF) * 17, (int & 0xF) * 17)
        case 6: // RGB (24-bit)
            (a, r, g, b) = (255, int >> 16, int >> 8 & 0xFF, int & 0xFF)
        case 8: // ARGB (32-bit)
            (a, r, g, b) = (int >> 24, int >> 16 & 0xFF, int >> 8 & 0xFF, int & 0xFF)
        default:
            (a, r, g, b) = (1, 1, 1, 0)
        }

        self.init(
            .sRGB,
            red: Double(r) / 255,
            green: Double(g) / 255,
            blue: Double(b) / 255,
            opacity: Double(a) / 255
        )
    }

    static let forestDeep = Color(hex: "#0A1F1F")
    static let surfaceDim = Color(hex: "#121414")
    static let surfaceElevated = Color(hex: "#1C2121")
    static let surfaceContainer = Color(hex: "#1E2020")
    static let onSurface = Color(hex: "#E2E2E2")
    static let onSurfaceVariant = Color(hex: "#BBCAC4")
    static let mintGlow = Color(hex: "#26FFD4")
    static let primaryMint = Color(hex: "#59DBBF")
    static let primaryContainer = Color(hex: "#00A98F")
    static let successTeal = Color(hex: "#00CCAA")
    static let errorRose = Color(hex: "#FF5C5C")
    static let errorContainer = Color(hex: "#93000A")
    static let onErrorContainer = Color(hex: "#FFDAD6")
}

/// Canonical official bike-route designations and Dark/Daylight palette matching
/// `backend/map_styles/{dark,daylight}.json` and the web Bike Designations legend.
enum BikeRouteDesignation: String, CaseIterable, Identifiable {
    case regionalSpine = "featured_spine"
    case officialLoop = "featured_loop"
    case multiUsePath = "paths"
    case protectedLane = "protected"
    case bikeLane = "lanes"
    case sidepath = "sidepath"
    case softTrail = "soft"
    case sharrow = "sharrow"
    case designatedStreet = "designated"
    case connector = "connectors"

    var id: String { rawValue }

    enum SwatchStyle {
        case spineGlow
        case loopGlow
        case solid(height: CGFloat)
        case protectedBarrier
        case dashed(dash: CGFloat, gap: CGFloat, height: CGFloat, opacity: Double)
        case sharrowBand
    }

    var title: String {
        switch self {
        case .regionalSpine: return "Regional Spine (US 36, Creeks, LoBo)"
        case .officialLoop: return "Official Loops (B-180 / B-360)"
        case .multiUsePath: return "Multi-Use Paved Path"
        case .protectedLane: return "Protected Bike Lane (Barrier + →)"
        case .bikeLane: return "On-Street Bike Lane (→)"
        case .sidepath: return "Roadside Sidepath / Detached Walk"
        case .softTrail: return "Soft / Gravel Trail"
        case .sharrow: return "Shared Lane (Sharrow »)"
        case .designatedStreet: return "Designated Bike Street"
        case .connector: return "Trail / Crosswalk Connector"
        }
    }

    var defaultFacilityLabel: String {
        switch self {
        case .regionalSpine: return "Regional Spine Trail"
        case .officialLoop: return "Official Bike Loop"
        case .multiUsePath: return "Multi-Use Paved Path"
        case .protectedLane: return "Protected Bike Lane"
        case .bikeLane: return "On-Street Bike Lane"
        case .sidepath: return "Roadside Sidepath"
        case .softTrail: return "Soft / Gravel Trail"
        case .sharrow: return "Shared Lane (Sharrow)"
        case .designatedStreet: return "Designated Bike Route"
        case .connector: return "Trail / Crosswalk Connector"
        }
    }

    /// Formats the inspected facility subtitle, preserving physical infrastructure
    /// alongside featured Regional Spine / Official Loop designations.
    func inspectionLabel(rawFacilityType: String?) -> String {
        let trimmed = rawFacilityType?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        switch self {
        case .regionalSpine:
            if trimmed.isEmpty || trimmed.localizedCaseInsensitiveContains("regional spine") {
                return defaultFacilityLabel
            }
            return "Regional Spine · \(trimmed)"
        case .officialLoop:
            if trimmed.isEmpty || trimmed.localizedCaseInsensitiveContains("loop") {
                return defaultFacilityLabel
            }
            return "Official Loop · \(trimmed)"
        case .sharrow:
            return defaultFacilityLabel
        default:
            return trimmed.isEmpty ? defaultFacilityLabel : trimmed
        }
    }

    var swatchStyle: SwatchStyle {
        switch self {
        case .regionalSpine: return .spineGlow
        case .officialLoop: return .loopGlow
        case .multiUsePath: return .solid(height: 4)
        case .protectedLane: return .protectedBarrier
        case .bikeLane: return .solid(height: 2.5)
        case .sidepath: return .dashed(dash: 6, gap: 4, height: 2.5, opacity: 0.75)
        case .softTrail: return .dashed(dash: 4, gap: 4, height: 2.5, opacity: 0.88)
        case .sharrow: return .sharrowBand
        case .designatedStreet: return .dashed(dash: 5, gap: 4, height: 2, opacity: 0.78)
        case .connector: return .dashed(dash: 2, gap: 3, height: 2, opacity: 0.78)
        }
    }

    func hexColor(for theme: MapTheme) -> String {
        switch (self, theme) {
        case (.regionalSpine, .dark): return "#22d3ee"
        case (.regionalSpine, .daylight): return "#0369a1"
        case (.officialLoop, .dark): return "#f59e0b"
        case (.officialLoop, .daylight): return "#d97706"
        case (.multiUsePath, .dark): return "#2dd4bf"
        case (.multiUsePath, .daylight): return "#0d9488"
        case (.protectedLane, .dark): return "#818cf8"
        case (.protectedLane, .daylight): return "#4f46e5"
        case (.bikeLane, .dark): return "#38bdf8"
        case (.bikeLane, .daylight): return "#0284c7"
        case (.sidepath, .dark): return "#7fa9a0"
        case (.sidepath, .daylight): return "#58938a"
        case (.softTrail, .dark): return "#e2b07e"
        case (.softTrail, .daylight): return "#b45309"
        case (.sharrow, .dark): return "#a78bfa"
        case (.sharrow, .daylight): return "#8b5cf6"
        case (.designatedStreet, .dark): return "#c084fc"
        case (.designatedStreet, .daylight): return "#7c3aed"
        case (.connector, .dark): return "#94a3b8"
        case (.connector, .daylight): return "#475569"
        }
    }

    func barrierHexColor(for theme: MapTheme) -> String? {
        guard self == .protectedLane else { return nil }
        return theme == .daylight ? "#0f172a" : "#f8fafc"
    }

    func glyphHexColor(for theme: MapTheme) -> String? {
        guard self == .sharrow else { return nil }
        return theme == .daylight ? "#6d28d9" : "#d8b4fe"
    }

    func color(for theme: MapTheme) -> Color {
        Color(hex: hexColor(for: theme))
    }

    static func resolve(
        routeCategory: String?,
        pathSubtype: String?,
        onroadSubtype: String?,
        featuredRoute: String?,
        featuredTier: String?
    ) -> BikeRouteDesignation? {
        let trimmedFeatured = featuredRoute?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !trimmedFeatured.isEmpty {
            let tier = featuredTier?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return tier == "loop" ? .officialLoop : .regionalSpine
        }

        let onroad = onroadSubtype?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if onroad == "sharrow" {
            return .sharrow
        }

        let raw = routeCategory?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
        let pathSub = pathSubtype?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
        switch raw {
        case "paths":
            if pathSub == "sidepath" { return .sidepath }
            if pathSub == "soft" { return .softTrail }
            return .multiUsePath
        case "sidepath": return .sidepath
        case "soft": return .softTrail
        case "protected": return .protectedLane
        case "lanes": return .bikeLane
        case "sharrow": return .sharrow
        case "designated": return .designatedStreet
        case "connectors", "connector": return .connector
        case "featured_spine": return .regionalSpine
        case "featured_loop": return .officialLoop
        default: return nil
        }
    }

    static func color(forInspectedCategory category: String, theme: MapTheme) -> Color {
        if let direct = BikeRouteDesignation(rawValue: category) {
            return direct.color(for: theme)
        }
        if let resolved = resolve(
            routeCategory: category,
            pathSubtype: nil,
            onroadSubtype: nil,
            featuredRoute: nil,
            featuredTier: nil
        ) {
            return resolved.color(for: theme)
        }
        return Color.primaryMint
    }
}
