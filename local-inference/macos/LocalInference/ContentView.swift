import SwiftUI

struct ContentView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        NavigationStack {
            Group {
                if model.showDownloads {
                    DownloadView()
                } else if model.isConnected {
                    ChatView()
                } else {
                    ConnectionView()
                }
            }
            .frame(minWidth: 680, minHeight: 520)
            .navigationTitle("Local Inference")
        }
        .onAppear {
            model.loadSettings()
        }
    }
}

private struct ConnectionView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        Form {
            Section("PQC connection") {
                TextField("PQC server (hostname or IP)", text: $model.host)
                    .textContentType(.username)
                    .autocapitalization(.none)
                    .disableAutocorrection(true)
                TextField("Identity directory (absolute path)", text: $model.identityDirectory)
                    .autocapitalization(.none)
                    .disableAutocorrection(true)
                TextField("PQC TLS port", value: $model.tlsPort, format: .number)
                TextField("Local proxy port", value: $model.localPort, format: .number)
                SecureField("Client API key", text: $model.apiKey)
                    .textContentType(.password)
            }
            Section {
                HStack {
                    Button("Connect") {
                        model.connect()
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(model.isConnecting)
                    if model.isConnecting {
                        ProgressView()
                    }
                }
                Button("Save key in Keychain") {
                    model.saveKey()
                }
                Button("Forget saved key", role: .destructive) {
                    model.forgetKey()
                }
            }
            Section {
                Text("The API key stays in memory unless you explicitly save it in Keychain. The helper requires TLS 1.3 with pure ML-KEM-1024 and mutual ML-DSA-87 certificates; classical key exchange and signatures are disabled.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Text("Build or install pqc-tunnel as described in README.md. Use the app bundle, /usr/local/bin, or /opt/homebrew/bin; identity-directory executables are not trusted.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .onAppear {
            model.loadSettings()
        }
        .overlay(alignment: .bottom) {
            VStack(spacing: 4) {
                Text(model.status)
                if let errorMessage = model.errorMessage {
                    Text(errorMessage)
                        .foregroundStyle(.red)
                }
            }
            .font(.caption)
            .padding()
        }
    }
}

private struct DownloadView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        Form {
            Section("Approved source") {
                TextField("HTTPS source URL", text: $model.downloadURL)
                    .autocapitalization(.none)
                    .disableAutocorrection(true)
                TextField("Filename (optional)", text: $model.downloadFilename)
                    .autocapitalization(.none)
                    .disableAutocorrection(true)
                TextField("SHA-256 (required for generic sources)", text: $model.downloadSHA256)
                    .autocapitalization(.none)
                    .disableAutocorrection(true)
                Toggle("I confirm this source and download", isOn: $model.downloadConfirmed)
            }
            Section {
                Button("Download") {
                    model.downloadModel()
                }
                .disabled(model.isDownloading || model.isRegistering || !model.downloadConfirmed)
                if model.isDownloading {
                    ProgressView()
                }
                Text(model.downloadStatus)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if let artifact = model.downloadedArtifact {
                Section("Downloaded artifact") {
                    Text(artifact.filename)
                    Text("\(artifact.bytes) bytes")
                    Text(artifact.sha256)
                        .font(.caption)
                        .textSelection(.enabled)
                    Toggle("I confirm pending registration", isOn: $model.registrationConfirmed)
                    Button("Prepare registration") {
                        model.registerDownloadedModel()
                    }
                    .disabled(model.isRegistering || !model.registrationConfirmed)
                    if model.isRegistering {
                        ProgressView()
                    }
                    if let result = model.registrationResult {
                        Text("Status: \(result.status)")
                            .font(.caption)
                        Text("Model activated: \(result.applied ? "yes" : "no")")
                            .font(.caption)
                    }
                }
            }
            Section {
                Text("Downloads require an approved server-side source. Generic sources require SHA-256. Registration never activates a model automatically; an operator must review and apply the llama-swap configuration.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .navigationTitle("Model Downloads")
        .toolbar {
            Button("Back") {
                model.showDownloads = false
            }
        }
    }
}

private struct ChatView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        VStack(spacing: 12) {
            HStack {
                Picker("Model", selection: $model.selectedModel) {
                    ForEach(model.models) { modelInfo in
                        Text(modelInfo.id).tag(modelInfo.id)
                    }
                }
                .labelsHidden()
                Spacer()
                Button("Downloads") {
                    model.showDownloads = true
                }
                Button("Disconnect", role: .destructive) {
                    model.disconnect()
                }
            }
            Stepper("Max output tokens: \(model.maxTokens)", value: $model.maxTokens, in: 1...4096)
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 12) {
                    ForEach(model.messages) { message in
                        VStack(alignment: .leading, spacing: 4) {
                            Text(message.role == "user" ? "You" : "Model")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            Text(message.content.isEmpty ? "…" : message.content)
                                .textSelection(.enabled)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding()
                        .background(Color.secondary.opacity(0.12))
                        .cornerRadius(8)
                    }
                }
                .padding()
            }
            .frame(minHeight: 220)
            HStack(alignment: .bottom, spacing: 12) {
                TextEditor(text: $model.input)
                    .frame(minHeight: 84, maxHeight: 150)
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.secondary.opacity(0.4)))
                VStack(spacing: 8) {
                    Button("Send") {
                        model.send()
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(model.isStreaming || model.input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    Button("Stop", role: .destructive) {
                        model.stop()
                    }
                    .disabled(!model.isStreaming)
                }
            }
            HStack {
                Button("Clear conversation") {
                    model.clear()
                }
                .disabled(model.isStreaming)
                Spacer()
                Text(model.status)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            if let errorMessage = model.errorMessage {
                Text(errorMessage)
                    .font(.caption)
                    .foregroundStyle(.red)
            }
        }
        .padding()
    }
}

struct ContentView_Previews: PreviewProvider {
    static var previews: some View {
        ContentView()
            .environmentObject(AppModel())
    }
}
