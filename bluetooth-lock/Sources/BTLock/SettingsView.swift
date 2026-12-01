import SwiftUI
import AppKit
import CoreBluetooth
import ServiceManagement

struct SettingsView: View {
    @ObservedObject var model: MonitorModel
    @ObservedObject var config: AppConfig

    @State private var launchAtLogin = SMAppService.mainApp.status == .enabled
    @State private var loginItemError: String?
    @State private var accessibilityTrusted = Locker.isAccessibilityTrusted
    @State private var lockTestResult: String?
    @State private var serialPorts = SerialPorts.available()
    @State private var timeoutText = ""
    @State private var timeoutError: String?

    var body: some View {
        Form {
            Section("检测方式") {
                Picker("检测方式", selection: $config.presenceMode) {
                    ForEach(PresenceMode.allCases) { mode in
                        Text(mode.label).tag(mode)
                    }
                }
                .pickerStyle(.segmented)
            }

            if config.presenceMode == .serial {
                serialSection
            } else {
                bluetoothSection
            }

            Section("触发条件") {
                LabeledContent("未检测到设备超过") {
                    HStack(spacing: 6) {
                        TextField("秒", text: $timeoutText)
                            .textFieldStyle(.roundedBorder)
                            .multilineTextAlignment(.trailing)
                            .frame(width: 76)
                            .onSubmit { applyTimeout() }
                        Text("秒")
                            .foregroundStyle(.secondary)
                        Button("应用") { applyTimeout() }
                        Stepper("", value: timeoutStepperBinding, in: 1...86_400, step: 10)
                            .labelsHidden()
                    }
                }
                if let timeoutError {
                    Text(timeoutError)
                        .font(.caption)
                        .foregroundStyle(.red)
                } else {
                    Text("= \(MonitorModel.durationText(Int(config.effectiveTimeoutSeconds)))")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                Picker("锁定方式", selection: $config.lockMethod) {
                    ForEach(LockMethod.allCases) { method in
                        Text(method.label).tag(method)
                    }
                }
                Text(config.lockMethod.detail)
                    .font(.caption)
                    .foregroundStyle(.secondary)

                if !accessibilityTrusted, config.lockMethod == .auto || config.lockMethod == .shortcut {
                    Text("当前未授权辅助功能：自动锁定会执行 `pmset displaysleepnow`，表现是屏幕直接黑掉，不是 macOS 的锁屏页面。")
                        .font(.caption)
                        .foregroundStyle(.orange)
                    Button("授权 ⌃⌘Q 并显示锁屏页面") {
                        config.lockMethod = .shortcut
                        Locker.requestAccessibility()
                        refreshAccessibility(after: 1.5)
                    }
                    Text("授权后若状态仍显示未授权，请退出并重新打开应用。")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }

            Section("权限") {
                if config.presenceMode == .bluetooth {
                    LabeledContent("蓝牙") {
                        Text(bluetoothText)
                            .foregroundStyle(model.bluetoothState == .poweredOn ? Color.secondary : Color.orange)
                    }
                }
                LabeledContent("辅助功能") {
                    Text(accessibilityTrusted ? "已授权" : "未授权")
                        .foregroundStyle(accessibilityTrusted ? Color.secondary : Color.orange)
                }
                HStack {
                    Button("请求辅助功能权限") {
                        Locker.requestAccessibility()
                        refreshAccessibility(after: 1.5)
                    }
                    Button("打开系统设置") {
                        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
                            NSWorkspace.shared.open(url)
                        }
                    }
                    Spacer()
                }
                .font(.callout)
                Text("「快捷键 ⌃⌘Q」方式需要辅助功能权限；蓝牙模式首次启动会请求蓝牙权限。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            Section("启动") {
                Toggle("登录时自动启动", isOn: $launchAtLogin)
                    .onChange(of: launchAtLogin) { _, newValue in
                        updateLoginItem(enabled: newValue)
                    }
                if let loginItemError {
                    Text(loginItemError)
                        .font(.caption)
                        .foregroundStyle(.red)
                }
                Text("请将 BTLock.app 放在固定位置（如 /Applications）后再开启；移动应用后需要重新设置。")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            Section("测试") {
                HStack {
                    Button("立即锁定屏幕") {
                        lockTestResult = Locker.lock(method: config.lockMethod)
                    }
                    if config.presenceMode == .serial {
                        Button("重新连接串口") { model.reconnectSerial() }
                        Button("查询状态") { model.probeSerial() }
                    }
                    Spacer()
                }
                if let lockTestResult {
                    Text(lockTestResult)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .formStyle(.grouped)
        .frame(width: 480, height: 620)
        .onAppear {
            NSApp.activate(ignoringOtherApps: true)
            accessibilityTrusted = Locker.isAccessibilityTrusted
            launchAtLogin = SMAppService.mainApp.status == .enabled
            serialPorts = SerialPorts.available()
            timeoutText = String(Int(config.effectiveTimeoutSeconds))
        }
        .onChange(of: config.effectiveTimeoutSeconds) { _, newValue in
            timeoutText = String(Int(newValue))
        }
    }

    private var timeoutStepperBinding: Binding<Int> {
        Binding(
            get: { max(1, Int(config.effectiveTimeoutSeconds.rounded())) },
            set: { newValue in
                config.timeoutSeconds = Double(min(max(1, newValue), 86_400))
                timeoutText = String(Int(config.effectiveTimeoutSeconds))
                timeoutError = nil
            }
        )
    }

    private func applyTimeout() {
        let trimmed = timeoutText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let seconds = Int(trimmed), seconds >= 1, seconds <= 86_400 else {
            timeoutError = "请输入 1–86400 的整数秒"
            return
        }
        config.timeoutSeconds = Double(seconds)
        timeoutText = String(seconds)
        timeoutError = nil
    }

    private var serialSection: some View {
        Section("ESP32 串口") {
            LabeledContent("串口设备") {
                Picker("", selection: $config.serialPort) {
                    Text("未选择").tag("")
                    ForEach(portOptions, id: \.self) { port in
                        Text(port).tag(port)
                    }
                }
                .labelsHidden()
            }
            HStack {
                Button("刷新串口列表") { serialPorts = SerialPorts.available() }
                Text(model.serialStatusText)
                    .font(.caption)
                    .foregroundStyle(model.serialOpen ? Color.secondary : Color.orange)
                Spacer()
            }
            if let line = model.serialLastLine {
                Text("最后一行：\(line)")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            Text("ESP32 通过 USB 串口上报 STATE CONNECTED / STATE DISCONNECTED。串口未打开时不会触发锁定。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var bluetoothSection: some View {
        Section("监控设备") {
            TextField("设备名称", text: $config.deviceName, prompt: Text("例如 iPhone"))
            TextField("设备 UUID / 蓝牙地址（可选）", text: $config.deviceUUID,
                      prompt: Text("例如 1A2B3C4D-... 或 44:6F:F8:..."))
            Picker("名称匹配方式", selection: $config.matchMode) {
                ForEach(NameMatchMode.allCases) { mode in
                    Text(mode.label).tag(mode)
                }
            }
            .pickerStyle(.segmented)

            Text("可从菜单栏的「最近发现的设备」中点选，自动填入名称和 UUID。")
                .font(.caption)
                .foregroundStyle(.secondary)

            Toggle("已连接设备也视为在场", isOn: $config.includeConnected)
            Text("通过 system_profiler 查询系统已连接的经典蓝牙（耳机/键盘）和 BLE 设备，每 8 秒一次。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    private var portOptions: [String] {
        var options = serialPorts
        if !config.serialPort.isEmpty, !options.contains(config.serialPort) {
            options.insert(config.serialPort, at: 0)
        }
        return options
    }

    private var bluetoothText: String {
        switch model.bluetoothState {
        case .poweredOn: return "已开启"
        case .poweredOff: return "已关闭"
        case .unauthorized: return "未授权"
        case .unsupported: return "不支持"
        case .resetting: return "重置中"
        case .unknown: return "未知"
        @unknown default: return "未知"
        }
    }

    private func refreshAccessibility(after delay: TimeInterval) {
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) {
            accessibilityTrusted = Locker.isAccessibilityTrusted
        }
    }

    private func updateLoginItem(enabled: Bool) {
        let current = SMAppService.mainApp.status == .enabled
        guard enabled != current else { return }

        do {
            if enabled {
                try SMAppService.mainApp.register()
            } else {
                try SMAppService.mainApp.unregister()
            }
            loginItemError = nil
        } catch {
            loginItemError = "设置失败：\(error.localizedDescription)"
            launchAtLogin = SMAppService.mainApp.status == .enabled
        }
    }
}
