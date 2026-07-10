import Foundation
import HealthKit
import SwiftUI

/// Orchestrates reads + pushes and owns the app's observable state.
/// A "sync" gathers each metric over a window and POSTs one combined payload;
/// the backend's upserts are idempotent, so overlapping windows are harmless.
@MainActor
final class SyncEngine: ObservableObject {
    // Tailscale-served HTTPS: works from any network (the phone needs Tailscale
    // active). For a LAN-only setup use http://<mac-name>.local:8400 instead.
    @AppStorage("backendURL") var backendURL = "https://sonus-mb-pro.tail2f41c7.ts.net:8443"
    @AppStorage("apiKey") var apiKey = ""
    @AppStorage("autoSync") var autoSync = false {
        didSet { autoSync ? startObservers() : stopObservers() }
    }
    @AppStorage("lastSyncAt") private var lastSyncAt = 0.0

    @Published var authorized = false
    @Published var busy = false
    @Published var progress = ""
    @Published var log: [String] = []

    let reader = HealthKitReader()
    private var observerQueries: [HKObserverQuery] = []

    var lastSyncText: String {
        guard lastSyncAt > 0 else { return "never" }
        let f = RelativeDateTimeFormatter()
        f.dateTimeStyle = .named  // "now" instead of "in 0 seconds"
        return f.localizedString(for: Date(timeIntervalSince1970: lastSyncAt),
                                 relativeTo: Date())
    }

    func appendLog(_ line: String) {
        log.insert("\(Date().formatted(date: .omitted, time: .shortened))  \(line)", at: 0)
        if log.count > 60 { log.removeLast() }
    }

    // MARK: - Permissions

    func connectHealth() async {
        guard HKHealthStore.isHealthDataAvailable() else {
            appendLog("HealthKit is not available on this device."); return
        }
        do {
            try await reader.requestAuthorization()
            authorized = true
            appendLog("Health access requested. Enable auto-sync or run a backfill.")
        } catch {
            appendLog("Health authorization failed: \(error.localizedDescription)")
        }
    }

    // MARK: - Sync runs

    /// Recent-window sync: daily stats for the last `days`, minute HR for 2 days.
    func syncNow(days: Int = 3) async {
        await run(named: "Sync") {
            try await self.push(dailyDays: days, minuteHRDays: 2, includeWorkoutDays: days)
        }
    }

    /// One-tap history backfill. Daily stats + sleep + workouts for `days`,
    /// minute-level HR only for the last week (payload size).
    func backfill(days: Int = 90) async {
        await run(named: "Backfill") {
            try await self.push(dailyDays: days, minuteHRDays: 7, includeWorkoutDays: days)
        }
    }

    private func run(named name: String, _ body: @escaping () async throws -> Int) async {
        guard !busy else { return }
        busy = true
        defer { busy = false; progress = "" }
        do {
            let rows = try await body()
            lastSyncAt = Date().timeIntervalSince1970
            appendLog("\(name) done — backend stored \(rows) rows.")
        } catch {
            appendLog("\(name) failed: \(error.localizedDescription)")
        }
    }

    private func push(dailyDays: Int, minuteHRDays: Int, includeWorkoutDays: Int) async throws -> Int {
        let now = Date()
        let cal = Calendar.current
        let dailyStart = cal.date(byAdding: .day, value: -dailyDays, to: cal.startOfDay(for: now))!

        var metrics: [[String: Any]] = []
        for (i, m) in HealthKitReader.metrics.enumerated() {
            progress = "Reading \(m.name) (\(i + 1)/\(HealthKitReader.metrics.count))…"
            if let block = try? await reader.dailyMetric(m, start: dailyStart, end: now) {
                metrics.append(block)
            }
        }

        progress = "Reading sleep…"
        if let sleep = try? await reader.sleepAnalysis(start: dailyStart, end: now) {
            metrics.append(sleep)
        }

        progress = "Reading heart rate detail…"
        let hrStart = cal.date(byAdding: .day, value: -minuteHRDays, to: cal.startOfDay(for: now))!
        if let hr = try? await reader.minuteHeartRate(start: hrStart, end: now) {
            metrics.append(hr)
        }

        progress = "Reading workouts…"
        let workoutStart = cal.date(byAdding: .day, value: -includeWorkoutDays,
                                    to: cal.startOfDay(for: now))!
        let workouts = (try? await reader.workouts(start: workoutStart, end: now)) ?? []

        progress = "Uploading…"
        let client = BackendClient(baseURL: backendURL, apiKey: apiKey)
        let reply = try await client.ingest(metrics: metrics, workouts: workouts)
        if let ignored = reply["ignored"] as? [String], !ignored.isEmpty {
            appendLog("Backend ignored: \(ignored.joined(separator: ", "))")
        }
        return reply["total_rows"] as? Int ?? 0
    }

    // MARK: - Background delivery

    /// Observer queries wake the app when new samples land (watch sync, sleep
    /// processed overnight); each wake pushes a short recent window.
    func startObservers() {
        stopObservers()
        let types: [HKSampleType] = [
            HKObjectType.quantityType(forIdentifier: .stepCount)!,
            HKObjectType.quantityType(forIdentifier: .heartRate)!,
            HKObjectType.categoryType(forIdentifier: .sleepAnalysis)!,
        ]
        for type in types {
            let q = HKObserverQuery(sampleType: type, predicate: nil) {
                [weak self] _, completion, _ in
                Task { @MainActor in
                    await self?.syncNow(days: 2)
                    completion()
                }
            }
            reader.store.execute(q)
            observerQueries.append(q)
            reader.store.enableBackgroundDelivery(for: type, frequency: .hourly) {
                [weak self] ok, error in
                Task { @MainActor in
                    if !ok { self?.appendLog("Background delivery unavailable for "
                                             + "\(type.identifier): \(error?.localizedDescription ?? "?")") }
                }
            }
        }
        appendLog("Auto-sync on — pushes hourly when new data arrives.")
    }

    func stopObservers() {
        for q in observerQueries { reader.store.stop(q) }
        observerQueries.removeAll()
    }
}
