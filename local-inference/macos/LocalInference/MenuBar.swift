import AppKit
import Combine
import SwiftUI

private func formatPercent(_ value: Double?) -> String {
    guard let value = value else { return "N/A" }
    return String(format: "%.0f%%", value)
}

private func formatDuration(_ value: Double?) -> String {
    guard let value = value else { return "N/A" }
    if value >= 1000 {
        return String(format: "%.1f s", value / 1000)
    }
    return String(format: "%.0f ms", value)
}

private func formatMemory(_ used: Double?, _ total: Double?) -> String {
    guard let used = used, let total = total else { return "N/A" }
    return String(format: "%.1f / %.1f GB", used, total)
}

private func formatDecode(_ value: Double?) -> String {
    guard let value = value else { return "N/A" }
    return formatDuration(value) + " / chunk"
}

private struct WidgetRow: View {
    let label: String
    let value: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(label)
                .font(.callout)
                .foregroundStyle(.secondary)
            Spacer(minLength: 8)
            Text(value)
                .font(.callout)
                .bold()
                .multilineTextAlignment(.trailing)
                .lineLimit(2)
        }
        .padding(.vertical, 3)
    }
}

struct WidgetView: View {
    @EnvironmentObject var model: AppModel
    @State private var showDetails = false
    let onDetailsChange: ((Bool) -> Void)?

    init(onDetailsChange: ((Bool) -> Void)? = nil) {
        self.onDetailsChange = onDetailsChange
    }

    var body: some View {
        let metrics = model.widgetMetrics
        let performance = metrics?.performance
        let firstModel = metrics?.models.first
        let stateText = model.isConnected ? (firstModel?.state ?? "Connected") : "Unavailable"
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Circle()
                    .fill(model.isConnected ? Color.green : Color.red)
                    .frame(width: 7, height: 7)
                Text("Local Inference").font(.headline)
                Spacer()
                Button(action: { model.refreshMetrics() }) {
                    Image(systemName: "arrow.clockwise")
                }
                .disabled(model.isRefreshingMetrics)
                .buttonStyle(.plain)
                .accessibilityLabel("Refresh metrics")
            }
            Text(model.isConnected ? "Loaded · Connected" : "Offline · Disconnected")
                .font(.caption)
                .foregroundStyle(.secondary)
            Divider()
            Text("LOADED MODEL")
                .font(.caption)
                .foregroundStyle(.secondary)
            if let firstModel = firstModel {
                Text(firstModel.id)
                    .font(.callout)
                    .bold()
                    .multilineTextAlignment(.leading)
                Text(firstModel.name)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.leading)
            } else {
                Text("N/A").font(.callout)
            }
            HStack(spacing: 5) {
                Circle()
                    .fill(model.isConnected ? Color.green : Color.red)
                    .frame(width: 6, height: 6)
                Text(stateText)
                    .font(.caption)
                    .foregroundStyle(model.isConnected ? .green : .red)
            }
            Divider()
            WidgetRow(label: "Memory", value: formatMemory(metrics?.memoryUsedGB, metrics?.memoryTotalGB))
            WidgetRow(label: "TTFT", value: formatDuration(performance?.ttftMS))
            WidgetRow(label: "Latency", value: formatDuration(performance?.latencyMS))
            Button(action: {
                showDetails.toggle()
                onDetailsChange?(showDetails)
            }) {
                HStack {
                    Text("Details")
                        .font(.callout)
                        .bold()
                    Spacer()
                    Image(systemName: showDetails ? "chevron.up" : "chevron.down")
                        .font(.caption)
                }
            }
            .buttonStyle(.plain)
            .accessibilityLabel(showDetails ? "Details, expanded" : "Details, collapsed")
            if showDetails {
                Divider()
                WidgetRow(label: "CPU", value: formatPercent(metrics?.cpuPercent))
                WidgetRow(label: "GPU", value: formatPercent(metrics?.gpuPercent))
                WidgetRow(label: "Memory used", value: formatMemory(metrics?.memoryUsedGB, metrics?.memoryTotalGB))
                WidgetRow(label: "Prefill", value: formatDuration(performance?.prefillMS))
                WidgetRow(label: "Decode", value: formatDecode(performance?.decodeMS))
                WidgetRow(label: "TTFT", value: formatDuration(performance?.ttftMS))
                WidgetRow(label: "End to end", value: formatDuration(performance?.latencyMS))
            }
            HStack {
                Text("Last \(performance?.requests ?? 0) requests")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Spacer()
                Text(metrics?.updatedAt ?? "N/A")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
        }
        .padding(12)
        .frame(width: 220)
        .background(popoverShape.fill(.ultraThinMaterial))
        .overlay(popoverShape.stroke(Color.white.opacity(0.25), lineWidth: 1))
    }

    private var popoverShape: UnevenRoundedRectangle {
        UnevenRoundedRectangle(
            cornerRadii: RectangleCornerRadii(
                topLeading: 0,
                bottomLeading: 16,
                bottomTrailing: 16,
                topTrailing: 0
            )
        )
    }
}

final class MenuBarController: NSObject {
    static let shared = MenuBarController()

    private var statusItem: NSStatusItem?
    private let popover = NSPopover()
    private var model: AppModel?
    private var cancellables = Set<AnyCancellable>()

    func attach(model: AppModel) {
        self.model = model
        cancellables.removeAll()
        model.objectWillChange
            .sink { [weak self] _ in
                DispatchQueue.main.async {
                    self?.updateStatus()
                }
            }
            .store(in: &cancellables)
        if statusItem == nil {
            let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
            item.button?.target = self
            item.button?.action = #selector(toggle(_:))
            statusItem = item
            popover.behavior = .transient
            popover.animates = true
        }
        popover.contentViewController = NSHostingController(
            rootView: WidgetView(onDetailsChange: { [weak self] expanded in
                self?.setDetails(expanded)
            }).environmentObject(model)
        )
        setDetails(false)
        updateStatus()
    }

    @objc func toggle(_ sender: Any?) {
        guard let button = statusItem?.button else { return }
        if popover.isShown {
            popover.close()
        } else {
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
        }
    }

    private func setDetails(_ expanded: Bool) {
        popover.contentSize = NSSize(width: 220, height: expanded ? 520 : 340)
    }

    private func updateStatus() {
        guard let button = statusItem?.button else { return }
        let connected = model?.isConnected == true
        let image = NSImage(
            systemSymbolName: connected ? "circle.fill" : "circle",
            accessibilityDescription: "Local Inference"
        )
        image?.isTemplate = true
        button.image = image
        button.toolTip = connected ? "Local Inference · Connected" : "Local Inference · Disconnected"
    }
}
