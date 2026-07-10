import SwiftUI

struct ContentView: View {
    @EnvironmentObject var engine: SyncEngine

    var body: some View {
        NavigationStack {
            Form {
                Section("Backend") {
                    TextField("http://your-mac.local:8400", text: $engine.backendURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    SecureField("API key (only if set on the server)", text: $engine.apiKey)
                }

                Section("Health") {
                    Button {
                        Task { await engine.connectHealth() }
                    } label: {
                        Label(engine.authorized ? "Health connected" : "Connect Apple Health",
                              systemImage: engine.authorized ? "heart.fill" : "heart")
                    }
                    .disabled(engine.busy)
                }

                Section("Sync") {
                    Button {
                        Task { await engine.syncNow() }
                    } label: {
                        Label("Sync now (last 3 days)", systemImage: "arrow.triangle.2.circlepath")
                    }
                    .disabled(engine.busy)

                    Button {
                        Task { await engine.backfill() }
                    } label: {
                        Label("Backfill last 90 days", systemImage: "clock.arrow.circlepath")
                    }
                    .disabled(engine.busy)

                    Toggle(isOn: $engine.autoSync) {
                        Label("Auto-sync in background", systemImage: "bolt.badge.clock")
                    }

                    HStack {
                        Text("Last sync")
                        Spacer()
                        Text(engine.lastSyncText).foregroundStyle(.secondary)
                    }
                }

                if engine.busy {
                    Section {
                        HStack(spacing: 12) {
                            ProgressView()
                            Text(engine.progress.isEmpty ? "Working…" : engine.progress)
                                .font(.callout).foregroundStyle(.secondary)
                        }
                    }
                }

                if !engine.log.isEmpty {
                    Section("Activity") {
                        ForEach(engine.log, id: \.self) { line in
                            Text(line).font(.caption.monospaced())
                        }
                    }
                }
            }
            .navigationTitle("FettleSync")
        }
    }
}

#Preview {
    ContentView().environmentObject(SyncEngine())
}
