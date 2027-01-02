import Combine
import Foundation

struct ChatMessage: Identifiable, Equatable {
    let id: UUID
    let role: String
    var content: String

    init(role: String, content: String) {
        id = UUID()
        self.role = role
        self.content = content
    }
}

final class AppModel: ObservableObject {
    @Published var host = ""
    @Published var identityDirectory = ""
    @Published var tlsPort = 8766
    @Published var localPort = 18766
    @Published var apiKey = ""

    @Published var status = "Disconnected"
    @Published var errorMessage: String?
    @Published var isConnecting = false
    @Published var isConnected = false
    @Published var isStreaming = false
    @Published var models: [ModelInfo] = []
    @Published var selectedModel = ""
    @Published var messages: [ChatMessage] = []
    @Published var input = ""
    @Published var maxTokens = 1024
    @Published var showDownloads = false
    @Published var downloadURL = ""
    @Published var downloadFilename = ""
    @Published var downloadSHA256 = ""
    @Published var downloadConfirmed = false
    @Published var registrationConfirmed = false
    @Published var isDownloading = false
    @Published var isRegistering = false
    @Published var downloadStatus = ""
    @Published var downloadedArtifact: DownloadedArtifact?
    @Published var registrationResult: RegistrationResult?
    @Published var widgetMetrics: WidgetMetrics?
    @Published var isRefreshingMetrics = false

    private let tunnel = PQCTunnel()
    private var client: APIClient?
    private var streamer: ChatStreamer?
    private var generation = 0
    private var metricsTimer: Timer?
    private var activeStreamToken: UUID?
    private var assistantID: UUID?
    private var didLoadSettings = false

    func loadSettings() {
        guard !didLoadSettings else { return }
        didLoadSettings = true
        let defaults = UserDefaults.standard
        host = defaults.string(forKey: "host") ?? ""
        identityDirectory = defaults.string(forKey: "identityDirectory") ?? ""
        tlsPort = savedPort("tlsPort", fallback: 8766)
        localPort = savedPort("localPort", fallback: 18766)
        do {
            apiKey = try KeychainStore.read() ?? ""
        } catch {
            apiKey = ""
            errorMessage = "macOS Keychain could not read the saved key."
        }
    }

    func connect() {
        guard !isConnecting, !isStreaming else { return }
        apiKey = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard validAPIKey(apiKey) else {
            errorMessage = "Enter a client key with 32–1024 printable ASCII characters."
            return
        }
        saveSettings()
        generation += 1
        let current = generation
        client?.invalidate()
        client = nil
        streamer?.stop()
        streamer = nil
        activeStreamToken = nil
        isConnecting = true
        isConnected = false
        isStreaming = false
        errorMessage = nil
        status = "Starting PQC tunnel…"
        models = []
        selectedModel = ""
        messages = []
        input = ""
        assistantID = nil
        resetDownloadState()

        do {
            try tunnel.start(
                host: host,
                identityDirectory: identityDirectory,
                tlsPort: tlsPort,
                localPort: localPort
            ) { [weak self] result in
                guard let self = self, current == self.generation else { return }
                switch result {
                case .success(let token):
                    let newClient = APIClient(
                        localPort: self.localPort,
                        apiKey: self.apiKey,
                        localToken: token
                    )
                    self.client = newClient
                    self.pollHealth(client: newClient, attempt: 0, current: current)
                case .failure:
                    self.fail(current, message: "Could not establish a verified local PQC helper.")
                }
            }
        } catch {
            fail(current, message: "Could not start PQC tunnel. Check the helper and identity files.")
        }
    }

    func disconnect() {
        generation += 1
        activeStreamToken = nil
        streamer?.stop()
        streamer = nil
        tunnel.stop()
        stopMetricsTimer()
        client?.invalidate()
        client = nil
        isConnecting = false
        isConnected = false
        isStreaming = false
        status = "Disconnected"
        errorMessage = nil
        models = []
        selectedModel = ""
        messages = []
        input = ""
        assistantID = nil
        resetDownloadState()
        apiKey = ""
        didLoadSettings = false
    }

    func saveKey() {
        apiKey = apiKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard validAPIKey(apiKey) else {
            errorMessage = "Enter a valid client key before saving it."
            return
        }
        do {
            try KeychainStore.save(apiKey)
            errorMessage = nil
            status = isConnected ? "Connected locally" : "Key saved in Keychain"
        } catch {
            errorMessage = "macOS Keychain could not save the key."
        }
    }

    func refreshMetrics() {
        guard isConnected, !isRefreshingMetrics, let client else { return }
        let current = generation
        isRefreshingMetrics = true
        client.metrics { [weak self] result in
            guard let self = self, current == self.generation else { return }
            self.isRefreshingMetrics = false
            if case .success(let metrics) = result {
                self.widgetMetrics = metrics
            }
        }
    }

