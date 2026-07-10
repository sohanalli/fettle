import Foundation
import HealthKit

/// Reads HealthKit and emits points in the exact JSON shape fettle's
/// `POST /api/ingest/apple-health` endpoint accepts (the Health Auto Export
/// format): `{"name": ..., "units": ..., "data": [{"date": ..., "qty": ...}]}`.
final class HealthKitReader {
    let store = HKHealthStore()

    // Dates in the payload carry the phone's local offset, e.g. "2026-07-09 22:15:00 -0600".
    static let dateFormatter: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "yyyy-MM-dd HH:mm:ss Z"
        f.locale = Locale(identifier: "en_US_POSIX")
        return f
    }()

    private static func ds(_ d: Date) -> String { dateFormatter.string(from: d) }

    // MARK: - Metric registry (HAE name -> HealthKit type + unit + aggregation)

    struct Metric {
        let name: String            // Health Auto Export metric name the backend maps
        let type: HKQuantityTypeIdentifier
        let unit: HKUnit
        let unitLabel: String
        let cumulative: Bool        // sum-over-day vs average-over-day
        let scale: Double           // applied after unit conversion (e.g. fraction -> %)

        init(_ name: String, _ type: HKQuantityTypeIdentifier, _ unit: HKUnit,
             _ unitLabel: String, cumulative: Bool = false, scale: Double = 1.0) {
            self.name = name; self.type = type; self.unit = unit
            self.unitLabel = unitLabel; self.cumulative = cumulative; self.scale = scale
        }
    }

    static let metrics: [Metric] = [
        Metric("step_count", .stepCount, .count(), "count", cumulative: true),
        Metric("walking_running_distance", .distanceWalkingRunning,
               .meterUnit(with: .kilo), "km", cumulative: true),
        Metric("flights_climbed", .flightsClimbed, .count(), "count", cumulative: true),
        Metric("apple_exercise_time", .appleExerciseTime, .minute(), "min", cumulative: true),
        Metric("active_energy", .activeEnergyBurned, .kilocalorie(), "kcal", cumulative: true),
        Metric("basal_energy_burned", .basalEnergyBurned, .kilocalorie(), "kcal", cumulative: true),
        Metric("resting_heart_rate", .restingHeartRate,
               HKUnit.count().unitDivided(by: .minute()), "count/min"),
        Metric("heart_rate_variability", .heartRateVariabilitySDNN,
               HKUnit.secondUnit(with: .milli), "ms"),
        Metric("respiratory_rate", .respiratoryRate,
               HKUnit.count().unitDivided(by: .minute()), "count/min"),
        Metric("blood_oxygen_saturation", .oxygenSaturation, .percent(), "%", scale: 100),
        Metric("vo2_max", .vo2Max, HKUnit(from: "ml/(kg*min)"), "mL/min·kg"),
        Metric("apple_sleeping_wrist_temperature", .appleSleepingWristTemperature,
               .degreeCelsius(), "degC"),
        Metric("weight_body_mass", .bodyMass, .gramUnit(with: .kilo), "kg"),
        Metric("body_fat_percentage", .bodyFatPercentage, .percent(), "%", scale: 100),
        Metric("height", .height, .meterUnit(with: .centi), "cm"),
    ]

    var readTypes: Set<HKObjectType> {
        var t: Set<HKObjectType> = [
            HKObjectType.categoryType(forIdentifier: .sleepAnalysis)!,
            HKObjectType.workoutType(),
            HKObjectType.quantityType(forIdentifier: .heartRate)!,
        ]
        for m in Self.metrics {
            if let q = HKObjectType.quantityType(forIdentifier: m.type) { t.insert(q) }
        }
        return t
    }

    func requestAuthorization() async throws {
        try await store.requestAuthorization(toShare: [], read: readTypes)
    }

    // MARK: - Daily statistics

    /// One HAE metric block with a point per day in [start, end].
    func dailyMetric(_ m: Metric, start: Date, end: Date) async throws -> [String: Any]? {
        guard let qt = HKObjectType.quantityType(forIdentifier: m.type) else { return nil }
        let cal = Calendar.current
        let anchor = cal.startOfDay(for: start)
        let predicate = HKQuery.predicateForSamples(
            withStart: anchor, end: end, options: .strictStartDate)
        let options: HKStatisticsOptions = m.cumulative ? .cumulativeSum : .discreteAverage

        let collection: HKStatisticsCollection = try await withCheckedThrowingContinuation { cont in
            let q = HKStatisticsCollectionQuery(
                quantityType: qt, quantitySamplePredicate: predicate, options: options,
                anchorDate: anchor, intervalComponents: DateComponents(day: 1))
            q.initialResultsHandler = { _, result, error in
                if let result { cont.resume(returning: result) }
                else { cont.resume(throwing: error ?? SyncError.noData) }
            }
            store.execute(q)
        }

        var points: [[String: Any]] = []
        collection.enumerateStatistics(from: anchor, to: end) { stat, _ in
            let qty = m.cumulative ? stat.sumQuantity() : stat.averageQuantity()
            guard let qty else { return }
            let v = qty.doubleValue(for: m.unit) * m.scale
            points.append(["date": Self.ds(stat.startDate), "qty": v])
        }
        guard !points.isEmpty else { return nil }
        return ["name": m.name, "units": m.unitLabel, "data": points]
    }

    /// Minute-averaged heart rate — feeds fettle's intraday charts and the
    /// per-workout HR-zone drill-down.
    func minuteHeartRate(start: Date, end: Date) async throws -> [String: Any]? {
        let qt = HKObjectType.quantityType(forIdentifier: .heartRate)!
        let bpm = HKUnit.count().unitDivided(by: .minute())
        let predicate = HKQuery.predicateForSamples(withStart: start, end: end,
                                                    options: .strictStartDate)
        let collection: HKStatisticsCollection = try await withCheckedThrowingContinuation { cont in
            let q = HKStatisticsCollectionQuery(
                quantityType: qt, quantitySamplePredicate: predicate,
                options: [.discreteAverage, .discreteMin, .discreteMax],
                anchorDate: Calendar.current.startOfDay(for: start),
                intervalComponents: DateComponents(minute: 1))
            q.initialResultsHandler = { _, result, error in
                if let result { cont.resume(returning: result) }
                else { cont.resume(throwing: error ?? SyncError.noData) }
            }
            store.execute(q)
        }
        var points: [[String: Any]] = []
        collection.enumerateStatistics(from: start, to: end) { stat, _ in
            guard let avg = stat.averageQuantity() else { return }
            var p: [String: Any] = ["date": Self.ds(stat.startDate),
                                    "Avg": avg.doubleValue(for: bpm)]
            if let mn = stat.minimumQuantity() { p["Min"] = mn.doubleValue(for: bpm) }
            if let mx = stat.maximumQuantity() { p["Max"] = mx.doubleValue(for: bpm) }
            points.append(p)
        }
        guard !points.isEmpty else { return nil }
        return ["name": "heart_rate", "units": "count/min", "data": points]
    }

    // MARK: - Sleep

    /// Nightly sleep rows with stage hours, matching HAE's sleep_analysis shape.
    /// Nights are grouped by wake day (the calendar date the last sample ends on).
    func sleepAnalysis(start: Date, end: Date) async throws -> [String: Any]? {
        let type = HKObjectType.categoryType(forIdentifier: .sleepAnalysis)!
        let predicate = HKQuery.predicateForSamples(withStart: start, end: end, options: [])
        let samples: [HKCategorySample] = try await withCheckedThrowingContinuation { cont in
            let q = HKSampleQuery(
                sampleType: type, predicate: predicate, limit: HKObjectQueryNoLimit,
                sortDescriptors: [NSSortDescriptor(key: HKSampleSortIdentifierStartDate,
                                                   ascending: true)]) { _, result, error in
                if let result { cont.resume(returning: (result as? [HKCategorySample]) ?? []) }
                else { cont.resume(throwing: error ?? SyncError.noData) }
            }
            store.execute(q)
        }
        guard !samples.isEmpty else { return nil }

        // Prefer watch-written stage samples; the iPhone often logs a parallel
        // "in bed" record that would double-count the night.
        let staged = samples.filter {
            $0.value != HKCategoryValueSleepAnalysis.inBed.rawValue
        }
        let source = staged.isEmpty ? samples : staged

        struct Night {
            var stages: [String: TimeInterval] = [:]
            var first: Date?
            var last: Date?
        }
        let cal = Calendar.current
        var nights: [Date: Night] = [:]
        for s in source {
            let key = cal.startOfDay(for: s.endDate)  // wake-day convention
            var n = nights[key] ?? Night()
            let dur = s.endDate.timeIntervalSince(s.startDate)
            let stage: String
            switch s.value {
            case HKCategoryValueSleepAnalysis.asleepDeep.rawValue: stage = "deep"
            case HKCategoryValueSleepAnalysis.asleepREM.rawValue: stage = "rem"
            case HKCategoryValueSleepAnalysis.awake.rawValue: stage = "awake"
            case HKCategoryValueSleepAnalysis.inBed.rawValue: stage = "inBedOnly"
            default: stage = "core"  // asleepCore / asleepUnspecified
            }
            n.stages[stage, default: 0] += dur
            n.first = min(n.first ?? s.startDate, s.startDate)
            n.last = max(n.last ?? s.endDate, s.endDate)
            nights[key] = n
        }

        let H = 3600.0
        var points: [[String: Any]] = []
        for (day, n) in nights.sorted(by: { $0.key < $1.key }) {
            let core = n.stages["core", default: 0] / H
            let deep = n.stages["deep", default: 0] / H
            let rem = n.stages["rem", default: 0] / H
            let awake = n.stages["awake", default: 0] / H
            let asleep = core + deep + rem
            guard asleep > 0 || n.stages["inBedOnly", default: 0] > 0 else { continue }
            var p: [String: Any] = [
                "date": Self.ds(day),
                "core": core, "deep": deep, "rem": rem, "awake": awake,
                "asleep": asleep, "inBed": asleep + awake,
            ]
            if let f = n.first { p["sleepStart"] = Self.ds(f) }
            if let l = n.last { p["sleepEnd"] = Self.ds(l) }
            points.append(p)
        }
        guard !points.isEmpty else { return nil }
        return ["name": "sleep_analysis", "units": "hr", "data": points]
    }

    // MARK: - Workouts

    func workouts(start: Date, end: Date) async throws -> [[String: Any]] {
        let predicate = HKQuery.predicateForSamples(withStart: start, end: end,
                                                    options: .strictStartDate)
        let items: [HKWorkout] = try await withCheckedThrowingContinuation { cont in
            let q = HKSampleQuery(
                sampleType: HKObjectType.workoutType(), predicate: predicate,
                limit: HKObjectQueryNoLimit,
                sortDescriptors: [NSSortDescriptor(key: HKSampleSortIdentifierStartDate,
                                                   ascending: true)]) { _, result, error in
                if let result { cont.resume(returning: (result as? [HKWorkout]) ?? []) }
                else { cont.resume(throwing: error ?? SyncError.noData) }
            }
            store.execute(q)
        }

        var out: [[String: Any]] = []
        for w in items {
            var d: [String: Any] = [
                "id": w.uuid.uuidString,
                "name": w.workoutActivityType.displayName,
                "start": Self.ds(w.startDate),
                "end": Self.ds(w.endDate),
                "duration": w.duration,
            ]
            if let e = w.statistics(for: HKQuantityType(.activeEnergyBurned))?.sumQuantity() {
                d["activeEnergyBurned"] = ["qty": e.doubleValue(for: .kilocalorie()),
                                           "units": "kcal"]
            }
            if let dist = w.statistics(for: HKQuantityType(.distanceWalkingRunning))?.sumQuantity()
                ?? w.statistics(for: HKQuantityType(.distanceCycling))?.sumQuantity() {
                d["distance"] = ["qty": dist.doubleValue(for: .meterUnit(with: .kilo)),
                                 "units": "km"]
            }
            if let hr = w.statistics(for: HKQuantityType(.heartRate))?.averageQuantity() {
                d["avgHeartRate"] = ["qty": hr.doubleValue(
                    for: HKUnit.count().unitDivided(by: .minute())), "units": "count/min"]
            }
            if let st = w.statistics(for: HKQuantityType(.stepCount))?.sumQuantity() {
                d["stepCount"] = ["qty": st.doubleValue(for: .count()), "units": "count"]
            }
            out.append(d)
        }
        return out
    }
}

