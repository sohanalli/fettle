import SwiftUI

@main
struct FettleSyncApp: App {
    @StateObject private var engine = SyncEngine()

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(engine)
        }
    }
}
