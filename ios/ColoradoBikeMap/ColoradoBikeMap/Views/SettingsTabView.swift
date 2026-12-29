import SwiftUI
import CoreLocation

struct SettingsTabView: View {
    @Bindable var viewModel: MapViewModel
    @State private var isAuthSheetPresented = false
    @State private var authInitialMode: AuthView.AuthMode = .signIn
    @State private var screen: SettingsScreen = .root
    @State private var editorProfile: RouteTuningProfile?
    @State private var draftName = "Custom Routing Profile"
    @State private var draftWeights: [String: Double] = [:]
    @State private var draftOffsets: [String: Double] = [:]
    @State private var deleteCandidate: RouteTuningProfile?
    @State private var showEditorDeleteConfirm = false
    @State private var householdSSOAvailable = false
    @State private var isLinkingHousehold = false
    @State private var householdLinkSuccessMessage: String? = nil
    @State private var householdLinkErrorMessage: String? = nil
    private let offlineMapManager = OfflineMapManager.shared

    private enum SettingsScreen {
        case root
        case account
        case weightsList
        case weightsEditor
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            ScrollView {
                VStack(spacing: 24) {
                    switch screen {
                    case .root:
                        rootContent
                    case .account:
                        accountContent
                    case .weightsList:
                        weightsListContent
                    case .weightsEditor:
                        weightsEditorContent
                    }
                }
                .padding(24)
            }
            .background(Color.forestDeep)
        }
        .background(Color.forestDeep)
        .ignoresSafeArea(edges: .top)
        .sheet(isPresented: $isAuthSheetPresented) {
            AuthView(viewModel: viewModel, initialMode: authInitialMode)
        }
        .task {
            if let methods = try? await APIService().householdAuthMethods() {
                householdSSOAvailable = methods.oauth2.providers.contains { $0.name == "oidc" }
            }
        }
        .alert("Delete Weight Setting?", isPresented: Binding(
            get: { deleteCandidate != nil },
            set: { if !$0 { deleteCandidate = nil } }
        )) {
            Button("Delete", role: .destructive) {
                if let profile = deleteCandidate {
                    Task { await delete(profile) }
                }
                deleteCandidate = nil
            }
            Button("Cancel", role: .cancel) {
                deleteCandidate = nil
            }
        } message: {
            Text("This cannot be undone.")
        }
        .alert("Delete Weight Setting?", isPresented: $showEditorDeleteConfirm) {
            Button("Delete", role: .destructive) {
                if let profile = editorProfile {
                    Task {
                        await delete(profile)
                        screen = .weightsList
                    }
                }
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("This cannot be undone.")
        }
    }

    private var header: some View {
        HStack {
            if screen != .root {
                Button(action: back) {
                    Image(systemName: "chevron.left")
                        .font(.system(size: 16, weight: .bold))
                        .foregroundColor(.primaryMint)
                        .frame(width: 34, height: 34)
                }
            }

            Text(headerTitle)
                .font(.system(size: 24, weight: .bold))
                .foregroundColor(.mintGlow)

            Spacer()

            if screen == .weightsList {
                Button(action: openNewEditor) {
                    Image(systemName: "plus")
                        .font(.system(size: 16, weight: .bold))
                        .foregroundColor(.forestDeep)
                        .frame(width: 34, height: 34)
                        .background(Color.primaryMint)
                        .cornerRadius(8)
                }
            }
        }
        .padding(.horizontal, 24)
        .padding(.top, 60)
        .padding(.bottom, 16)
        .background(Color.surfaceDim)
    }

    private var headerTitle: String {
        switch screen {
        case .root: return "Settings"
        case .account: return "Account Settings"
        case .weightsList: return "Manage Weights"
        case .weightsEditor: return editorProfile == nil ? "New Weight Setting" : "Edit Weight Setting"
        }
    }

    private var rootContent: some View {
        VStack(spacing: 24) {
            accountNavSection
            regionSection
            if viewModel.isUserLoggedIn {
                homeSection
            }
            weightsNavSection
            layersSection
            offlineMapsSection
        }
    }

    private var selectedRegionName: String {
        viewModel.routingRegions.first(where: { $0.id == viewModel.activeRegionId })?.name ?? "Select Region"
    }

