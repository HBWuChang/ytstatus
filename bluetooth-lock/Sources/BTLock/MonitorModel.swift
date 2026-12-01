import Foundation
import Combine
import CoreBluetooth
import AppKit
import os

struct SeenDevice: Identifiable, Equatable {
    let id: String
    var name: String?
    var rssi: Int
    var lastSeen: Date
}

final class MonitorModel: NSObject, ObservableObject, CBCentralManagerDelegate {
    enum Phase {
        case disabled
        case unconfigured
        case bluetoothOff
        case waiting
        case present
        case absent
        case serialOffline
        case locked
    }

    enum PresenceSource {
        case advertisement
        case connected
        case serial
    }

    let config: AppConfig

    @Published private(set) var bluetoothState: CBManagerState = .unknown
    private(set) var lastSeen: Date?
    private(set) var lastSeenName: String?
    private(set) var lastRSSI: Int = 0
    @Published private(set) var didLock = false
    @Published private(set) var lastLockAt: Date?
    @Published private(set) var presenceSource: PresenceSource?
    private(set) var startedAt = Date()
    @Published private(set) var devices: [SeenDevice] = []
    private(set) var now = Date()

    @Published private(set) var serialOpen = false
    @Published private(set) var serialState: Bool?
    @Published private(set) var serialLastLine: String?
    @Published private(set) var serialError: String?

    private var central: CBCentralManager?
    private var timer: Timer?
    private var isScanning = false
    private var known: [String: SeenDevice] = [:]
    private var cancellables = Set<AnyCancellable>()
    private var lastTargetSnapshot = ""
    private var wasEnabled = true
    private var lastProbeAt = Date.distantPast
    private var isProbing = false
    private var loggedConnectedName: String?
    private let serial = SerialMonitor()

    private static let log = Logger(subsystem: "com.hbwuchang.btlock", category: "monitor")

    init(config: AppConfig = .shared) {
        self.config = config
        super.init()

        lastTargetSnapshot = targetSnapshot()
        wasEnabled = config.enabled

        config.objectWillChange
            .sink { [weak self] _ in
                // objectWillChange 在属性写入前触发，延后一拍读取新值。
                DispatchQueue.main.async { self?.configDidChange() }
            }
            .store(in: &cancellables)

        startBluetoothIfNeeded()

        let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            self?.tick()
        }
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer

