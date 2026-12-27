import SwiftUI
import SwiftData

@main
struct ColoradoBikeMapApp: App {
    init() {
        OfflineMapManager.configureNetworking()
    }

    var body: some Scene {
        WindowGroup {
            MainTabView()
        }
        .modelContainer(for: [LocalRoute.self, LocalNavigationTick.self, LocalRouteTuningProfile.self, LocalSavedRoute.self])
    }
}
