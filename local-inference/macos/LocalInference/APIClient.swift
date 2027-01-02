import Foundation

enum APIError: Error, LocalizedError {
    case authentication
    case http(Int)
    case invalidResponse
    case network
    case cancelled

    var errorDescription: String? {
        switch self {
        case .authentication:
            return "The local service rejected the client key."
        case .http:
            return "The local service could not complete the request."
        case .invalidResponse:
            return "The local service returned an invalid response."
        case .network:
            return "The secure local connection failed."
        case .cancelled:
            return "The request was cancelled."
        }
    }
}

struct ModelInfo: Decodable, Identifiable {
    let id: String
}

struct DownloadedArtifact: Decodable, Identifiable, Equatable {
    let filename: String
    let bytes: Int
    let sha256: String
    var id: String { filename }
}

struct RegistrationResult: Decodable {
    let model: String
    let filename: String
    let sha256: String
    let status: String
    let applied: Bool
}

struct RunningModel: Decodable, Identifiable {
    let id: String
    let name: String
    let state: String
}

struct WidgetPerformance: Decodable {
    let prefillMS: Double?
    let decodeMS: Double?
    let ttftMS: Double?
    let latencyMS: Double?
    let requests: Int
    let model: String?
}

struct WidgetMetrics: Decodable {
    let cpuPercent: Double?
    let cpuDetail: String
    let gpuPercent: Double?
    let gpuDetail: String
    let memoryPercent: Double?
    let memoryUsedGB: Double?
    let memoryTotalGB: Double?
    let models: [RunningModel]
    let modelsAvailable: Bool
    let performance: WidgetPerformance
    let updatedAt: String
}

private struct ModelsResponse: Decodable {
    let data: [ModelInfo]
}

private struct HealthResponse: Decodable {
    let ok: Bool
    let service: String
}

struct APIMessage: Encodable {
    let role: String
    let content: String
}

private struct ChatRequest: Encodable {
    let model: String
    let messages: [APIMessage]
    let stream: Bool
    let maxTokens: Int

    enum CodingKeys: String, CodingKey {
        case model
        case messages
        case stream
        case maxTokens = "max_tokens"
    }
}

final class APIClient: NSObject, URLSessionTaskDelegate {
    private let baseURL: URL
    private let apiKey: String
    private let localToken: String
    private var session: URLSession!

    init(localPort: Int, apiKey: String, localToken: String) {
        baseURL = URL(string: "http://127.0.0.1:\(localPort)")!
        self.apiKey = apiKey
        self.localToken = localToken
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.connectionProxyDictionary = [:]
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.timeoutIntervalForRequest = 60
        configuration.timeoutIntervalForResource = 600
        super.init()
        session = URLSession(configuration: configuration, delegate: self, delegateQueue: nil)
    }

    deinit {
        session.invalidateAndCancel()
    }

    func invalidate() {
        session.invalidateAndCancel()
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }

    func checkHealth(completion: @escaping (Result<Bool, APIError>) -> Void) {
        do {
            let request = try makeRequest(path: "api/health", method: "GET")
            let task = session.dataTask(with: request) { data, response, error in
                let result = Self.decode(HealthResponse.self, from: data, response: response, error: error)
                DispatchQueue.main.async {
                    switch result {
                    case .success(let health):
                        completion(health.ok && health.service == "local-inference" ? .success(true) : .failure(.invalidResponse))
                    case .failure(let error):
                        completion(.failure(error))
                    }
                }
            }
            task.resume()
        } catch {
            DispatchQueue.main.async { completion(.failure(.invalidResponse)) }
        }
    }

    func models(completion: @escaping (Result<[ModelInfo], APIError>) -> Void) {
        do {
            let request = try makeRequest(path: "api/models", method: "GET")
            let task = session.dataTask(with: request) { data, response, error in
                let result = Self.decode(ModelsResponse.self, from: data, response: response, error: error)
                DispatchQueue.main.async {
                    completion(result.map { $0.data })
                }
            }
            task.resume()
        } catch {
            DispatchQueue.main.async { completion(.failure(.invalidResponse)) }
        }
    }

