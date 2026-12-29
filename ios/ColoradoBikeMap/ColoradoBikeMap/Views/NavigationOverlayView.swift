import SwiftUI
import CoreLocation

struct NavigationOverlayView: View {
    let maneuver: Maneuver?
    let distanceToNext: String
    let remainingDistance: String
    let eta: String
    let isMuted: Bool
    let isSimulating: Bool
    let nextStop: NextStopSummary?
    let remainingStopsCount: Int
    let isUpdatingStops: Bool
    let isPickingStopOnMap: Bool
    let showRecenterButton: Bool
    let onSkipNextStop: () -> Void
    let onOpenStopsSheet: () -> Void
    let onCancelMapStopPick: () -> Void
    let onRecenter: () -> Void
    let onMuteToggle: () -> Void
    let onExit: () -> Void

    var body: some View {
        VStack(spacing: 0) {
            if isPickingStopOnMap {
                mapStopPickingBanner
                    .padding(.top, 50)
            } else {
                // Top banner: Current maneuver directives
                topBannerView
                    .padding(.top, 50) // Adjust for status bar overlap
            }

            Spacer()

            if showRecenterButton {
                HStack {
                    recenterButton
                    Spacer()
                }
                .padding(.horizontal, 16)
                .padding(.bottom, 10)
                .transition(.opacity.combined(with: .scale(scale: 0.92, anchor: .bottomLeading)))
            }

            if let nextStop, !isPickingStopOnMap {
                nextStopPill(nextStop)
                    .padding(.horizontal, 16)
                    .padding(.bottom, 10)
            }

            // Bottom bar: Trip stats and controls
            bottomStatsBar
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .edgesIgnoringSafeArea(.all)
    }

    // MARK: - Subviews

    private var recenterButton: some View {
        Button(action: onRecenter) {
            HStack(spacing: 8) {
                Image(systemName: "location.north.fill")
                    .font(.system(size: 14, weight: .bold))
                    .foregroundColor(.primaryMint)

                Text("Re-center")
                    .font(.system(size: 15, weight: .bold))
                    .foregroundColor(.onSurface)
            }
            .padding(.horizontal, 16)
            .frame(height: 44)
            .background(Color.surfaceElevated.opacity(0.96))
            .clipShape(Capsule())
            .overlay(
                Capsule()
                    .stroke(Color.primaryMint.opacity(0.45), lineWidth: 1.2)
            )
            .shadow(color: Color.black.opacity(0.35), radius: 8, x: 0, y: 3)
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Re-center map on current location")
    }

    private var mapStopPickingBanner: some View {
        HStack(spacing: 12) {
            Image(systemName: "mappin.and.ellipse")
                .foregroundColor(.mintGlow)

            Text("Tap map to add next stop")
                .font(.system(size: 14, weight: .bold))
                .foregroundColor(.onSurface)

            Spacer()

            Button("Cancel") {
                onCancelMapStopPick()
            }
            .font(.system(size: 14, weight: .bold))
            .foregroundColor(.errorRose)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(24)
        .overlay(RoundedRectangle(cornerRadius: 24).stroke(Color.primaryMint.opacity(0.35), lineWidth: 1))
        .padding(.horizontal, 16)
    }

    private func nextStopPill(_ stop: NextStopSummary) -> some View {
        HStack(spacing: 10) {
            Text("\(stop.stopNumber)")
                .font(.system(size: 12, weight: .bold))
                .foregroundColor(.white)
                .frame(width: 24, height: 24)
                .background(Color(red: 0.96, green: 0.62, blue: 0.04))
                .clipShape(Circle())

            VStack(alignment: .leading, spacing: 2) {
                Text("Next: \(stop.name)")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundColor(.onSurface)
                    .lineLimit(1)
                Text("\(stop.distanceString) • \(stop.etaMinutes) min")
                    .font(.system(size: 11, weight: .medium))
                    .foregroundColor(.onSurfaceVariant)
            }

            Spacer()

            Button(action: onSkipNextStop) {
                HStack(spacing: 4) {
                    if isUpdatingStops {
                        ProgressView()
                            .scaleEffect(0.65)
                            .tint(.onSurface)
                    } else {
                        Image(systemName: "forward.end.fill")
                            .font(.system(size: 10))
                    }
                    Text("Skip")
                        .font(.system(size: 12, weight: .bold))
                }
                .foregroundColor(.onSurface)
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(Color.white.opacity(0.1))
                .clipShape(Capsule())
            }
            .disabled(isUpdatingStops)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .background(Color.surfaceElevated.opacity(0.95))
        .cornerRadius(14)
        .overlay(RoundedRectangle(cornerRadius: 14).stroke(Color(red: 0.96, green: 0.62, blue: 0.04).opacity(0.45), lineWidth: 1))
        .shadow(color: Color.black.opacity(0.3), radius: 6, x: 0, y: 2)
    }

    private var topBannerView: some View {
        let isStopBanner = maneuver?.isStopArrival == true
        let accentColor: Color = isStopBanner ? Color(red: 0.96, green: 0.62, blue: 0.04) : .primaryMint
        return VStack(spacing: 0) {
            HStack(spacing: 16) {
                // Maneuver symbol icon
                ZStack {
                    RoundedRectangle(cornerRadius: 8)
                        .fill(accentColor.opacity(0.15))
                        .frame(width: 52, height: 52)
                        .overlay(RoundedRectangle(cornerRadius: 8).stroke(accentColor.opacity(0.35), lineWidth: 1))
                    
                    Image(systemName: maneuver?.iconName ?? "location.fill")
                        .font(.title2)
                        .foregroundColor(accentColor)
                }

                VStack(alignment: .leading, spacing: 4) {
                    Text(maneuver?.instruction ?? "Preparing navigation...")
                        .font(.system(size: 18, weight: .bold))
                        .foregroundColor(.onSurface)
                        .lineLimit(2)
                    
                    if !distanceToNext.isEmpty {
                        Text("in \(distanceToNext)")
                            .font(.system(size: 14, weight: .medium))
                            .foregroundColor(accentColor)
                    }
                }
                Spacer()
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 16)
            
        }
        .background(Color.forestDeep)
        .cornerRadius(12)
        .overlay(
            RoundedRectangle(cornerRadius: 12)
                .stroke(accentColor.opacity(0.25), lineWidth: 1)
        )
        .padding(.horizontal, 16)
    }

    private var bottomStatsBar: some View {
        VStack(spacing: 12) {
            if isSimulating {
                HStack {
                    Image(systemName: "play.circle.fill")
                    Text("GPS Replay Simulation Active")
                }
                .foregroundColor(.secondary)
                .frame(maxWidth: .infinity)
                .padding(.vertical, 4)
                .background(Color.surfaceElevated.opacity(0.8))
            }

            HStack(spacing: 8) {
                // Trip ETA & Distance
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .firstTextBaseline, spacing: 4) {
                        Text(formatDuration(remainingDistance))
                            .font(.system(size: 24, weight: .bold))
                            .foregroundColor(.primaryMint)
                        Text("min")
                            .font(.system(size: 14, weight: .bold))
                            .foregroundColor(.primaryMint)
                    }
                    
                    HStack(spacing: 6) {
                        Text(remainingDistance)
                            .font(.system(size: 14))
                            .foregroundColor(.onSurfaceVariant)
                        Text("•")
                            .font(.caption2)
                            .foregroundColor(.onSurfaceVariant)
                        Text(eta)
                            .font(.system(size: 14))
                            .foregroundColor(.onSurfaceVariant)
                    }
                }
                
                Spacer()

                // Trip Stops / Add Stop button
                Button(action: onOpenStopsSheet) {
                    ZStack(alignment: .topTrailing) {
                        HStack(spacing: 5) {
                            Image(systemName: remainingStopsCount > 0 ? "list.bullet" : "plus.circle.fill")
                                .font(.system(size: 15, weight: .semibold))
                            Text(remainingStopsCount > 0 ? "Stops" : "Stop")
                                .font(.system(size: 13, weight: .bold))
                        }
                        .foregroundColor(.primaryMint)
                        .padding(.horizontal, 12)
                        .frame(height: 44)
                        .background(Color.primaryMint.opacity(0.14))
                        .clipShape(Capsule())
                        .overlay(Capsule().stroke(Color.primaryMint.opacity(0.35), lineWidth: 1))

                        if remainingStopsCount > 0 {
                            Text("\(remainingStopsCount)")
                                .font(.system(size: 10, weight: .bold))
                                .foregroundColor(.white)
                                .frame(width: 18, height: 18)
                                .background(Color(red: 0.96, green: 0.62, blue: 0.04))
                                .clipShape(Circle())
                                .offset(x: 4, y: -4)
                        }
                    }
                }
                .accessibilityLabel("Manage trip stops")
                
                // Mute/Unmute
                Button(action: onMuteToggle) {
                    ZStack {
                        Circle()
                            .fill(Color.white.opacity(0.08))
                            .frame(width: 44, height: 44)
                        
                        Image(systemName: isMuted ? "speaker.slash.fill" : "speaker.wave.3.fill")
                            .foregroundColor(.onSurface)
                            .font(.title3)
                    }
                }
                
                // Exit navigation button (End)
                Button(action: onExit) {
                    HStack(spacing: 6) {
                        Image(systemName: "xmark")
                            .font(.caption)
                        Text("End")
                            .font(.system(size: 16, weight: .bold))
                    }
                    .foregroundColor(.onErrorContainer)
                    .padding(.vertical, 12)
                    .padding(.horizontal, 18)
                    .background(Color.errorContainer)
                    .cornerRadius(28)
                    .overlay(
                        RoundedRectangle(cornerRadius: 28)
                            .stroke(Color.errorRose.opacity(0.3), lineWidth: 1)
                    )
                }
            }
            .padding(.horizontal, 16)
            .padding(.top, 14)
            .padding(.bottom, safeAreaBottomPadding)
        }
        .background(Color.surfaceContainer)
        .cornerRadius(16, corners: [.topLeft, .topRight])
        .shadow(color: Color.black.opacity(0.4), radius: 12, x: 0, y: -4)
    }
    
    // Help helper for duration estimation formatting from string
    private func formatDuration(_ text: String) -> String {
        let val = text
            .replacingOccurrences(of: " miles", with: "")
            .replacingOccurrences(of: " mile", with: "")
            .replacingOccurrences(of: " mi", with: "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if let d = Double(val) {
            return String(max(1, Int((d * 5).rounded())))
        }
        return "8"
    }

    private var safeAreaBottomPadding: CGFloat {
        if let windowScene = UIApplication.shared.connectedScenes.first as? UIWindowScene,
           let safeAreaInsets = windowScene.windows.first?.safeAreaInsets {
            return safeAreaInsets.bottom > 0 ? safeAreaInsets.bottom : 16
        }
        return 16
    }
}

/// Active navigation Trip Stops drawer/sheet (Google Maps parity: insert next stop, search, playgrounds, Home, pick on map, reorder, skip/remove).
struct NavigationStopsSheetView: View {
    var navigationManager: NavigationManager
    var viewModel: MapViewModel
    let currentLocation: CLLocation?
    let onPickOnMap: () -> Void
    let onDismiss: () -> Void

    @State private var searchQuery: String = ""
    @State private var searchResults: [PlaceSuggestion] = []
    @State private var searchCompleted: Bool = false
    @State private var searchTask: Task<Void, Never>? = nil
    @State private var showPlaygrounds: Bool = false

    private var canAddMore: Bool {
        navigationManager.remainingWaypoints.count < MapViewModel.maxWaypoints
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    // Add next stop search box
                    VStack(alignment: .leading, spacing: 10) {
                        HStack {
                            Text("Add Next Stop")
                                .font(.system(size: 13, weight: .bold))
                                .foregroundColor(.onSurfaceVariant)
                            Spacer()
                            Text("\(navigationManager.remainingWaypoints.count)/\(MapViewModel.maxWaypoints)")
                                .font(.system(size: 12, weight: .semibold))
                                .foregroundColor(canAddMore ? .primaryMint : .errorRose)
                        }

                        HStack(spacing: 8) {
                            Image(systemName: "magnifyingglass")
                                .foregroundColor(.primaryMint)
                                .font(.system(size: 14))
                            TextField("Search place to add as next stop...", text: $searchQuery)
                                .textFieldStyle(.plain)
                                .font(.system(size: 14))
                                .foregroundColor(.onSurface)
                                .disabled(!canAddMore || navigationManager.isUpdatingStops)
                                .onChange(of: searchQuery) { _, newVal in
                                    scheduleSearch(newVal)
                                }
                            if !searchQuery.isEmpty {
                                Button {
                                    searchQuery = ""
                                    searchResults = []
                                    searchCompleted = false
                                } label: {
                                    Image(systemName: "xmark.circle.fill")
                                        .foregroundColor(.onSurfaceVariant)
                                }
                                .buttonStyle(.plain)
                            }
                        }
                        .padding(.horizontal, 12)
                        .padding(.vertical, 10)
                        .background(Color.forestDeep.opacity(0.6))
                        .cornerRadius(10)
                        .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.onSurfaceVariant.opacity(0.2), lineWidth: 1))

                        // Quick chips: Playgrounds, Home, Pick on map
                        ScrollView(.horizontal, showsIndicators: false) {
                            HStack(spacing: 8) {
                                Button {
                                    withAnimation { showPlaygrounds.toggle() }
                                } label: {
                                    Label("Playgrounds", systemImage: "figure.play")
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundColor(showPlaygrounds ? .surfaceDim : .primaryMint)
                                        .padding(.horizontal, 12)
                                        .padding(.vertical, 7)
                                        .background(showPlaygrounds ? Color.primaryMint : Color.primaryMint.opacity(0.14))
                                        .clipShape(Capsule())
                                }
                                .disabled(!canAddMore || navigationManager.isUpdatingStops)

                                if let home = viewModel.homeLocation {
                                    Button {
                                        addStop(RouteWaypoint(coordinate: home.coordinate, name: "Home", kind: .stop))
                                    } label: {
                                        Label("Home", systemImage: "house.fill")
                                            .font(.system(size: 12, weight: .semibold))
                                            .foregroundColor(.primaryMint)
                                            .padding(.horizontal, 12)
                                            .padding(.vertical, 7)
                                            .background(Color.primaryMint.opacity(0.14))
                                            .clipShape(Capsule())
                                    }
                                    .disabled(!canAddMore || navigationManager.isUpdatingStops)
                                }

                                Button {
                                    onPickOnMap()
                                } label: {
                                    Label("Pick on map", systemImage: "mappin.and.ellipse")
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundColor(.onSurface)
                                        .padding(.horizontal, 12)
                                        .padding(.vertical, 7)
                                        .background(Color.white.opacity(0.1))
                                        .clipShape(Capsule())
                                }
                                .disabled(!canAddMore || navigationManager.isUpdatingStops)
                            }
                        }

                        // Search results dropdown
                        if !searchResults.isEmpty || searchCompleted {
                            VStack(spacing: 0) {
                                if searchResults.isEmpty {
                                    Text("No matching places found")
                                        .font(.system(size: 13))
                                        .foregroundColor(.onSurfaceVariant)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .padding(12)
                                } else {
                                    ForEach(searchResults) { suggestion in
                                        Button {
                                            addStop(RouteWaypoint(coordinate: suggestion.coordinate, name: suggestion.name, kind: .stop))
                                        } label: {
                                            HStack {
                                                VStack(alignment: .leading, spacing: 2) {
                                                    Text(suggestion.name)
                                                        .font(.system(size: 13, weight: .semibold))
                                                        .foregroundColor(.onSurface)
                                                    Text(suggestion.formattedSubtitle)
                                                        .font(.system(size: 11))
                                                        .foregroundColor(.onSurfaceVariant)
                                                        .lineLimit(1)
                                                }
                                                Spacer()
                                                Image(systemName: "plus.circle.fill")
                                                    .foregroundColor(.primaryMint)
                                            }
                                            .padding(.horizontal, 12)
                                            .padding(.vertical, 9)
                                        }
                                        .buttonStyle(.plain)
                                        if suggestion.id != searchResults.last?.id {
                                            Divider().background(Color.onSurfaceVariant.opacity(0.15))
                                        }
                                    }
                                }
                            }
                            .background(Color.forestDeep.opacity(0.85))
                            .cornerRadius(10)
                            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.primaryMint.opacity(0.2), lineWidth: 1))
                        } else if showPlaygrounds {
                            VStack(spacing: 0) {
                                if viewModel.playgroundsList.isEmpty {
                                    Text("No playgrounds available in this area")
                                        .font(.system(size: 13))
                                        .foregroundColor(.onSurfaceVariant)
                                        .padding(12)
                                } else {
                                    ForEach(viewModel.playgroundsList.prefix(12)) { pg in
                                        Button {
                                            addStop(RouteWaypoint(coordinate: pg.coordinate, name: pg.name, kind: .stop))
                                        } label: {
                                            HStack {
                                                VStack(alignment: .leading, spacing: 2) {
                                                    Text(pg.name)
                                                        .font(.system(size: 13, weight: .semibold))
                                                        .foregroundColor(.onSurface)
                                                    Text(pg.city.map { "Playground · \($0)" } ?? "Playground")
                                                        .font(.system(size: 11))
                                                        .foregroundColor(.onSurfaceVariant)
                                                }
                                                Spacer()
                                                Image(systemName: "plus.circle.fill")
                                                    .foregroundColor(.primaryMint)
                                            }
                                            .padding(.horizontal, 12)
                                            .padding(.vertical, 9)
                                        }
                                        .buttonStyle(.plain)
                                        Divider().background(Color.onSurfaceVariant.opacity(0.15))
                                    }
                                }
                            }
                            .background(Color.forestDeep.opacity(0.85))
                            .cornerRadius(10)
                            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.primaryMint.opacity(0.2), lineWidth: 1))
                        }
                    }

                    if let err = navigationManager.stopActionError {
                        Text(err)
                            .font(.system(size: 12, weight: .medium))
                            .foregroundColor(.errorRose)
                    }

                    // Upcoming stops & destination list
                    VStack(alignment: .leading, spacing: 10) {
                        HStack {
                            Text("Upcoming Stops")
                                .font(.system(size: 13, weight: .bold))
                                .foregroundColor(.onSurfaceVariant)
                            Spacer()
                            if navigationManager.isUpdatingStops {
                                ProgressView()
                                    .scaleEffect(0.75)
                                    .tint(.primaryMint)
                            }
                        }

                        if navigationManager.remainingViaCount > 0 {
                            Text("Reordering stops clears \(navigationManager.remainingViaCount) route shaping point\(navigationManager.remainingViaCount == 1 ? "" : "s").")
                                .font(.system(size: 11))
                                .foregroundColor(.onSurfaceVariant)
                        }

                        let items = navigationManager.remainingStopItems
                        ForEach(items) { item in
                            HStack(spacing: 10) {
                                if let num = item.stopNumber {
                                    Text("\(num)")
                                        .font(.system(size: 12, weight: .bold))
                                        .foregroundColor(.white)
                                        .frame(width: 24, height: 24)
                                        .background(Color(red: 0.96, green: 0.62, blue: 0.04))
                                        .clipShape(Circle())
                                } else {
                                    Image(systemName: "flag.fill")
                                        .font(.system(size: 12, weight: .bold))
                                        .foregroundColor(.white)
                                        .frame(width: 24, height: 24)
                                        .background(Color.errorRose)
                                        .clipShape(Circle())
                                }

                                VStack(alignment: .leading, spacing: 2) {
                                    Text(item.name)
                                        .font(.system(size: 14, weight: .semibold))
                                        .foregroundColor(.onSurface)
                                        .lineLimit(1)
                                    Text("\(item.distanceString) • \(item.etaMinutes) min" + (item.isDestination ? " • Final Destination" : ""))
                                        .font(.system(size: 11))
                                        .foregroundColor(.onSurfaceVariant)
                                }

                                Spacer()

                                // Reorder controls
                                if items.count > 1 {
                                    HStack(spacing: 4) {
                                        Button {
                                            reorder(from: item.visibleIndex, to: item.visibleIndex - 1)
                                        } label: {
                                            Image(systemName: "chevron.up")
                                                .font(.system(size: 12, weight: .bold))
                                                .foregroundColor(item.visibleIndex == 0 ? .onSurfaceVariant.opacity(0.3) : .onSurface)
                                                .frame(width: 28, height: 28)
                                                .background(Color.white.opacity(0.07))
                                                .clipShape(Circle())
                                        }
                                        .buttonStyle(.plain)
                                        .disabled(item.visibleIndex == 0 || navigationManager.isUpdatingStops)

                                        Button {
                                            reorder(from: item.visibleIndex, to: item.visibleIndex + 1)
                                        } label: {
                                            Image(systemName: "chevron.down")
                                                .font(.system(size: 12, weight: .bold))
                                                .foregroundColor(item.visibleIndex == items.count - 1 ? .onSurfaceVariant.opacity(0.3) : .onSurface)
                                                .frame(width: 28, height: 28)
                                                .background(Color.white.opacity(0.07))
                                                .clipShape(Circle())
                                        }
                                        .buttonStyle(.plain)
                                        .disabled(item.visibleIndex == items.count - 1 || navigationManager.isUpdatingStops)
                                    }
                                }

                                // Remove/skip stop button (only for intermediate stops)
                                if let remIdx = item.remainingWaypointIndex {
                                    Button {
                                        Task {
                                            _ = await navigationManager.removeRemainingWaypoint(at: remIdx, from: currentLocation)
                                        }
                                    } label: {
                                        Image(systemName: "xmark.circle.fill")
                                            .font(.system(size: 18))
                                            .foregroundColor(.errorRose)
                                    }
                                    .buttonStyle(.plain)
                                    .disabled(navigationManager.isUpdatingStops)
                                }
                            }
                            .padding(.horizontal, 12)
                            .padding(.vertical, 10)
                            .background(Color.surfaceElevated.opacity(0.9))
                            .cornerRadius(10)
                            .overlay(RoundedRectangle(cornerRadius: 10).stroke(Color.onSurfaceVariant.opacity(0.15), lineWidth: 1))
                        }
                    }
                }
                .padding(16)
            }
            .background(Color.surfaceDim.ignoresSafeArea())
            .navigationTitle("Trip Stops")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button("Done") { onDismiss() }
                        .foregroundColor(.primaryMint)
                }
            }
        }
    }

    private func scheduleSearch(_ query: String) {
        searchTask?.cancel()
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.count >= 2 else {
            searchResults = []
            searchCompleted = false
            return
        }
        searchTask = Task {
            try? await Task.sleep(nanoseconds: 250_000_000)
            guard !Task.isCancelled else { return }
            let results = await viewModel.searchPlacesForNavStop(query: trimmed, near: currentLocation?.coordinate)
            guard !Task.isCancelled else { return }
            await MainActor.run {
                self.searchResults = results
                self.searchCompleted = true
            }
        }
    }

    private func addStop(_ stop: RouteWaypoint) {
        Task {
            let ok = await navigationManager.addNextStop(stop, from: currentLocation)
            if ok {
                await MainActor.run {
                    searchQuery = ""
                    searchResults = []
                    searchCompleted = false
                    showPlaygrounds = false
                    onDismiss()
                }
            }
        }
    }

    private func reorder(from: Int, to: Int) {
        Task {
            _ = await navigationManager.reorderRemainingStops(
                fromVisibleIndex: from,
                toVisibleIndex: to,
                from: currentLocation
            )
        }
    }
}
