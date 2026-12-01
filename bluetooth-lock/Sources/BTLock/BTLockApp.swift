import SwiftUI
import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)

        let config = AppConfig.shared
        let defaults = UserDefaults.standard
        if !config.hasTarget, !defaults.bool(forKey: "didPromptForSetup") {
            defaults.set(true, forKey: "didPromptForSetup")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
                AppServices.shared.showSettings()
            }
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        AppServices.shared.showSettings()
        return true
    }
}

/// 持有状态栏模型和设置窗口，保证 SwiftUI 与 AppKit 生命周期一致。
final class AppServices: NSObject, NSWindowDelegate {
    static let shared = AppServices()

    let config = AppConfig.shared
    let model: MonitorModel

    private var settingsWindow: NSWindow?

    private override init() {
        model = MonitorModel(config: config)
        super.init()
    }

    func showSettings() {
        if settingsWindow == nil {
            let hosting = NSHostingView(rootView: SettingsView(model: model, config: config))
            hosting.frame = NSRect(x: 0, y: 0, width: 480, height: 620)

            let window = NSWindow(
                contentRect: hosting.frame,
                styleMask: [.titled, .closable, .miniaturizable],
                backing: .buffered,
                defer: false
            )
            window.title = "BTLock 设置"
            window.contentView = hosting
            window.isReleasedWhenClosed = false
            window.delegate = self
            window.collectionBehavior = [.moveToActiveSpace]
            window.center()
            window.setFrameAutosaveName("BTLockSettings")
            settingsWindow = window
        }

        NSApp.activate(ignoringOtherApps: true)
        settingsWindow?.makeKeyAndOrderFront(nil)
    }

    func windowWillClose(_ notification: Notification) {
        // 关闭后释放 SwiftUI 视图，避免后台继续刷新 Form。
        settingsWindow?.contentView = nil
        settingsWindow = nil
    }
}

@main
struct BTLockApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @StateObject private var config = AppConfig.shared
    @StateObject private var model = AppServices.shared.model

    var body: some Scene {
        MenuBarExtra {
            MenuContent(model: model, config: config)
        } label: {
            Image(systemName: model.menuIcon)
        }
        .menuBarExtraStyle(.menu)
    }
}

struct MenuContent: View {
    @ObservedObject var model: MonitorModel
    @ObservedObject var config: AppConfig

    var body: some View {
        Text(model.statusTitle)
        Text(model.statusDetail)

        if let seconds = model.secondsUntilLock {
            Text("距离锁定：\(MonitorModel.durationText(seconds))")
        }

        Divider()

        Toggle("启用监控", isOn: $config.enabled)

        Menu("锁定延迟：\(MonitorModel.durationText(Int(config.effectiveTimeoutSeconds)))") {
            ForEach([5.0, 10.0, 30.0, 60.0, 90.0, 120.0, 180.0, 300.0, 600.0], id: \.self) { seconds in
                Button {
                    config.timeoutSeconds = seconds
                } label: {
                    if config.effectiveTimeoutSeconds == seconds {
                        Label(MonitorModel.durationText(Int(seconds)), systemImage: "checkmark")
                    } else {
                        Text(MonitorModel.durationText(Int(seconds)))
                    }
                }
            }
            Divider()
            Button("自定义延迟…") {
                AppServices.shared.showSettings()
            }
        }

        if config.presenceMode == .bluetooth, !model.devices.isEmpty {
            Menu("最近发现的设备") {
                ForEach(model.devices) { device in
                    Button {
                        model.pick(device)
                    } label: {
                        Text(deviceLabel(device))
                    }
                }
            }
        }

        if config.presenceMode == .bluetooth {
            Button("重新扫描") {
                model.restartScan()
            }
        } else {
            Button("重新连接 ESP32 串口") {
                model.reconnectSerial()
            }
        }

        Button("立即锁定屏幕") {
            Locker.lock(method: config.lockMethod)
        }

        if config.lockMethod != .displaySleep, !Locker.isAccessibilityTrusted {
            Text("未授权辅助功能：锁定会黑屏，不是锁屏页面")
        }

        Divider()

        Button("设置…") {
            AppServices.shared.showSettings()
        }
        .keyboardShortcut(",")

        Button("退出") {
            NSApplication.shared.terminate(nil)
        }
    }

    private func deviceLabel(_ device: SeenDevice) -> String {
        let name = device.name?.isEmpty == false ? device.name! : "未命名设备"
        let uuid = device.id.prefix(8)
        if device.rssi == 0 {
            return "\(name)  已连接  \(uuid)"
        }
        return "\(name)  \(device.rssi) dBm  \(uuid)"
    }
}
