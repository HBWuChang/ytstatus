import Foundation
import os

enum SerialPorts {
    static func available() -> [String] {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: "/dev")) ?? []
        return names
            .filter { name in
                guard name.hasPrefix("cu.") else { return false }
                return name.contains("usbmodem")
                    || name.contains("usbserial")
                    || name.contains("wchusbserial")
                    || name.contains("SLAB_USBtoUART")
            }
            .sorted()
            .map { "/dev/\($0)" }
    }
}

/// 读取 ESP32 USB 串口，解析 `STATE CONNECTED` / `STATE DISCONNECTED`。
final class SerialMonitor {
    private static let log = Logger(subsystem: "com.hbwuchang.btlock", category: "serial")

    var onOpenChange: ((Bool, String?) -> Void)?
    var onStateChange: ((Bool?) -> Void)?
    var onLine: ((String) -> Void)?

    private let queue = DispatchQueue(label: "com.hbwuchang.btlock.serial")
    private var fd: Int32 = -1
    private var source: DispatchSourceRead?
    private var heartbeat: DispatchSourceTimer?
    private var buffer = Data()
    private var path = ""
    private var shouldRun = false
    private var generation = 0
    private var lastOpen = false
    private var lastError: String?

    func configure(path: String) {
        let newPath = path.trimmingCharacters(in: .whitespacesAndNewlines)
        queue.async {
            guard newPath != self.path || !self.shouldRun else { return }
            self.generation += 1
            let generation = self.generation
            self.stopLocked()
            self.path = newPath
            self.shouldRun = !newPath.isEmpty
            if self.shouldRun {
                self.openLocked(generation: generation)
            }
        }
    }

    func send(_ command: String) {
        queue.async { self.sendLocked(command) }
    }

    func reconnect() {
        queue.async {
            guard self.shouldRun else { return }
            self.generation += 1
            let generation = self.generation
            self.stopLocked()
            self.openLocked(generation: generation)
        }
    }

    // MARK: - 串口生命周期

    private func openLocked(generation: Int) {
        guard shouldRun, fd < 0 else { return }

        let descriptor = open(path, O_RDWR | O_NOCTTY | O_NONBLOCK)
        guard descriptor >= 0 else {
            reportOpen(false, "打开失败：\(String(cString: strerror(errno)))")
            scheduleRetry(generation)
            return
        }

        configureTermios(descriptor)
        fd = descriptor
        buffer.removeAll(keepingCapacity: true)

        let readSource = DispatchSource.makeReadSource(fileDescriptor: descriptor, queue: queue)
        readSource.setEventHandler { [weak self] in self?.readLocked() }
        readSource.setCancelHandler {}
        source = readSource
        readSource.resume()

        Self.log.info("串口已打开 \(self.path, privacy: .public)")
        reportOpen(true, nil)
        notifyState(nil)
        sendLocked("STATUS\n")
        startHeartbeat()
    }

    private func stopLocked() {
        heartbeat?.cancel()
        heartbeat = nil
        source?.cancel()
        source = nil
        if fd >= 0 {
            close(fd)
            fd = -1
        }
        buffer.removeAll(keepingCapacity: true)
        reportOpen(false, nil)
        notifyState(nil)
    }

    private func closeLocked(reason: String) {
        guard fd >= 0 || source != nil else { return }
        Self.log.warning("串口断开：\(reason, privacy: .public)")
        stopLocked()
        if shouldRun {
            lastError = reason
            reportOpen(false, reason)
            scheduleRetry(generation)
        }
    }

    private func scheduleRetry(_ generation: Int) {
        queue.asyncAfter(deadline: .now() + 2) { [weak self] in
            guard let self, self.shouldRun, self.fd < 0, self.generation == generation else { return }
            self.openLocked(generation: generation)
        }
    }

    private func startHeartbeat() {
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 10, repeating: 10)
        timer.setEventHandler { [weak self] in self?.sendLocked("STATUS\n") }
        timer.resume()
        heartbeat = timer
    }

    // MARK: - 读写

    private func readLocked() {
        guard fd >= 0 else { return }

        var bytes = [UInt8](repeating: 0, count: 4096)
        let count = bytes.withUnsafeMutableBytes { buffer in
            read(fd, buffer.baseAddress, buffer.count)
        }

        if count > 0 {
            consume(Data(bytes[0..<count]))
            return
        }

        if count == 0 {
            closeLocked(reason: "设备已断开")
            return
        }

        if errno == EAGAIN || errno == EWOULDBLOCK {
            return
        }

        closeLocked(reason: String(cString: strerror(errno)))
    }

    private func sendLocked(_ command: String) {
        guard fd >= 0, let data = command.data(using: .utf8) else { return }
        _ = data.withUnsafeBytes { buffer in
            write(fd, buffer.baseAddress, buffer.count)
        }
    }

    private func consume(_ data: Data) {
        buffer.append(data)

        while let newline = buffer.firstIndex(of: 0x0A) {
            let lineData = buffer[buffer.startIndex..<newline]
            buffer.removeSubrange(buffer.startIndex...newline)

            let line = String(decoding: lineData, as: UTF8.self)
                .trimmingCharacters(in: .whitespacesAndNewlines)
            guard !line.isEmpty else { continue }

            let isProtocolLine = line.hasPrefix("STATE ") || line.hasPrefix("EVENT ")
                || line.hasPrefix("BOOT ") || line.hasPrefix("OK ")
                || line.hasPrefix("ERR ") || line == "PONG"
            guard isProtocolLine else { continue }

            DispatchQueue.main.async { [weak self] in
                self?.onLine?(line)
            }

            if line == "STATE CONNECTED" || line == "EVENT CONNECT" {
                notifyState(true)
            } else if line == "STATE DISCONNECTED" || line.hasPrefix("EVENT DISCONNECT") {
                notifyState(false)
            }
        }

        if buffer.count > 32 * 1024 {
            buffer.removeAll(keepingCapacity: true)
        }
    }

    private func notifyState(_ connected: Bool?) {
        DispatchQueue.main.async { [weak self] in
            self?.onStateChange?(connected)
        }
    }

    private func reportOpen(_ open: Bool, _ error: String?) {
        if open == lastOpen, error == lastError {
            return
        }
        lastOpen = open
        lastError = error

        DispatchQueue.main.async { [weak self] in
            self?.onOpenChange?(open, error)
        }
    }

    // MARK: - termios

    private func configureTermios(_ descriptor: Int32) {
        var options = termios()
        guard tcgetattr(descriptor, &options) == 0 else { return }

        cfmakeraw(&options)
        cfsetspeed(&options, speed_t(B115200))
        options.c_cflag |= tcflag_t(CLOCAL | CREAD)
        options.c_cflag &= ~tcflag_t(CSTOPB)
        options.c_cflag &= ~tcflag_t(PARENB)
        options.c_cflag &= ~tcflag_t(CSIZE)
        options.c_cflag |= tcflag_t(CS8)
        options.c_cflag &= ~tcflag_t(CRTSCTS)
        options.c_cc.16 = 0 // VMIN
        options.c_cc.17 = 0 // VTIME

        tcsetattr(descriptor, TCSANOW, &options)
        tcflush(descriptor, TCIFLUSH)
    }
}