    private var regionStatusCaption: String {
        switch viewModel.regionSelectionSource {
        case .autoRoute:
            return "Auto-selected from your active route (\(selectedRegionName)). Pick an area to jump the map."
        case .autoLocation:
            return "Auto-selected from your location (\(selectedRegionName)). Pick an area to jump the map."
        case .autoMap:
            return "Auto-selected from the map area (\(selectedRegionName)). Pick an area to jump the map."
        case .autoDefault:
            return "Automatically matches your location or active route. Pick an area to jump the map."
        case .manual:
            return "Jumped to \(selectedRegionName). Returns to Auto when you plan a route or locate yourself."
        }
    }

    private var regionSection: some View {
        settingsGroup(title: "ROUTING REGION") {
            VStack(alignment: .leading, spacing: 10) {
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
                            viewModel.setActiveRegion(region.id)
                        } label: {
                            if viewModel.hasManualRegionSelection && region.id == viewModel.activeRegionId {
                                Label(region.name, systemImage: "checkmark")
                            } else {
                                Text(region.name)
                            }
                        }
                    }
                } label: {
                    HStack(spacing: 12) {
                        Image(systemName: viewModel.regionSelectionSource == .autoLocation ? "location.fill" : "map.fill")
                            .foregroundColor(.primaryMint)
                            .frame(width: 24)

                        Text("Region")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(.onSurface)
                            .lineLimit(1)
                            .fixedSize(horizontal: true, vertical: false)

                        Spacer(minLength: 12)

                        HStack(spacing: 6) {
                            Text(selectedRegionName)
                                .font(.system(size: 14, weight: .semibold))
                                .foregroundColor(.primaryMint)
                                .lineLimit(1)
                                .truncationMode(.tail)
                                .minimumScaleFactor(0.85)

                            Image(systemName: "chevron.up.chevron.down")
                                .font(.system(size: 11, weight: .semibold))
                                .foregroundColor(.primaryMint)
                                .fixedSize()
                        }
                        .layoutPriority(1)
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 12)
                    .background(Color.surfaceElevated)
                    .cornerRadius(10)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Region")
                .accessibilityValue(selectedRegionName)

                Text(regionStatusCaption)
                    .font(.system(size: 12))
                    .foregroundColor(.onSurfaceVariant)
            }
            .padding(16)
        }
    }

    private var accountNavSection: some View {
        settingsGroup(title: "ACCOUNT") {
            Button(action: { screen = .account }) {
                HStack(spacing: 12) {
                    Image(systemName: "person.crop.circle")
                        .foregroundColor(.primaryMint)
                        .frame(width: 24)
                    VStack(alignment: .leading, spacing: 3) {
                        Text("Account")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(.onSurface)
                        Text(accountSummaryText)
                            .font(.system(size: 12))
                            .foregroundColor(.onSurfaceVariant)
                    }
                    Spacer()
                    Image(systemName: "chevron.right")
                        .font(.system(size: 13, weight: .bold))
                        .foregroundColor(.onSurfaceVariant)
                }
                .padding(16)
            }
        }
    }

    private var accountContent: some View {
        VStack(spacing: 24) {
            settingsGroup(title: "STATUS") {
                VStack(alignment: .leading, spacing: 14) {
                    HStack(spacing: 12) {
                        ZStack {
                            Circle()
                                .fill(Color.primaryMint.opacity(0.12))
                                .frame(width: 42, height: 42)
                            Image(systemName: viewModel.isUserLoggedIn ? "checkmark.seal.fill" : "person.crop.circle.badge.questionmark")
                                .foregroundColor(.primaryMint)
                        }

                        VStack(alignment: .leading, spacing: 4) {
                            Text(viewModel.isUserLoggedIn ? "Authenticated" : "Not Signed In")
                                .font(.system(size: 15, weight: .semibold))
                                .foregroundColor(.onSurface)
                            Text(accountSummaryText)
                                .font(.system(size: 12))
                                .foregroundColor(.onSurfaceVariant)
                        }

                        Spacer()
                    }

                    if !viewModel.isUserLoggedIn {
                        HStack(spacing: 8) {
                            Button(action: { presentAuth(.signIn) }) {
                                Label("Sign In", systemImage: "person.badge.key.fill")
                                    .font(.system(size: 13, weight: .bold))
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(.primaryMint)

                            if !householdSSOAvailable {
                            Button(action: { presentAuth(.signUp) }) {
                                Text("Sign Up")
                                    .font(.system(size: 13, weight: .bold))
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.bordered)
                            .tint(.primaryMint)
                            }
                        }
                    } else {
                        if householdSSOAvailable {
                            if viewModel.isHouseholdLinked {
                                HStack(spacing: 10) {
                                    Image(systemName: "checkmark.shield.fill")
                                        .font(.system(size: 16, weight: .semibold))
                                        .foregroundColor(.successTeal)
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text("LockDev Linked")
                                            .font(.system(size: 13, weight: .bold))
                                            .foregroundColor(.successTeal)
                                        Text(householdLinkSuccessMessage ?? "Your LockDev household sign-in is connected to this profile.")
                                            .font(.system(size: 12))
                                            .foregroundColor(.onSurfaceVariant)
                                    }
                                    Spacer()
                                }
                                .padding(12)
                                .background(Color.successTeal.opacity(0.1))
                                .cornerRadius(8)
                                .overlay(
                                    RoundedRectangle(cornerRadius: 8)
                                        .stroke(Color.successTeal.opacity(0.3), lineWidth: 1)
                                )
                            } else {
                                Button(action: linkHouseholdDirectly) {
                                    HStack(spacing: 8) {
                                        if isLinkingHousehold {
                                            ProgressView()
                                                .tint(.forestDeep)
                                        }
                                        Text(isLinkingHousehold ? "Linking LockDev..." : "Link LockDev to this profile")
                                            .font(.system(size: 13, weight: .bold))
                                    }
                                    .frame(maxWidth: .infinity)
                                    .padding(.vertical, 4)
                                }
                                .buttonStyle(.borderedProminent)
                                .tint(.primaryMint)
                                .disabled(isLinkingHousehold)
                            }
                        }

                        if let householdLinkErrorMessage {
                            HStack(spacing: 8) {
                                Image(systemName: "exclamationmark.triangle.fill")
                                    .foregroundColor(.errorRose)
                                Text(householdLinkErrorMessage)
                                    .font(.system(size: 12, weight: .semibold))
                                    .foregroundColor(.errorRose)
                                    .multilineTextAlignment(.leading)
                                Spacer()
                            }
                            .padding(10)
                            .background(Color.errorContainer.opacity(0.2))
                            .cornerRadius(8)
                            .overlay(
                                RoundedRectangle(cornerRadius: 8)
                                    .stroke(Color.errorRose.opacity(0.3), lineWidth: 1)
                            )
                        }

                        Button("Sign Out") {
                            householdLinkSuccessMessage = nil
                            householdLinkErrorMessage = nil
                            viewModel.signOut()
                        }
                        .font(.system(size: 13, weight: .bold))
                        .foregroundColor(.errorRose)
                        .padding(.horizontal, 16)
                        .padding(.vertical, 10)
                        .frame(maxWidth: .infinity)
                        .background(Color.errorRose.opacity(0.1))
                        .cornerRadius(8)
                    }
                }
                .padding(16)
            }

            if viewModel.isUserLoggedIn {
                settingsGroup(title: "CLOUD SYNC") {
                    HStack {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(cloudSyncStatusText)
                                .font(.system(size: 14, weight: .semibold))
                                .foregroundColor(.onSurface)
                            Text("Sync past routes and saved places with your account.")
                                .font(.system(size: 12))
                                .foregroundColor(.onSurfaceVariant)
                        }
                        Spacer()
                        Toggle("", isOn: Binding(
                            get: { viewModel.isCloudSyncEnabled },
                            set: { viewModel.isCloudSyncEnabled = $0 }
                        ))
                        .labelsHidden()
                        .tint(.primaryMint)
                    }
                    .padding(16)
                }
            }
        }
    }

    private var homeSection: some View {
        settingsGroup(title: "HOME") {
            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 12) {
                    ZStack {
                        Circle()
                            .fill(Color.primaryMint.opacity(0.12))
                            .frame(width: 40, height: 40)
                        Image(systemName: "house.fill")
                            .foregroundColor(.primaryMint)
                    }

                    VStack(alignment: .leading, spacing: 4) {
                        Text("Home Location")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(.onSurface)
                        Text(homeLocationStatusText)
                            .font(.system(size: 12))
                            .foregroundColor(.onSurfaceVariant)
                    }

                    Spacer()

                    Button(action: { Task { await viewModel.deleteHomeLocation() } }) {
                        Image(systemName: "trash")
                            .font(.system(size: 13, weight: .bold))
                            .frame(width: 38, height: 38)
                    }
                    .buttonStyle(.bordered)
                    .tint(.errorRose)
                    .disabled(viewModel.homeLocation == nil || viewModel.isSavingHomeLocation)
                }

                if let error = viewModel.homeLocationError {
                    Text(error)
                        .font(.system(size: 12))
                        .foregroundColor(.errorRose)
                }

                HStack(spacing: 8) {
                    Button(action: { viewModel.beginHomeLocationSelection() }) {
                        Label("Set Home Location", systemImage: "mappin.and.ellipse")
                            .font(.system(size: 13, weight: .bold))
                            .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(.primaryMint)
                    .disabled(viewModel.isSavingHomeLocation)
                }
            }
            .padding(16)
        }
    }

    private var weightsNavSection: some View {
        settingsGroup(title: "WEIGHTS") {
            Button(action: { screen = .weightsList }) {
                HStack(spacing: 12) {
                    Image(systemName: "slider.horizontal.3")
                        .foregroundColor(.primaryMint)
                        .frame(width: 24)
                    Text("Manage Weights")
                        .font(.system(size: 14, weight: .semibold))
                        .foregroundColor(.onSurface)
                    Spacer()
                    Image(systemName: "chevron.right")
                        .font(.system(size: 13, weight: .bold))
                        .foregroundColor(.onSurfaceVariant)
                }
                .padding(16)
            }
        }
    }

    private var layersSection: some View {
        settingsGroup(title: "MAP LAYERS") {
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    Image(systemName: viewModel.mapTheme.systemImageName)
                        .foregroundColor(.primaryMint)
                        .frame(width: 24)

                    VStack(alignment: .leading, spacing: 2) {
                        Text("Map Style")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(.onSurface)
                        Text("Dark OLED or high-contrast Daylight.")
                            .font(.system(size: 12))
                            .foregroundColor(.onSurfaceVariant)
                    }

                    Spacer()

                    Picker("Map Style", selection: Binding(
                        get: { viewModel.mapTheme },
                        set: { viewModel.setMapTheme($0) }
                    )) {
                        ForEach(MapTheme.allCases) { theme in
                            Text(theme.displayName).tag(theme)
                        }
                    }
                    .pickerStyle(.segmented)
                    .frame(width: 150)
                }
                .padding(16)

                Divider()
                    .background(Color.onSurfaceVariant.opacity(0.12))
                    .padding(.horizontal, 16)

                HStack(spacing: 12) {
                    Image(systemName: "bicycle")
                        .foregroundColor(.primaryMint)
                        .frame(width: 24)

                    VStack(alignment: .leading, spacing: 4) {
                        Text("Official Bike Routes")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(.onSurface)
                        Text("Show designated routes, bike lanes, and multi-use paths on the map.")
                            .font(.system(size: 12))
                            .foregroundColor(.onSurfaceVariant)
                    }

                    Spacer()

                    Toggle("Official Bike Routes", isOn: Binding(
                        get: { viewModel.showOfficialRoutesLayer },
                        set: { viewModel.setOfficialRoutesLayerEnabled($0) }
                    ))
                    .labelsHidden()
                    .tint(.primaryMint)
                }
                .padding(16)

                if viewModel.showOfficialRoutesLayer {
                    Divider()
                        .background(Color.onSurfaceVariant.opacity(0.12))
                        .padding(.horizontal, 16)

                    bikeDesignationsLegend
                        .padding(16)
                }
            }
        }
    }

    private var bikeDesignationsLegend: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("BIKE DESIGNATIONS")
                    .font(.system(size: 11, weight: .bold))
                    .tracking(0.8)
                    .foregroundColor(.onSurfaceVariant)
                Spacer()
                Text(viewModel.mapTheme.displayName)
                    .font(.system(size: 11, weight: .medium))
                    .foregroundColor(.onSurfaceVariant.opacity(0.8))
            }

            VStack(alignment: .leading, spacing: 8) {
                ForEach(BikeRouteDesignation.allCases) { designation in
                    HStack(spacing: 10) {
                        bikeRouteLegendSwatch(designation, theme: viewModel.mapTheme)
                        Text(designation.title)
                            .font(.system(size: 12))
                            .foregroundColor(.onSurfaceVariant)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func bikeRouteLegendSwatch(_ designation: BikeRouteDesignation, theme: MapTheme) -> some View {
        let color = designation.color(for: theme)
        let isDaylight = theme == .daylight

        ZStack {
            if isDaylight {
                RoundedRectangle(cornerRadius: 4)
                    .fill(Color(hex: "#f2f3f5"))
                    .overlay(
                        RoundedRectangle(cornerRadius: 4)
                            .stroke(Color.black.opacity(0.14), lineWidth: 0.75)
                    )
            }

            switch designation.swatchStyle {
            case .spineGlow, .loopGlow:
                RoundedRectangle(cornerRadius: 2.5)
                    .fill(color)
                    .frame(width: 24, height: 5)
                    .shadow(color: color.opacity(isDaylight ? 0.35 : 0.55), radius: 3, x: 0, y: 0)
            case .solid(let height):
                RoundedRectangle(cornerRadius: 1.5)
                    .fill(color)
                    .frame(width: 24, height: height)
                    .opacity(designation == .bikeLane ? 0.86 : 1.0)
            case .protectedBarrier:
                let barrierColor = Color(hex: designation.barrierHexColor(for: theme) ?? "#f8fafc")
                VStack(spacing: 1) {
                    Path { path in
                        path.move(to: CGPoint(x: 0, y: 0.75))
                        path.addLine(to: CGPoint(x: 24, y: 0.75))
                    }
                    .stroke(
                        barrierColor.opacity(isDaylight ? 0.92 : 0.85),
                        style: StrokeStyle(lineWidth: 1.5, dash: [3.5, 2.5])
                    )
                    .frame(width: 24, height: 1.5)

                    RoundedRectangle(cornerRadius: 1.5)
                        .fill(color)
                        .frame(width: 24, height: 3.5)
                }
            case .dashed(let dash, let gap, let height, let opacity):
                Path { path in
                    path.move(to: CGPoint(x: 0, y: height / 2))
                    path.addLine(to: CGPoint(x: 24, y: height / 2))
                }
                .stroke(
                    color.opacity(opacity),
                    style: StrokeStyle(lineWidth: height, lineCap: .round, dash: [dash, gap])
                )
                .frame(width: 24, height: height)
            case .sharrowBand:
                let glyphColor = Color(hex: designation.glyphHexColor(for: theme) ?? "#d8b4fe")
                ZStack {
                    RoundedRectangle(cornerRadius: 2)
                        .fill(color.opacity(isDaylight ? 0.24 : 0.28))
                        .frame(width: 24, height: 9)
                    Text("»")
                        .font(.system(size: 10, weight: .bold))
                        .foregroundColor(glyphColor)
                        .offset(y: -0.5)
                }
            }
        }
        .frame(width: 30, height: 15)
    }

    private var offlineMapsSection: some View {
        settingsGroup(title: "OFFLINE MAPS") {
            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 12) {
                    ZStack {
                        Circle()
                            .fill(Color.primaryMint.opacity(0.12))
                            .frame(width: 40, height: 40)
                        Image(systemName: offlineMapManager.status == .downloaded ? "checkmark.icloud.fill" : "arrow.down.circle.fill")
                            .foregroundColor(.primaryMint)
                    }

                    VStack(alignment: .leading, spacing: 4) {
                        Text(OfflineMapManager.packName)
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundColor(.onSurface)
                        Text(offlinePackSubtitle)
                            .font(.system(size: 12))
                            .foregroundColor(.onSurfaceVariant)
                    }

                    Spacer()

                    if offlineMapManager.completedBytes > 0 {
                        Text(offlineMapManager.formattedStorageSize)
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundColor(.primaryMint)
                    }
                }

                if offlineMapManager.status == .downloading {
                    VStack(alignment: .leading, spacing: 6) {
                        ProgressView(value: offlineMapManager.progress, total: 1.0)
                            .tint(.primaryMint)
                        Text("Downloading \(Int((offlineMapManager.progress * 100).rounded()))% (\(offlineMapManager.completedResources)/\(max(offlineMapManager.expectedResources, 1)) resources)")
                            .font(.system(size: 11))
                            .foregroundColor(.onSurfaceVariant)
                    }
                }

                if case .error(let message) = offlineMapManager.status {
                    Text(message)
                        .font(.system(size: 12))
                        .foregroundColor(.errorRose)
                }

                HStack(spacing: 8) {
                    if offlineMapManager.status == .downloaded {
                        Button {
                            offlineMapManager.updatePack(
                                styleURL: viewModel.mapStyleURL,
                                theme: viewModel.mapTheme,
                                styleRevision: viewModel.mapStyleRevision
                            )
                        } label: {
                            Label("Update", systemImage: "arrow.clockwise")
                                .font(.system(size: 13, weight: .bold))
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(.primaryMint)

                        Button(role: .destructive) {
                            offlineMapManager.deletePack()
                        } label: {
                            Label("Delete", systemImage: "trash")
                                .font(.system(size: 13, weight: .bold))
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.bordered)
                        .tint(.errorRose)
                    } else if offlineMapManager.status == .downloading {
                        Button(role: .destructive) {
                            offlineMapManager.deletePack()
                        } label: {
                            Label("Cancel", systemImage: "xmark.circle")
                                .font(.system(size: 13, weight: .bold))
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.bordered)
                        .tint(.errorRose)
                    } else {
                        Button {
                            offlineMapManager.downloadPack(
                                styleURL: viewModel.mapStyleURL,
                                theme: viewModel.mapTheme,
                                styleRevision: viewModel.mapStyleRevision
                            )
                        } label: {
                            Label("Download (\(viewModel.mapTheme.displayName))", systemImage: "arrow.down.to.line")
                                .font(.system(size: 13, weight: .bold))
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(.primaryMint)
                    }
                }

                Button {
                    Task {
                        await viewModel.refreshMapStyleRevisionIfNeeded(forceReload: true)
                    }
                } label: {
                    HStack(spacing: 6) {
                        if viewModel.isRefreshingMapCache {
                            ProgressView()
                                .controlSize(.small)
                        } else {
                            Image(systemName: "arrow.triangle.2.circlepath")
                        }
                        Text(viewModel.isRefreshingMapCache ? "Refreshing Map Styles..." : "Refresh Map Styles & Cache")
                            .font(.system(size: 12, weight: .semibold))
                    }
                    .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .tint(.onSurfaceVariant)
                .disabled(viewModel.isRefreshingMapCache)
            }
            .padding(16)
        }
        .onAppear {
            offlineMapManager.refreshPackState()
        }
    }

    private var offlinePackSubtitle: String {
        switch offlineMapManager.status {
        case .downloaded:
            let themeLabel = offlineMapManager.downloadedThemeId.flatMap(MapTheme.init(rawValue:))?.displayName ?? viewModel.mapTheme.displayName
            if offlineMapManager.hasUpdateAvailable(liveStyleRevision: viewModel.mapStyleRevision) {
                return "New map styles or bike tiles available (\(themeLabel)) — tap Update."
            }
            return "Ready offline (\(themeLabel), z8–z14)."
        case .downloading:
            return "Saving vector tiles for Boulder & Broomfield (z8–z14)..."
        case .notDownloaded:
            return "Boulder, Broomfield & Front Range vector tiles (z8–z14, ~10–15 MB)."
        case .error:
            return "Download incomplete. Tap Download to retry."
        }
    }

    private var weightsListContent: some View {
        VStack(alignment: .leading, spacing: 12) {
            if viewModel.routeTuningProfiles.isEmpty {
                Text("No custom weight settings yet.")
                    .font(.system(size: 13))
                    .foregroundColor(.onSurfaceVariant)
                    .frame(maxWidth: .infinity)
                    .padding(18)
                    .background(Color.surfaceDim)
                    .cornerRadius(12)
            } else {
                ForEach(viewModel.routeTuningProfiles) { profile in
                    HStack(spacing: 8) {
                        Button(action: { openEditor(profile) }) {
                            HStack {
                                VStack(alignment: .leading, spacing: 4) {
                                    Text("\(profile.isDefault ? "★ " : "")\(profile.name)")
                                        .font(.system(size: 15, weight: .semibold))
                                        .foregroundColor(.onSurface)
                                    Text(profile.synced == true ? "Synced" : "Local changes")
                                        .font(.system(size: 12))
                                        .foregroundColor(.onSurfaceVariant)
                                }
                                Spacer()
                                Image(systemName: "chevron.right")
                                    .foregroundColor(.onSurfaceVariant)
                            }
                            .padding(16)
                            .background(Color.surfaceDim)
                            .cornerRadius(12)
                        }

                        Button(action: { deleteCandidate = profile }) {
                            Image(systemName: "trash")
                                .foregroundColor(.errorRose)
                                .frame(width: 42, height: 52)
                                .background(Color.surfaceDim)
                                .cornerRadius(12)
                        }
                    }
                }
            }
        }
    }

    private var weightsEditorContent: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("NAME")
                .font(.system(size: 11, weight: .bold))
                .foregroundColor(.onSurfaceVariant)
                .tracking(1)
                .padding(.horizontal, 4)

            TextField("Weight setting name", text: $draftName)
                .textFieldStyle(.roundedBorder)

            WeightSlidersView(
                weights: $draftWeights,
                metadata: viewModel.weightsMetadata,
                isLocked: false,
                onReset: { draftWeights = viewModel.defaultRouteWeights() }
            )
            .padding(16)
            .background(Color.surfaceDim)
            .cornerRadius(12)

            HStack(spacing: 8) {
                Button("Cancel") {
                    screen = .weightsList
                }
                .buttonStyle(.bordered)
                .frame(maxWidth: .infinity)

                Button("Save") {
                    Task { await saveEditor() }
                }
                .buttonStyle(.borderedProminent)
                .tint(.primaryMint)
                .frame(maxWidth: .infinity)

                if editorProfile != nil {
                    Button(action: { showEditorDeleteConfirm = true }) {
                        Image(systemName: "trash")
                            .frame(width: 42)
                    }
                    .buttonStyle(.bordered)
                    .tint(.errorRose)
                }
            }
        }
    }

    private func settingsGroup<Content: View>(title: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(title)
                .font(.system(size: 11, weight: .bold))
                .foregroundColor(.onSurfaceVariant)
                .tracking(1)
                .padding(.horizontal, 4)

            content()
                .background(Color.surfaceDim)
                .cornerRadius(12)
                .overlay(
                    RoundedRectangle(cornerRadius: 12)
                        .stroke(Color.onSurfaceVariant.opacity(0.05), lineWidth: 1)
                )
        }
    }

    private func back() {
        switch screen {
        case .root:
            break
        case .account:
            screen = .root
        case .weightsList:
            screen = .root
        case .weightsEditor:
            screen = .weightsList
        }
    }

    private func openNewEditor() {
        editorProfile = nil
        draftName = "Custom Routing Profile"
        draftWeights = viewModel.defaultRouteWeights()
        draftOffsets = [:]
        screen = .weightsEditor
    }

    private func presentAuth(_ mode: AuthView.AuthMode) {
        authInitialMode = mode
        isAuthSheetPresented = true
    }

    private func linkHouseholdDirectly() {
        guard !isLinkingHousehold else { return }
        isLinkingHousehold = true
        householdLinkErrorMessage = nil
        householdLinkSuccessMessage = nil
        Task { @MainActor in
            defer { isLinkingHousehold = false }
            do {
                try await viewModel.signInWithHousehold()
                householdLinkSuccessMessage = "LockDev is now linked to this profile."
            } catch {
                householdLinkErrorMessage = error.localizedDescription
            }
        }
    }

    private func openEditor(_ profile: RouteTuningProfile) {
        editorProfile = profile
        draftName = profile.name
        draftWeights = profile.weights
        draftOffsets = profile.offsets
        screen = .weightsEditor
    }

    @MainActor
    private func saveEditor() async {
        if let profile = editorProfile {
            await viewModel.saveRouteTuningProfile(
                id: profile.localId ?? profile.id,
                name: draftName,
                weights: draftWeights,
                offsets: draftOffsets
            )
        } else {
            await viewModel.createRouteTuningProfile(
                name: draftName,
                weights: draftWeights,
                offsets: draftOffsets
            )
        }
        screen = .weightsList
    }

    @MainActor
    private func delete(_ profile: RouteTuningProfile) async {
        await viewModel.deleteRouteTuningProfile(id: profile.localId ?? profile.id)
    }

    private var homeLocationStatusText: String {
        guard let home = viewModel.homeLocation else {
            return "Home has not been set yet."
        }
        return String(format: "%.6f, %.6f", home.lat, home.lng)
    }

    private var accountSummaryText: String {
        if viewModel.isSessionExpired {
            return "Session expired. Sign in again to resume sync."
        }
        if viewModel.isUserLoggedIn {
            return viewModel.currentUserEmail ?? "Signed in"
        }
        return "Sign in or sign up to enable account sync."
    }

    private var cloudSyncStatusText: String {
        viewModel.isCloudSyncEnabled ? "Cloud Sync On" : "Cloud Sync Paused"
    }
}
