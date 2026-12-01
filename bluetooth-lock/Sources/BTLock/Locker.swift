import Foundation
import AppKit
import ApplicationServices
import os

enum Locker {
    private static let log = Logger(subsystem: "com.hbwuchang.btlock", category: "lock")

    private static let cgSessionPath =
        "/System/Library/CoreServices/Menu Extras/User.menu/Contents/Resources/CGSession"

    /// 返回可展示给用户的执行结果。
    @discardableResult
    static func lock(method: LockMethod = .auto) -> String {
        switch method {
        case .auto:
            if hasCGSession() {
                return runCGSession()
            }
            if AXIsProcessTrusted() {
                return postLockShortcut()
            }
            log.warning("未授予辅助功能权限，退回关闭显示器")
            return displaySleep()

        case .shortcut:
            if AXIsProcessTrusted() {
                return postLockShortcut()
            }
            log.warning("未授予辅助功能权限，退回关闭显示器")
            return displaySleep()

        case .displaySleep:
            return displaySleep()

        case .screenSaver:
            return startScreenSaver()
        }
    }

    static var isAccessibilityTrusted: Bool {
        AXIsProcessTrusted()
    }

    static func requestAccessibility() {
        let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        AXIsProcessTrustedWithOptions(options)
    }

    // MARK: - 具体实现

    private static func hasCGSession() -> Bool {
        FileManager.default.isExecutableFile(atPath: cgSessionPath)
    }

    private static func runCGSession() -> String {
        runProcess(cgSessionPath, ["-suspend"], result: "已锁定屏幕（CGSession）")
    }

    private static func postLockShortcut() -> String {
        guard let source = CGEventSource(stateID: .hidSystemState),
              let down = CGEvent(keyboardEventSource: source, virtualKey: 0x0C, keyDown: true),
              let up = CGEvent(keyboardEventSource: source, virtualKey: 0x0C, keyDown: false)
        else {
            log.error("无法创建键盘事件，退回关闭显示器")
            return displaySleep()
        }

        down.flags = [.maskCommand, .maskControl]
        up.flags = [.maskCommand, .maskControl]
        down.post(tap: .cghidEventTap)
        up.post(tap: .cghidEventTap)
        log.info("已发送 ⌃⌘Q")
        return "已发送锁定快捷键 ⌃⌘Q"
    }

    private static func displaySleep() -> String {
        runProcess("/usr/bin/pmset", ["displaysleepnow"], result: "已请求关闭显示器")
    }

    private static func startScreenSaver() -> String {
        runProcess("/usr/bin/open", ["-a", "/System/Library/CoreServices/ScreenSaverEngine.app"],
                   result: "已启动屏保")
    }

    @discardableResult
    private static func runProcess(_ path: String, _ args: [String], result: String) -> String {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: path)
        process.arguments = args
        process.standardOutput = Pipe()
        process.standardError = Pipe()

        do {
            try process.run()
            process.waitUntilExit()
        } catch {
            log.error("执行 \(path, privacy: .public) 失败: \(error.localizedDescription, privacy: .public)")
            return "执行失败：\(error.localizedDescription)"
        }

        log.info("执行 \(path, privacy: .public) \(args.joined(separator: " "), privacy: .public)")
        return result
    }
}
