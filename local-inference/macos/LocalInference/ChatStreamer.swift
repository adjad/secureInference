import Foundation

/// Parses server-sent events on the main queue and never stores response data.
final class ChatStreamer: NSObject, URLSessionDataDelegate {
    private let maxBufferBytes = 1_048_576
    private let maxEventBytes = 1_048_576
    private let maxDataLines = 1024
    private var session: URLSession? = nil
    private var task: URLSessionDataTask? = nil
    private let onDelta: (String) -> Void
    private let onComplete: () -> Void
    private let onError: (APIError) -> Void
    private var buffer = Data()
    private var dataLines: [String] = []
    private var eventBytes = 0
    private var dataLineCount = 0
    private var finished = false
    private var responseError: APIError?

    init(
        request: URLRequest,
        onDelta: @escaping (String) -> Void,
        onComplete: @escaping () -> Void,
        onError: @escaping (APIError) -> Void
    ) {
        self.onDelta = onDelta
        self.onComplete = onComplete
        self.onError = onError
        super.init()
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.connectionProxyDictionary = [:]
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.timeoutIntervalForRequest = 60
        configuration.timeoutIntervalForResource = 600
        let session = URLSession(
            configuration: configuration,
            delegate: self,
            delegateQueue: OperationQueue.main
        )
        self.session = session
        task = session.dataTask(with: request)
    }

    func start() {
        task?.resume()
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

    func stop() {
        task?.cancel()
        session?.invalidateAndCancel()
    }

    deinit {
        session?.invalidateAndCancel()
    }

    func urlSession(
        _ session: URLSession,
        dataTask: URLSessionDataTask,
        didReceive response: URLResponse,
        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
    ) {
        guard !finished else {
            completionHandler(.cancel)
            return
        }
        guard let http = response as? HTTPURLResponse else {
            completionHandler(.cancel)
            finish(.invalidResponse)
            return
        }
        var error: APIError?
        if http.statusCode == 401 || http.statusCode == 403 {
            error = .authentication
        } else if http.statusCode != 200 {
            error = .http(http.statusCode)
        } else if http.mimeType?.lowercased() != "text/event-stream" {
            error = .invalidResponse
        }
        if let error = error {
            responseError = error
            completionHandler(.cancel)
            finish(error)
        } else {
            completionHandler(.allow)
        }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard !finished else { return }
        guard buffer.count <= maxBufferBytes,
              data.count <= maxBufferBytes - buffer.count else {
            fail(.invalidResponse)
            return
        }
        buffer.append(data)
        while !finished, let newline = buffer.firstIndex(of: 0x0A) {
            let lineData = buffer.subdata(in: buffer.startIndex..<newline)
            buffer.removeSubrange(buffer.startIndex..<buffer.index(after: newline))
            guard var line = String(data: lineData, encoding: .utf8) else {
                fail(.invalidResponse)
                return
            }
            if line.hasSuffix("\r") {
                line.removeLast()
            }
            processLine(line)
        }
        if buffer.count > maxBufferBytes {
            fail(.invalidResponse)
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard !finished else { return }
        if let responseError = responseError {
            finish(responseError)
            return
        }
        if let error = error {
            if let urlError = error as? URLError, urlError.code == .cancelled {
                finish(.cancelled)
            } else {
                finish(.network)
            }
            return
        }
        if !buffer.isEmpty {
            guard var line = String(data: buffer, encoding: .utf8) else {
                finish(.invalidResponse)
                return
            }
            buffer.removeAll()
            if line.hasSuffix("\r") {
                line.removeLast()
            }
            processLine(line)
        }
        guard !finished else { return }
        dispatchEvent()
        finish(nil)
    }

    private func processLine(_ line: String) {
        if line.isEmpty {
            dispatchEvent()
            return
        }
        eventBytes += line.utf8.count + 1
        guard eventBytes <= maxEventBytes else {
            fail(.invalidResponse)
            return
        }
        if line == "data" {
            dataLineCount += 1
            guard dataLineCount <= maxDataLines else {
                fail(.invalidResponse)
                return
            }
            dataLines.append("")
        } else if line.hasPrefix("data:") {
            var value = String(line.dropFirst(5))
            if value.hasPrefix(" ") {
                value.removeFirst()
            }
            dataLineCount += 1
            guard dataLineCount <= maxDataLines else {
                fail(.invalidResponse)
                return
            }
            dataLines.append(value)
        }
    }

    private func dispatchEvent() {
        guard !finished else { return }
        let lines = dataLines
        dataLines.removeAll(keepingCapacity: true)
        eventBytes = 0
        dataLineCount = 0
        guard !lines.isEmpty else { return }
        let payload = lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        if payload == "[DONE]" {
            return
        }
        do {
            guard let data = payload.data(using: .utf8) else {
                fail(.invalidResponse)
                return
            }
            let json = try JSONSerialization.jsonObject(with: data)
            guard let object = json as? [String: Any], object["error"] == nil,
                  let choices = object["choices"] as? [[String: Any]] else {
                fail(.invalidResponse)
                return
            }
            guard let choice = choices.first else {
                return
            }
            guard let delta = choice["delta"] as? [String: Any] else {
                fail(.invalidResponse)
                return
            }
            if let content = delta["content"] as? String, !content.isEmpty {
                onDelta(content)
            }
        } catch {
            fail(.invalidResponse)
        }
    }

    private func fail(_ error: APIError) {
        responseError = error
        task?.cancel()
        finish(error)
    }

    private func finish(_ error: APIError?) {
        guard !finished else { return }
        finished = true
        if let error = error {
            session?.invalidateAndCancel()
            onError(error)
        } else {
            session?.finishTasksAndInvalidate()
            onComplete()
        }
    }
}
