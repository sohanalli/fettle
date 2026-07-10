import Foundation

/// Thin HTTP client for fettle's ingest endpoint.
struct BackendClient {
    let baseURL: String
    let apiKey: String

    func ingest(metrics: [[String: Any]], workouts: [[String: Any]]) async throws -> [String: Any] {
        guard let url = URL(string: baseURL.trimmingCharacters(in: .whitespaces)
            .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            + "/api/ingest/apple-health") else { throw SyncError.badURL }

        var req = URLRequest(url: url, timeoutInterval: 120)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !apiKey.isEmpty { req.setValue(apiKey, forHTTPHeaderField: "X-Api-Key") }
        req.httpBody = try JSONSerialization.data(
            withJSONObject: ["data": ["metrics": metrics, "workouts": workouts]])

        let (data, resp) = try await URLSession.shared.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(code) else {
            throw SyncError.http(code, String(data: data.prefix(300), encoding: .utf8) ?? "")
        }
        return (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }
}