    private func startMetricsTimer() {
        stopMetricsTimer()
        refreshMetrics()
        metricsTimer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            self?.refreshMetrics()
        }
    }

    private func stopMetricsTimer() {
        metricsTimer?.invalidate()
        metricsTimer = nil
    }

    func downloadModel() {
        guard isConnected, !isDownloading, !isRegistering, let client else { return }
        guard downloadConfirmed else {
            errorMessage = "Confirm the approved source before downloading."
            return
        }
        let url = downloadURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !url.isEmpty else {
            errorMessage = "Enter an approved download URL."
            return
        }
        let filename = downloadFilename.trimmingCharacters(in: .whitespacesAndNewlines)
        let sha256 = downloadSHA256.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !sha256.isEmpty else {
            errorMessage = "Enter the expected SHA-256 digest before downloading."
            return
        }
        let current = generation
        isDownloading = true
        downloadStatus = "Downloading…"
        errorMessage = nil
        client.download(
            url: url,
            filename: filename.isEmpty ? nil : filename,
            sha256: sha256.isEmpty ? nil : sha256
        ) { [weak self] result in
            guard let self = self, current == self.generation else { return }
            self.isDownloading = false
            switch result {
            case .success(let artifact):
                self.downloadedArtifact = artifact
                self.registrationResult = nil
                self.downloadStatus = "Download complete"
                self.downloadConfirmed = false
                self.registrationConfirmed = false
                self.errorMessage = nil
            case .failure(let error):
                self.downloadStatus = "Download failed"
                self.errorMessage = error.localizedDescription
            }
        }
    }

    func registerDownloadedModel() {
        guard isConnected, !isDownloading, !isRegistering,
              let client, let artifact = downloadedArtifact else { return }
        guard registrationConfirmed else {
            errorMessage = "Confirm registration before preparing it."
            return
        }
        guard !selectedModel.isEmpty else {
            errorMessage = "Select a model ID before registration."
            return
        }
        let current = generation
        isRegistering = true
        downloadStatus = "Preparing registration…"
        errorMessage = nil
        client.register(
            model: selectedModel,
            filename: artifact.filename,
            sha256: artifact.sha256
        ) { [weak self] result in
            guard let self = self, current == self.generation else { return }
            self.isRegistering = false
            switch result {
            case .success(let registration):
                self.registrationResult = registration
                self.downloadStatus = "Pending operator review; model was not activated"
                self.registrationConfirmed = false
                self.errorMessage = nil
            case .failure(let error):
                self.downloadStatus = "Registration failed"
                self.errorMessage = error.localizedDescription
            }
        }
    }

    func forgetKey() {
        if isConnected || isConnecting {
            disconnect()
        }
        do {
            try KeychainStore.delete()
        } catch {
            errorMessage = "macOS Keychain could not remove the saved key."
            status = "Saved key was not removed"
            return
        }
        apiKey = ""
        errorMessage = nil
        status = "Saved key removed"
    }

    func send() {
        guard isConnected, !isStreaming, let client else { return }
        guard !selectedModel.isEmpty,
              !input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return
        }
        let userMessage = ChatMessage(role: "user", content: input)
        messages.append(userMessage)
        let requestMessages = messages.map { APIMessage(role: $0.role, content: $0.content) }
        let assistantMessage = ChatMessage(role: "assistant", content: "")
        messages.append(assistantMessage)
        assistantID = assistantMessage.id
        input = ""
        isStreaming = true
        errorMessage = nil
        status = "Generating…"
        let token = UUID()
        activeStreamToken = token

        do {
            let request = try client.chatRequest(
                model: selectedModel,
                messages: requestMessages,
                maxTokens: maxTokens
            )
            let streamer = ChatStreamer(
                request: request,
                onDelta: { [weak self] delta in
                    guard let self = self, self.activeStreamToken == token else { return }
                    self.appendDelta(delta)
                },
                onComplete: { [weak self] in
                    guard let self = self else { return }
                    self.finishStream(token, error: nil)
                },
                onError: { [weak self] error in
                    guard let self = self else { return }
                    self.finishStream(token, error: error)
                }
            )
            self.streamer = streamer
            streamer.start()
        } catch {
            activeStreamToken = nil
            isStreaming = false
            removeEmptyAssistant()
            status = "Ready"
            errorMessage = "Could not create the inference request."
        }
    }

    func stop() {
        guard isStreaming else { return }
        activeStreamToken = nil
        streamer?.stop()
        streamer = nil
        isStreaming = false
        removeEmptyAssistant()
        status = "Stopped"
    }

    func clear() {
        guard !isStreaming else { return }
        messages = []
        input = ""
        assistantID = nil
        errorMessage = nil
        status = "Ready"
    }

    deinit {
        streamer?.stop()
        tunnel.stop()
        stopMetricsTimer()
        client?.invalidate()
    }

    private func pollHealth(client: APIClient, attempt: Int, current: Int) {
        guard current == generation, isConnecting else { return }
        client.checkHealth { [weak self] result in
            guard let self = self, current == self.generation, self.isConnecting else { return }
            switch result {
            case .success(let healthy):
                guard healthy else {
                    self.fail(current, message: "The tunnel reached an unexpected local service.")
                    return
                }
                self.loadModels(client: client, current: current)
            case .failure(.authentication):
                self.fail(current, message: "The client key was rejected.")
            case .failure:
                if !self.tunnel.isRunning {
                    self.fail(current, message: "The PQC tunnel stopped. Check the helper and identity files.")
                    return
                }
                if attempt < 39 {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                        self.pollHealth(client: client, attempt: attempt + 1, current: current)
                    }
                } else {
                    self.fail(current, message: "Could not connect through the PQC tunnel. Check the server and identity settings.")
                }
            }
        }
    }

    private func loadModels(client: APIClient, current: Int) {
        status = "Loading models…"
        client.models { [weak self] result in
            guard let self = self, current == self.generation, self.isConnecting else { return }
            switch result {
            case .success(let available):
                guard !available.isEmpty else {
                    self.fail(current, message: "llama-swap has no available models.")
                    return
                }
                self.models = available
                self.selectedModel = available[0].id
                self.isConnecting = false
                self.isConnected = true
                self.status = "Connected locally"
                self.errorMessage = nil
                self.startMetricsTimer()
            case .failure(.authentication):
                self.fail(current, message: "The client key was rejected.")
            case .failure:
                self.fail(current, message: "Could not load models from the local llama-swap service.")
            }
        }
    }

    private func fail(_ current: Int, message: String) {
        guard current == generation else { return }
        streamer?.stop()
        streamer = nil
        activeStreamToken = nil
        tunnel.stop()
        stopMetricsTimer()
        client?.invalidate()
        client = nil
        isConnecting = false
        isConnected = false
        isStreaming = false
        status = "Disconnected"
        errorMessage = message
        models = []
        selectedModel = ""
        messages = []
        input = ""
        assistantID = nil
        resetDownloadState()
    }

    private func appendDelta(_ delta: String) {
        guard let assistantID = assistantID,
              let index = messages.firstIndex(where: { $0.id == assistantID }) else {
            return
        }
        messages[index].content += delta
    }

    private func finishStream(_ token: UUID, error: APIError?) {
        guard activeStreamToken == token else { return }
        streamer = nil
        activeStreamToken = nil
        isStreaming = false
        removeEmptyAssistant()
        if let error = error {
            if case APIError.cancelled = error {
                status = "Stopped"
            } else {
                status = "Ready"
                errorMessage = error.localizedDescription
            }
        } else {
            status = "Ready"
        }
    }

    private func removeEmptyAssistant() {
        guard let assistantID = assistantID else { return }
        if let index = messages.firstIndex(where: { $0.id == assistantID }),
           messages[index].content.isEmpty {
            messages.remove(at: index)
        }
        self.assistantID = nil
    }

    private func resetDownloadState() {
        stopMetricsTimer()
        showDownloads = false
        downloadURL = ""
        downloadFilename = ""
        downloadSHA256 = ""
        downloadConfirmed = false
        registrationConfirmed = false
        isDownloading = false
        isRegistering = false
        downloadStatus = ""
        downloadedArtifact = nil
        registrationResult = nil
        widgetMetrics = nil
        isRefreshingMetrics = false
    }

    private func saveSettings() {
        let defaults = UserDefaults.standard
        defaults.set(host, forKey: "host")
        defaults.set(identityDirectory, forKey: "identityDirectory")
        defaults.set(tlsPort, forKey: "tlsPort")
        defaults.set(localPort, forKey: "localPort")
        defaults.removeObject(forKey: "sshUser")
        defaults.removeObject(forKey: "sshPort")
        defaults.removeObject(forKey: "remotePort")
    }

    private func savedPort(_ key: String, fallback: Int) -> Int {
        let value = UserDefaults.standard.integer(forKey: key)
        return (1...65535).contains(value) ? value : fallback
    }

    private func validAPIKey(_ key: String) -> Bool {
        guard (32...1024).contains(key.utf8.count) else { return false }
        return key.unicodeScalars.allSatisfy { $0.value >= 33 && $0.value <= 126 }
    }
}