        serial.onOpenChange = { [weak self] open, error in
            self?.handleSerialOpen(open, error)
        }
        serial.onStateChange = { [weak self] state in
            self?.handleSerialState(state)
        }
        serial.onLine = { [weak self] line in
            guard let self else { return }
            if self.serialLastLine != line {
                self.serialLastLine = line
            }
        }
        updateSerial()
    }

    deinit {
        timer?.invalidate()
        central?.stopScan()
    }

    // MARK: - CBCentralManagerDelegate

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        let previous = bluetoothState
        bluetoothState = central.state
        if central.state == .poweredOn {
            startScan()
        } else if previous == .poweredOn {
            // 蓝牙不可用时无法判断设备是否在场，从恢复时刻重新计算宽限期，避免用过期时间立刻锁定。
            isScanning = false
            lastSeen = nil
            startedAt = Date()
        }
    }

    func centralManager(
        _ central: CBCentralManager,
        didDiscover peripheral: CBPeripheral,
        advertisementData: [String: Any],
        rssi RSSI: NSNumber
    ) {
        let advertisedName = advertisementData[CBAdvertisementDataLocalNameKey] as? String
        let name = advertisedName?.isEmpty == false ? advertisedName : peripheral.name
        let id = peripheral.identifier.uuidString
        let rssi = RSSI.intValue
        let timestamp = Date()

        known[id] = SeenDevice(id: id, name: name ?? known[id]?.name, rssi: rssi, lastSeen: timestamp)

        guard config.matches(id: id, name: known[id]?.name) else { return }

        lastSeen = timestamp
        lastSeenName = known[id]?.name ?? lastSeenName
        lastRSSI = rssi
        if presenceSource != .advertisement {
            presenceSource = .advertisement
        }
        if didLock {
            didLock = false
        }
    }

    // MARK: - 对外操作

    func restartScan() {
        guard let central, central.state == .poweredOn else { return }
        central.stopScan()
        isScanning = false
        startScan()
    }

    func pick(_ device: SeenDevice) {
        config.deviceName = device.name ?? ""
        config.deviceUUID = device.id
    }

    var phase: Phase {
        guard config.enabled else { return .disabled }
        guard config.hasTarget else { return .unconfigured }

        if config.presenceMode == .serial {
            if didLock { return .locked }
            guard serialOpen else { return .serialOffline }
            guard let serialState else { return .waiting }
            return serialState ? .present : .absent
        }

        guard bluetoothState == .poweredOn else { return .bluetoothOff }
        if didLock { return .locked }
        if let lastSeen {
            return now.timeIntervalSince(lastSeen) >= config.effectiveTimeoutSeconds ? .absent : .present
        }
        return .waiting
    }

    var menuIcon: String {
        switch phase {
        case .disabled: return "pause.circle"
        case .unconfigured: return "questionmark.circle"
        case .bluetoothOff: return "bolt.slash"
        case .serialOffline: return "cable.connector.slash"
        case .waiting: return "hourglass"
        case .present: return "lock.open"
        case .absent: return "lock"
        case .locked: return "lock.fill"
        }
    }

    var statusTitle: String {
        switch phase {
        case .disabled: return "监控已暂停"
        case .unconfigured: return "尚未设置监控设备"
        case .bluetoothOff: return "蓝牙不可用"
        case .serialOffline: return "ESP32 串口未连接"
        case .waiting: return "等待设备状态"
        case .present: return "设备在场"
        case .absent: return "设备已离开"
        case .locked: return "已锁定屏幕"
        }
    }

    var statusDetail: String {
        switch phase {
        case .disabled:
            return "打开「启用监控」后生效"
        case .unconfigured:
            return "在设置中填写设备名称，或从最近发现的设备里选择"
        case .bluetoothOff:
            return "请先打开蓝牙；恢复前不会触发锁定"
        case .serialOffline:
            if let serialError, !serialError.isEmpty {
                return "\(config.serialPort) · \(serialError)"
            }
            return "请检查 ESP32 USB 连接，或到设置选择串口"
        case .waiting:
            if let seconds = secondsUntilLock {
                return "启动宽限期剩余 \(Self.durationText(seconds))"
            }
            return "等待 ESP32 上报状态"
        case .present:
            if presenceSource == .serial {
                return "手机已连接 ESP32 · \(Self.timeText(lastSeen ?? now))"
            }
            let target = lastSeenName ?? config.deviceName
            let gap = lastSeen.map { Int(now.timeIntervalSince($0)) } ?? 0
            if presenceSource == .connected {
                return "\(target) · 已连接 · \(gap) 秒前"
            }
            return "\(target) · \(lastRSSI) dBm · \(gap) 秒前"
        case .absent:
            if config.presenceMode == .serial {
                return "手机已离开 ESP32"
            }
            return "正在等待下一次扫描"
        case .locked:
            let suffix = lastLockAt.map { "\(Self.timeText($0)) 锁定" } ?? "已锁定"
            return "\(suffix)；设备重新出现后自动重置"
        }
    }

    var secondsUntilLock: Int? {
        guard config.enabled, config.hasTarget, !didLock else { return nil }

        if config.presenceMode == .serial {
            guard serialOpen, serialState == false else { return nil }
            let basis = lastSeen ?? startedAt
            return max(0, Int(config.effectiveTimeoutSeconds - now.timeIntervalSince(basis)))
        }

        guard bluetoothState == .poweredOn else { return nil }
        if let lastSeen {
            return max(0, Int(config.effectiveTimeoutSeconds - now.timeIntervalSince(lastSeen)))
        }
        return max(0, Int(config.effectiveTimeoutSeconds - now.timeIntervalSince(startedAt)))
    }

    var serialStatusText: String {
        if config.serialPort.isEmpty { return "未选择串口" }
        if !serialOpen {
            return serialError ?? "未连接"
        }
        switch serialState {
        case .some(true): return "串口已打开 · 手机已连接"
        case .some(false): return "串口已打开 · 手机未连接"
        case .none: return "串口已打开 · 等待状态"
        }
    }

    func probeSerial() {
        serial.send("STATUS\n")
    }

    func reconnectSerial() {
        serial.reconnect()
    }

    static func durationText(_ seconds: Int) -> String {
        if seconds < 60 { return "\(seconds) 秒" }
        let minutes = seconds / 60
        let rest = seconds % 60
        return rest == 0 ? "\(minutes) 分钟" : "\(minutes) 分 \(rest) 秒"
    }

    static func timeText(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm:ss"
        return formatter.string(from: date)
    }

    // MARK: - 私有

    private func startScan() {
        guard let central, central.state == .poweredOn, !isScanning else { return }
        central.scanForPeripherals(
            withServices: nil,
            options: [CBCentralManagerScanOptionAllowDuplicatesKey: true]
        )
        isScanning = true
        Self.log.info("开始扫描蓝牙设备")
    }

    private func tick() {
        now = Date()

        if config.presenceMode == .bluetooth {
            pruneDevices()
            probeConnectedIfNeeded()
        }

        if config.presenceMode == .serial, serialState == true {
            lastSeen = now
            if presenceSource != .serial {
                presenceSource = .serial
            }
            if didLock {
                didLock = false
            }
        }

        evaluateLock()
    }

    private func probeConnectedIfNeeded() {
        guard config.presenceMode == .bluetooth else { return }
        guard config.enabled, config.includeConnected else { return }
        guard bluetoothState == .poweredOn, !isProbing else { return }
        guard now.timeIntervalSince(lastProbeAt) >= 8 else { return }

        lastProbeAt = now
        isProbing = true

        DispatchQueue.global(qos: .utility).async { [weak self] in
            let found = ConnectedProbe.fetch()
            DispatchQueue.main.async {
                guard let self else { return }
                self.isProbing = false
                self.handleConnectedDevices(found)
            }
        }
    }

    private func handleConnectedDevices(_ found: [ConnectedDevice]) {
        guard config.enabled, config.includeConnected else { return }

        let timestamp = Date()
        for device in found {
            let id = device.address.isEmpty ? "connected:\(device.name)" : device.address
            known[id] = SeenDevice(id: id, name: device.name, rssi: 0, lastSeen: timestamp)
        }

        guard let matched = found.first(where: {
            config.matchesConnected(name: $0.name, address: $0.address)
        }) else {
            loggedConnectedName = nil
            return
        }

        if loggedConnectedName != matched.name {
            loggedConnectedName = matched.name
            Self.log.info("已连接设备匹配：\(matched.name, privacy: .public)")
        }

        lastSeen = timestamp
        lastSeenName = matched.name
        lastRSSI = 0
        if presenceSource != .connected {
            presenceSource = .connected
        }
        if didLock {
            didLock = false
        }
    }

    private func evaluateLock() {
        guard config.enabled, config.hasTarget else { return }
        guard !didLock else { return }

        if config.presenceMode == .serial {
            guard serialOpen, serialState == false else { return }
        } else {
            guard bluetoothState == .poweredOn else { return }
        }

        let timeout = config.effectiveTimeoutSeconds
        let basis: Date
        if let lastSeen {
            basis = lastSeen
        } else {
            basis = startedAt
        }

        guard now.timeIntervalSince(basis) >= timeout else { return }

        didLock = true
        lastLockAt = now
        Self.log.warning("超过 \(Int(timeout), privacy: .public) 秒未发现设备，执行锁定")
        Locker.lock(method: config.lockMethod)
    }

    private func pruneDevices() {
        let cutoff = now.addingTimeInterval(-180)
        known = known.filter { $0.value.lastSeen >= cutoff }
        let updated = known.values
            .sorted { $0.lastSeen > $1.lastSeen }
            .prefix(12)
            .map { $0 }

        let changed = updated.count != devices.count
            || zip(updated, devices).contains { $0.id != $1.id }
        if changed {
            devices = updated
            Self.log.info("当前可见设备 \(updated.count, privacy: .public) 个")
        }
    }

    private func configDidChange() {
        startBluetoothIfNeeded()

        let snapshot = targetSnapshot()
        if snapshot != lastTargetSnapshot {
            lastTargetSnapshot = snapshot
            resetPresence()
        } else if config.enabled && !wasEnabled {
            resetPresence()
        }

        if !config.enabled {
            didLock = false
        }
        if config.includeConnected {
            lastProbeAt = .distantPast
        }
        wasEnabled = config.enabled
        updateSerial()
    }

    private func startBluetoothIfNeeded() {
        guard config.presenceMode == .bluetooth else {
            central?.stopScan()
            isScanning = false
            return
        }

        if central == nil {
            central = CBCentralManager(
                delegate: self,
                queue: .main,
                options: [CBCentralManagerOptionShowPowerAlertKey: true]
            )
        } else if central?.state == .poweredOn {
            startScan()
        }
    }

    private func updateSerial() {
        guard config.presenceMode == .serial else {
            serial.configure(path: "")
            return
        }
        serial.configure(path: config.serialPort)
    }

    private func handleSerialOpen(_ open: Bool, _ error: String?) {
        if serialOpen != open {
            serialOpen = open
        }
        if serialError != error {
            serialError = error
        }

        guard config.presenceMode == .serial else { return }
        if open {
            if serialState != nil {
                serialState = nil
            }
            startedAt = Date()
            lastSeen = nil
            if presenceSource != nil {
                presenceSource = nil
            }
            if didLock {
                didLock = false
            }
        } else if serialState != nil {
            serialState = nil
        }
    }

    private func handleSerialState(_ state: Bool?) {
        let previous = serialState
        if previous != state {
            serialState = state
        }
        guard config.presenceMode == .serial, let state else { return }

        if state {
            lastSeen = Date()
            lastSeenName = "手机"
            if presenceSource != .serial {
                presenceSource = .serial
            }
            if didLock {
                didLock = false
            }
            if previous != true {
                Self.log.info("ESP32 报告手机已连接")
            }
        } else {
            if lastSeen == nil {
                startedAt = Date()
            }
            if previous != false {
                Self.log.info("ESP32 报告手机已断开")
            }
        }
    }

    private func resetPresence() {
        lastSeen = nil
        lastSeenName = nil
        lastRSSI = 0
        if presenceSource != nil {
            presenceSource = nil
        }
        if didLock {
            didLock = false
        }
        lastLockAt = nil
        startedAt = Date()
    }

    private func targetSnapshot() -> String {
        "\(config.presenceMode.rawValue)|\(config.serialPort)|\(config.deviceName)|\(config.deviceUUID)|\(config.matchMode.rawValue)"
    }
}
