import Foundation

enum TunnelError: Error, LocalizedError {
    case invalidSettings
    case failedToStart
    case readinessTimeout
    case invalidReadinessResponse

    var errorDescription: String? {
        switch self {
        case .invalidSettings:
            return "The PQC connection settings are invalid."
        case .failedToStart:
            return "The PQC helper could not be started."
        case .readinessTimeout:
            return "The PQC helper did not prove listener readiness."
        case .invalidReadinessResponse:
            return "The PQC helper returned an invalid readiness response."
        }
    }
}

/// Launches a trusted Go helper directly and waits for its private readiness proof.
final class PQCTunnel {
    private var process: Process?
    private var readinessProcess: Process?
    private var readinessPipe: Pipe?
    private var readinessBuffer = Data()
    private var readinessCompletion: ((Result<String, TunnelError>) -> Void)?
    private var readinessWork: DispatchWorkItem?

    var isRunning: Bool {
        process?.isRunning == true
    }

    func start(
        host: String,
        identityDirectory: String,
        tlsPort: Int,
        localPort: Int,
        onReady: @escaping (Result<String, TunnelError>) -> Void
    ) throws {
        stop(waiting: true)
        guard validHost(host), validIdentityDirectory(identityDirectory),
              (1...65535).contains(tlsPort), (1...65535).contains(localPort) else {
            throw TunnelError.invalidSettings
        }
        guard let helper = helperURL() else {
            throw TunnelError.failedToStart
        }
        let normalizedHost = host.hasPrefix("[") && host.hasSuffix("]") ? String(host.dropFirst().dropLast()) : host
        let urlHost = normalizedHost.contains(":") ? "[\(normalizedHost)]" : normalizedHost
        let process = Process()
        let pipe = Pipe()
        process.executableURL = helper
        process.arguments = [
            "client",
            "-listen", "127.0.0.1:\(localPort)",
            "-remote", "https://\(urlHost):\(tlsPort)",
            "-identity", identityDirectory,
            "-server-name", normalizedHost,
        ]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        process.environment = [
            "PATH": ProcessInfo.processInfo.environment["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin",
            "GODEBUG": "tlsauth=pq,tlskex=pq",
            "PQC_READY_PIPE": "1",
        ]

        self.process = process
        self.readinessProcess = process
        self.readinessPipe = pipe
        self.readinessBuffer = Data()
        self.readinessCompletion = onReady
        process.terminationHandler = { [weak self] terminated in
            guard let self = self, self.readinessProcess === terminated else { return }
            self.finishReadiness(.failure(.failedToStart), process: terminated)
        }

        let handle = pipe.fileHandleForReading
        handle.readabilityHandler = { [weak self] handle in
            guard let self = self, self.readinessProcess === process else { return }
            let data = handle.availableData
            if data.isEmpty {
                self.finishReadiness(.failure(.failedToStart), process: process)
                return
            }
            guard data.count <= 16_384 - self.readinessBuffer.count else {
                self.finishReadiness(.failure(.invalidReadinessResponse), process: process)
                return
            }
            self.readinessBuffer.append(data)
            while let newline = self.readinessBuffer.firstIndex(of: 0x0A) {
                let lineData = self.readinessBuffer.subdata(in: self.readinessBuffer.startIndex..<newline)
                self.readinessBuffer.removeSubrange(self.readinessBuffer.startIndex..<self.readinessBuffer.index(after: newline))
                guard let line = String(data: lineData, encoding: .utf8) else {
                    self.finishReadiness(.failure(.invalidReadinessResponse), process: process)
                    return
                }
                let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmed.hasPrefix("LOCAL_READY ") {
                    let token = String(trimmed.dropFirst("LOCAL_READY ".count))
                    let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
                    guard !token.isEmpty, token.utf8.count <= 128,
                          token.unicodeScalars.allSatisfy({ allowed.contains($0) }) else {
                        self.finishReadiness(.failure(.invalidReadinessResponse), process: process)
                        return
                    }
                    self.finishReadiness(.success(token), process: process)
                    handle.readabilityHandler = nil
                    return
                }
            }
        }

        let work = DispatchWorkItem { [weak self] in
            guard let self = self, self.readinessProcess === process else { return }
            self.finishReadiness(.failure(.readinessTimeout), process: process)
        }
        self.readinessWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 5, execute: work)
        do {
            try process.run()
        } catch {
            handle.readabilityHandler = nil
            work.cancel()
            self.readinessCompletion = nil
            self.readinessProcess = nil
            self.readinessPipe = nil
            self.process = nil
            throw TunnelError.failedToStart
        }
    }

