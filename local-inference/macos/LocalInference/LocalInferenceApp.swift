import SwiftUI

@main
struct LocalInferenceApp: App {
    @StateObject private var model = AppModel()

    init() {
        MenuBarController.shared.attach(model: model)
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(model)
        }
    }
}
