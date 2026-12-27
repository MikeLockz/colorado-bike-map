import SwiftUI

struct RoutesTabView: View {
    @Bindable var viewModel: MapViewModel
    let onShowPlan: () -> Void

    @State private var routeToRename: SavedRoute? = nil
    @State private var renameText: String = ""
    @State private var routeToDelete: SavedRoute? = nil
    @State private var shareSheetItem: ShareURLItem? = nil

    var body: some View {
        VStack(spacing: 0) {
            // Header
            HStack {
                Text("Routes & Presets")
                    .font(.system(size: 24, weight: .bold))
                    .foregroundColor(.mintGlow)

                Spacer()
            }
            .padding(.horizontal, 24)
            .padding(.top, 60)
            .padding(.bottom, 16)
            .background(Color.surfaceDim)

            ScrollView {
                VStack(spacing: 24) {
                    // Section 1: User Saved Routes
                    VStack(alignment: .leading, spacing: 12) {
                        Text("SAVED ROUTES")
                            .font(.system(size: 11, weight: .bold))
                            .foregroundColor(.onSurfaceVariant)
                            .tracking(1)
                            .padding(.horizontal, 4)

                        if viewModel.savedRoutes.isEmpty {
                            HStack(spacing: 12) {
                                Image(systemName: "bookmark")
                                    .foregroundColor(.onSurfaceVariant)
                                    .font(.system(size: 18))
                                Text("No saved routes yet. Set a start and destination in Plan, then tap the bookmark button to save it here.")
                                    .font(.system(size: 12))
                                    .foregroundColor(.onSurfaceVariant)
                                    .multilineTextAlignment(.leading)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(14)
                            .background(Color.surfaceDim)
                            .cornerRadius(8)
                            .overlay(
                                RoundedRectangle(cornerRadius: 8)
                                    .stroke(Color.onSurfaceVariant.opacity(0.08), lineWidth: 1)
                            )
                        } else {
                            ForEach(viewModel.savedRoutes) { savedRoute in
                                let isSelected = viewModel.activeSavedRouteId != nil && (
                                    viewModel.activeSavedRouteId == savedRoute.localId ||
                                    viewModel.activeSavedRouteId == savedRoute.id ||
                                    viewModel.activeSavedRouteId == savedRoute.serverId
                                )

                                HStack(spacing: 12) {
                                    Button(action: {
                                        withAnimation(.spring()) {
                                            viewModel.selectSavedRoute(savedRoute)
                                            onShowPlan()
                                        }
                                    }) {
                                        HStack(spacing: 14) {
                                            ZStack {
                                                RoundedRectangle(cornerRadius: 8)
                                                    .fill(isSelected ? Color.primaryMint.opacity(0.15) : Color.surfaceElevated)
                                                    .frame(width: 44, height: 44)
                                                    .overlay(
                                                        RoundedRectangle(cornerRadius: 8)
                                                            .stroke(isSelected ? Color.primaryMint.opacity(0.5) : Color.onSurfaceVariant.opacity(0.1), lineWidth: 1)
                                                    )

                                                Image(systemName: "bookmark.fill")
                                                    .foregroundColor(isSelected ? .primaryMint : .mintGlow)
                                            }

                                            VStack(alignment: .leading, spacing: 4) {
                                                Text(savedRoute.name)
                                                    .font(.system(size: 14, weight: .semibold))
                                                    .foregroundColor(isSelected ? .primaryMint : .onSurface)
                                                    .lineLimit(1)

                                                Text(savedRoute.formattedSubtitle)
                                                    .font(.system(size: 12))
                                                    .foregroundColor(.onSurfaceVariant)
                                                    .lineLimit(2)
                                                    .multilineTextAlignment(.leading)
                                            }

                                            Spacer(minLength: 4)
                                        }
                                        .contentShape(Rectangle())
                                    }
                                    .buttonStyle(.plain)

                                    Menu {
                                        Button {
                                            Task {
                                                if let url = await viewModel.createShareURL(for: savedRoute) {
                                                    shareSheetItem = ShareURLItem(url: url)
                                                }
                                            }
                                        } label: {
                                            Label("Share", systemImage: "square.and.arrow.up")
                                        }

                                        Button {
                                            renameText = savedRoute.name
                                            routeToRename = savedRoute
                                        } label: {
                                            Label("Rename", systemImage: "pencil")
                                        }

                                        Button(role: .destructive) {
                                            routeToDelete = savedRoute
                                        } label: {
                                            Label("Delete", systemImage: "trash")
                                        }
                                    } label: {
                                        Image(systemName: "ellipsis")
                                            .font(.system(size: 14, weight: .semibold))
                                            .foregroundColor(.onSurfaceVariant)
                                            .frame(width: 32, height: 32)
                                            .contentShape(Rectangle())
                                    }
                                    .accessibilityLabel("Options for \(savedRoute.name)")
                                }
                                .padding(12)
                                .background(Color.surfaceDim)
                                .cornerRadius(8)
                                .overlay(
                                    RoundedRectangle(cornerRadius: 8)
                                        .stroke(isSelected ? Color.primaryMint.opacity(0.35) : Color.onSurfaceVariant.opacity(0.05), lineWidth: 1)
                                )
                            }
                        }
                    }

                    // Section 2: Presets & Destinations
                    VStack(alignment: .leading, spacing: 12) {
                        Text("LOOP CONFIGURATIONS")
                            .font(.system(size: 11, weight: .bold))
                            .foregroundColor(.onSurfaceVariant)
                            .tracking(1)
                            .padding(.horizontal, 4)

                        ForEach(viewModel.presets) { preset in
                            Button(action: {
                                withAnimation(.spring()) {
                                    viewModel.selectPreset(preset)
                                    if preset.routeType == "b180" || preset.routeType == "b360" || preset.routeType == "broomfield_loop" || preset.routeType == "us36_corridor" || preset.routeType == "corridor_loop" {
                                        onShowPlan()
                                    }
                                }
                            }) {
                                HStack(spacing: 16) {
                                    ZStack {
                                        RoundedRectangle(cornerRadius: 8)
                                            .fill(viewModel.selectedPresetName == preset.name ? Color.primaryMint.opacity(0.15) : Color.surfaceElevated)
                                            .frame(width: 44, height: 44)
                                            .overlay(
                                                RoundedRectangle(cornerRadius: 8)
                                                    .stroke(viewModel.selectedPresetName == preset.name ? Color.primaryMint.opacity(0.5) : Color.onSurfaceVariant.opacity(0.1), lineWidth: 1)
                                            )

                                        Image(systemName: "arrow.triangle.2.circlepath")
                                            .foregroundColor(viewModel.selectedPresetName == preset.name ? .primaryMint : .onSurfaceVariant)
                                    }

                                    VStack(alignment: .leading, spacing: 4) {
                                        Text(preset.name)
                                            .font(.system(size: 14, weight: .semibold))
                                            .foregroundColor(viewModel.selectedPresetName == preset.name ? .primaryMint : .onSurface)
                                        Text(preset.desc)
                                            .font(.system(size: 12))
                                            .foregroundColor(.onSurfaceVariant)
                                            .multilineTextAlignment(.leading)
                                    }
                                    Spacer()

                                    if viewModel.selectedPresetName == preset.name {
                                        Image(systemName: "checkmark.circle.fill")
                                            .foregroundColor(.primaryMint)
                                            .font(.title3)
                                    }
                                }
                                .padding(12)
                                .background(Color.surfaceDim)
                                .cornerRadius(8)
                                .overlay(
                                    RoundedRectangle(cornerRadius: 8)
                                        .stroke(Color.onSurfaceVariant.opacity(0.05), lineWidth: 1)
                                )
                            }
                        }
                    }
                }
                .padding(24)
            }
            .background(Color.forestDeep)
        }
        .background(Color.forestDeep)
        .ignoresSafeArea(edges: .top)
        .alert(
            "Rename Saved Route",
            isPresented: Binding(
                get: { routeToRename != nil },
                set: { if !$0 { routeToRename = nil } }
            )
        ) {
            TextField("Route Name", text: $renameText)
            Button("Save") {
                if let route = routeToRename {
                    let trimmed = renameText.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !trimmed.isEmpty {
                        Task {
                            await viewModel.renameSavedRoute(route, newName: trimmed)
                        }
                    }
                }
                routeToRename = nil
            }
            Button("Cancel", role: .cancel) {
                routeToRename = nil
            }
        }
        .alert(
            "Delete Saved Route?",
            isPresented: Binding(
                get: { routeToDelete != nil },
                set: { if !$0 { routeToDelete = nil } }
            )
        ) {
            Button("Delete", role: .destructive) {
                if let route = routeToDelete {
                    Task {
                        await viewModel.deleteSavedRoute(route)
                    }
                }
                routeToDelete = nil
            }
            Button("Cancel", role: .cancel) {
                routeToDelete = nil
            }
        } message: {
            if let route = routeToDelete {
                Text("Remove \"\(route.name)\" from your saved routes?")
            }
        }
        .sheet(item: $shareSheetItem) { item in
            RouteShareSheet(items: [item.url])
                .presentationDetents([.medium, .large])
        }
    }
}

struct ShareURLItem: Identifiable {
    let id = UUID()
    let url: URL
}

struct RouteShareSheet: UIViewControllerRepresentable {
    let items: [Any]

    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: items, applicationActivities: nil)
    }

    func updateUIViewController(_ uiViewController: UIActivityViewController, context: Context) {}
}