    func stop(waiting: Bool = false) {
        readinessWork?.cancel()
        readinessWork = nil
        readinessCompletion = nil
        readinessProcess = nil
        readinessPipe?.fileHandleForReading.readabilityHandler = nil
        readinessPipe = nil
        readinessBuffer.removeAll()
        if let process = process, process.isRunning {
            process.terminationHandler = nil
            process.terminate()
            if waiting {
                // The Go helper shuts down gracefully; wait so a replacement
                // does not race the old listener for the same local port.
                let deadline = Date().addingTimeInterval(3)
                while process.isRunning && Date() < deadline {
                    Thread.sleep(forTimeInterval: 0.05)
                }
            }
        }
        process = nil
    }

    deinit {
        stop()
    }

    private func finishReadiness(_ result: Result<String, TunnelError>, process: Process) {
        DispatchQueue.main.async { [weak self] in
            guard let self = self, self.readinessProcess === process else { return }
            self.readinessWork?.cancel()
            self.readinessWork = nil
            let completion = self.readinessCompletion
            self.readinessCompletion = nil
            self.readinessPipe?.fileHandleForReading.readabilityHandler = nil
            self.readinessPipe = nil
            self.readinessProcess = nil
            if case .failure = result {
                self.stop()
            }
            completion?(result)
        }
    }

    private func helperURL() -> URL? {
        #if arch(arm64)
        let architectureResource = "pqc-tunnel-arm64"
        #else
        let architectureResource = "pqc-tunnel-amd64"
        #endif
        // Prefer the bundled, signed helper exclusively. System-wide
        // fallbacks are only for local development when explicitly enabled.
        if let bundled = Bundle.main.url(forResource: architectureResource, withExtension: nil),
           FileManager.default.isExecutableFile(atPath: bundled.path) {
            return bundled
        }
        guard ProcessInfo.processInfo.environment["LOCAL_INFERENCE_ALLOW_SYSTEM_HELPER"] == "1" else {
            return nil
        }
        var candidates: [URL] = []
        if let bundled = Bundle.main.url(forResource: "pqc-tunnel", withExtension: nil) {
            candidates.append(bundled)
        }
        candidates.append(URL(fileURLWithPath: "/usr/local/bin/pqc-tunnel"))
        candidates.append(URL(fileURLWithPath: "/opt/homebrew/bin/pqc-tunnel"))
        return candidates.first { FileManager.default.isExecutableFile(atPath: $0.path) }
    }

    private func validHost(_ host: String) -> Bool {
        validComponent(host, allowed: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-_[]:")
    }

    private func validIdentityDirectory(_ path: String) -> Bool {
        guard path.hasPrefix("/"), !path.contains("\0"),
              !path.contains(where: { $0.isNewline }) else { return false }
        return true
    }

    private func validComponent(_ value: String, allowed: String) -> Bool {
        guard !value.isEmpty,
              value.utf8.count <= 255,
              !value.hasPrefix("-"),
              !value.contains(where: { $0.isWhitespace }) else {
            return false
        }
        let characterSet = CharacterSet(charactersIn: allowed)
        return value.unicodeScalars.allSatisfy { characterSet.contains($0) }
    }
}