enum SyncError: Error, LocalizedError {
    case noData
    case badURL
    case http(Int, String)

    var errorDescription: String? {
        switch self {
        case .noData: return "No data returned from HealthKit."
        case .badURL: return "Backend URL is not valid."
        case .http(let code, let body): return "Backend replied \(code): \(body)"
        }
    }
}

extension HKWorkoutActivityType {
    /// Human name matching what the dashboard shows for the activity column.
    var displayName: String {
        switch self {
        case .running: return "Outdoor Run"
        case .walking: return "Walk"
        case .hiking: return "Hike"
        case .cycling: return "Cycle"
        case .swimming: return "Swim"
        case .functionalStrengthTraining, .traditionalStrengthTraining: return "Strength Training"
        case .highIntensityIntervalTraining: return "HIIT"
        case .yoga: return "Yoga"
        case .rowing: return "Rowing"
        case .elliptical: return "Elliptical"
        case .stairClimbing: return "Stair Climbing"
        case .coreTraining: return "Core Training"
        case .pilates: return "Pilates"
        case .dance: return "Dance"
        case .badminton: return "Badminton"
        case .basketball: return "Basketball"
        case .soccer: return "Soccer"
        case .tennis: return "Tennis"
        case .tableTennis: return "Table Tennis"
        case .cricket: return "Cricket"
        default: return "Workout"
        }
    }
}
