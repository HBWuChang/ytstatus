import Foundation
import Combine

enum NameMatchMode: String, CaseIterable, Identifiable {
    case exact
    case contains

    var id: String { rawValue }

    var label: String {
        switch self {
        case .exact: return "完全匹配"
        case .contains: return "包含"
        }
    }
}

enum LockMethod: String, CaseIterable, Identifiable {
    case auto
    case shortcut
    case displaySleep
    case screenSaver

    var id: String { rawValue }

    var label: String {
        switch self {
        case .auto: return "自动（推荐）"
        case .shortcut: return "快捷键 ⌃⌘Q"
        case .displaySleep: return "关闭显示器"
        case .screenSaver: return "启动屏保"
        }
    }

    var detail: String {
        switch self {
        case .auto:
            return "优先使用 ⌃⌘Q（需辅助功能权限），未授权时关闭显示器。"
        case .shortcut:
            return "需要「辅助功能」权限，未授权时自动退回关闭显示器。"
        case .displaySleep:
            return "需要系统设置里「显示器关闭后立即要求输入密码」才会真正锁屏。"
        case .screenSaver:
            return "启动屏保；是否锁定取决于「屏保开始后要求输入密码」设置。"
        }
    }
}

enum PresenceMode: String, CaseIterable, Identifiable {
    case serial
    case bluetooth

    var id: String { rawValue }

    var label: String {
        switch self {
        case .serial: return "ESP32 串口"
        case .bluetooth: return "蓝牙扫描"
        }
    }
}

final class AppConfig: ObservableObject {
    static let shared = AppConfig()

    private let defaults = UserDefaults.standard

    private enum Key {
        static let enabled = "enabled"
        static let deviceName = "deviceName"
        static let deviceUUID = "deviceUUID"
        static let matchMode = "matchMode"
        static let timeout = "timeoutSeconds"
        static let lockMethod = "lockMethod"
        static let includeConnected = "includeConnected"
        static let presenceMode = "presenceMode"
        static let serialPort = "serialPort"
    }

    @Published var enabled: Bool {
        didSet { defaults.set(enabled, forKey: Key.enabled) }
    }

    @Published var deviceName: String {
        didSet { defaults.set(deviceName, forKey: Key.deviceName) }
    }

    /// 可选。填了之后 UUID 命中即视为设备在场，比名称更可靠。
    @Published var deviceUUID: String {
        didSet { defaults.set(deviceUUID, forKey: Key.deviceUUID) }
    }

    @Published var matchMode: NameMatchMode {
        didSet { defaults.set(matchMode.rawValue, forKey: Key.matchMode) }
    }

    @Published var timeoutSeconds: Double {
        didSet { defaults.set(timeoutSeconds, forKey: Key.timeout) }
    }

    @Published var lockMethod: LockMethod {
        didSet { defaults.set(lockMethod.rawValue, forKey: Key.lockMethod) }
    }

    /// 把系统已连接的经典蓝牙 / BLE 设备也视为在场。
    @Published var includeConnected: Bool {
        didSet { defaults.set(includeConnected, forKey: Key.includeConnected) }
    }

    @Published var presenceMode: PresenceMode {
        didSet { defaults.set(presenceMode.rawValue, forKey: Key.presenceMode) }
    }

    /// ESP32 的 USB 串口，例如 /dev/cu.usbmodem21201。
    @Published var serialPort: String {
        didSet { defaults.set(serialPort, forKey: Key.serialPort) }
    }

    private init() {
        defaults.register(defaults: [
            Key.enabled: true,
            Key.deviceName: "",
            Key.deviceUUID: "",
            Key.matchMode: NameMatchMode.exact.rawValue,
            Key.timeout: 120.0,
            Key.lockMethod: LockMethod.auto.rawValue,
            Key.includeConnected: true,
            Key.presenceMode: PresenceMode.serial.rawValue,
            Key.serialPort: ""
        ])

        enabled = defaults.bool(forKey: Key.enabled)
        deviceName = defaults.string(forKey: Key.deviceName) ?? ""
        deviceUUID = defaults.string(forKey: Key.deviceUUID) ?? ""
        matchMode = NameMatchMode(rawValue: defaults.string(forKey: Key.matchMode) ?? "") ?? .exact
        timeoutSeconds = defaults.double(forKey: Key.timeout)
        lockMethod = LockMethod(rawValue: defaults.string(forKey: Key.lockMethod) ?? "") ?? .auto
        includeConnected = defaults.bool(forKey: Key.includeConnected)
        presenceMode = PresenceMode(rawValue: defaults.string(forKey: Key.presenceMode) ?? "") ?? .serial
        serialPort = defaults.string(forKey: Key.serialPort) ?? ""
    }

    var effectiveTimeoutSeconds: Double {
        min(max(1, timeoutSeconds), 86_400)
    }

    var hasTarget: Bool {
        if presenceMode == .serial {
            return !serialPort.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
        return !deviceName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || !deviceUUID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    func matches(id: String, name: String?) -> Bool {
        let targetUUID = deviceUUID.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
        if !targetUUID.isEmpty, id.uppercased() == targetUUID {
            return true
        }
        return matchesName(name)
    }

    /// 已连接设备没有 CoreBluetooth UUID，可按名称或经典蓝牙地址匹配。
    func matchesConnected(name: String, address: String) -> Bool {
        if matchesName(name) { return true }
        let target = normalizedAddress(deviceUUID)
        guard !target.isEmpty else { return false }
        return target == normalizedAddress(address)
    }

    private func matchesName(_ name: String?) -> Bool {
        guard let name, !name.isEmpty else { return false }
        let targetName = normalized(deviceName)
        guard !targetName.isEmpty else { return false }
        let candidate = normalized(name)

        switch matchMode {
        case .exact: return candidate == targetName
        case .contains: return candidate.contains(targetName)
        }
    }

    private func normalizedAddress(_ value: String) -> String {
        value.uppercased().filter { $0.isHexDigit }
    }

    private func normalized(_ value: String) -> String {
        value.trimmingCharacters(in: .whitespacesAndNewlines)
            .folding(options: [.caseInsensitive, .diacriticInsensitive, .widthInsensitive],
                     locale: .current)
    }
}
