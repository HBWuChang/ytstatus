import Foundation

struct ConnectedDevice {
    let name: String
    let address: String
}

/// 通过 system_profiler 读取系统当前已连接的蓝牙设备（经典蓝牙 + BLE）。
/// CoreBluetooth 的被动扫描看不到已连接设备，因为它们通常停止广播。
enum ConnectedProbe {
    static func fetch() -> [ConnectedDevice] {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/sbin/system_profiler")
        process.arguments = ["-json", "SPBluetoothDataType"]

        let output = Pipe()
        process.standardOutput = output
        process.standardError = Pipe()

        do {
            try process.run()
            process.waitUntilExit()
        } catch {
            return []
        }

        guard process.terminationStatus == 0 else { return [] }

        let data = output.fileHandleForReading.readDataToEndOfFile()
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let sections = root["SPBluetoothDataType"] as? [[String: Any]]
        else {
            return []
        }

        var devices: [ConnectedDevice] = []

        for section in sections {
            for entry in connectedEntries(in: section["device_connected"]) {
                for (name, value) in entry {
                    let details = value as? [String: Any]
                    let address = details?["device_address"] as? String ?? ""
                    devices.append(ConnectedDevice(name: name, address: address))
                }
            }
        }

        return devices
    }

    private static func connectedEntries(in value: Any?) -> [[String: Any]] {
        if let entries = value as? [[String: Any]] {
            return entries
        }
        if let entry = value as? [String: Any] {
            return [entry]
        }
        return []
    }
}