    func metrics(completion: @escaping (Result<WidgetMetrics, APIError>) -> Void) {
        do {
            let request = try makeRequest(path: "api/metrics", method: "GET")
            let task = session.dataTask(with: request) { data, response, error in
                let result = Self.decode(
                    WidgetMetrics.self,
                    from: data,
                    response: response,
                    error: error
                )
                DispatchQueue.main.async { completion(result) }
            }
            task.resume()
        } catch {
            DispatchQueue.main.async { completion(.failure(.invalidResponse)) }
        }
    }

    func download(
        url: String,
        filename: String?,
        sha256: String?,
        completion: @escaping (Result<DownloadedArtifact, APIError>) -> Void
    ) {
        var payload: [String: Any] = ["url": url, "confirm": true]
        if let filename = filename, !filename.isEmpty {
            payload["filename"] = filename
        }
        if let sha256 = sha256, !sha256.isEmpty {
            payload["sha256"] = sha256
        }
        do {
            let body = try JSONSerialization.data(withJSONObject: payload)
            // The server only responds after the download completes, which can
            // take up to the configured download deadline (default 3600s).
            let request = try makeRequest(path: "api/admin/downloads", method: "POST", body: body, timeout: 86_400)
            let task = session.dataTask(with: request) { data, response, error in
                let result = Self.decode(
                    DownloadedArtifact.self,
                    from: data,
                    response: response,
                    error: error,
                    authenticationStatuses: false
                )
                DispatchQueue.main.async { completion(result) }
            }
            task.resume()
        } catch {
            DispatchQueue.main.async { completion(.failure(.invalidResponse)) }
        }
    }

    func register(
        model: String,
        filename: String,
        sha256: String,
        completion: @escaping (Result<RegistrationResult, APIError>) -> Void
    ) {
        let payload: [String: Any] = [
            "model": model,
            "filename": filename,
            "sha256": sha256,
            "confirm": true,
        ]
        do {
            let body = try JSONSerialization.data(withJSONObject: payload)
            let request = try makeRequest(path: "api/admin/register", method: "POST", body: body)
            let task = session.dataTask(with: request) { data, response, error in
                let result = Self.decode(
                    RegistrationResult.self,
                    from: data,
                    response: response,
                    error: error,
                    authenticationStatuses: false
                )
                DispatchQueue.main.async { completion(result) }
            }
            task.resume()
        } catch {
            DispatchQueue.main.async { completion(.failure(.invalidResponse)) }
        }
    }

    func chatRequest(model: String, messages: [APIMessage], maxTokens: Int) throws -> URLRequest {
        let chat = ChatRequest(model: model, messages: messages, stream: true, maxTokens: maxTokens)
        let body = try JSONEncoder().encode(chat)
        return try makeRequest(path: "api/chat", method: "POST", body: body)
    }

    private func makeRequest(path: String, method: String, body: Data? = nil, timeout: TimeInterval = 60) throws -> URLRequest {
        guard let url = URL(string: "\(baseURL.absoluteString)/\(path)") else {
            throw APIError.invalidResponse
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = timeout
        request.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        request.setValue(localToken, forHTTPHeaderField: "X-Local-Inference-Token")
        if let body = body {
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.setValue(path == "api/chat" ? "text/event-stream" : "application/json", forHTTPHeaderField: "Accept")
        }
        return request
    }

    private static func decode<T: Decodable>(
        _ type: T.Type,
        from data: Data?,
        response: URLResponse?,
        error: Error?,
        authenticationStatuses: Bool = true
    ) -> Result<T, APIError> {
        if let error = error {
            if let urlError = error as? URLError, urlError.code == .cancelled {
                return .failure(.cancelled)
            }
            return .failure(.network)
        }
        guard let http = response as? HTTPURLResponse else {
            return .failure(.invalidResponse)
        }
        if http.statusCode == 401 || (authenticationStatuses && http.statusCode == 403) {
            return .failure(.authentication)
        }
        guard http.statusCode == 200 else {
            return .failure(.http(http.statusCode))
        }
        guard let data = data else {
            return .failure(.invalidResponse)
        }
        do {
            return .success(try JSONDecoder().decode(T.self, from: data))
        } catch {
            return .failure(.invalidResponse)
        }
    }
}
