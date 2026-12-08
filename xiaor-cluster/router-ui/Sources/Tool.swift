import Foundation

/// 跑一条远端命令，逐行回调 stdout，结束时给退出码。
enum Tool {
    static let sshHost = Agentctl.host

    @discardableResult
    static func ssh(
        _ script: String,
        stdinText: String? = nil,
        onLine: @MainActor @escaping (String) -> Void,
        onExit: @MainActor @escaping (Int32, String) -> Void
    ) -> Process {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/ssh")
        p.arguments = [
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
            // 复用底层连接：一次握手约 240ms，复用后每次约 25ms
            "-o", "ControlMaster=auto",
            "-o", "ControlPath=/tmp/router-ssh-%h-%p",
            "-o", "ControlPersist=300",
            sshHost,
            "bash -lc \(q(script))",
        ]
        let out = Pipe(), err = Pipe()
        p.standardOutput = out
        p.standardError = err
        p.standardInput = stdinText == nil ? FileHandle.nullDevice : Pipe()

        // 必须强持有 self：handler 由 handle 保留，LinePump 本身没人持有。
        let outPump = LinePump(out.fileHandleForReading) { line in
            Task { @MainActor in onLine(line) }
        }
        final class Box: @unchecked Sendable { var s = "" }
        let box = Box()
        let errPump = LinePump(err.fileHandleForReading) { line in box.s += line + "\n" }

        p.terminationHandler = { proc in
            // 进程退出时管道里可能还有没读出来的数据。直接回调会把 JSON 尾部丢掉
            // （表现为 "Unexpected end of file"，会话读出来是空的），所以先排干再回调。
            let rest = outPump.drain()
            if !rest.isEmpty { Task { @MainActor in onLine(rest) } }
            _ = errPump.drain()
            let code = proc.terminationStatus
            let msg = box.s
            Task { @MainActor in onExit(code, msg) }
        }

        do {
            try p.run()
        } catch {
            Task { @MainActor in onExit(-1, "无法启动 ssh: \(error.localizedDescription)") }
            return p
        }
        if let text = stdinText, let pipe = p.standardInput as? Pipe {
            pipe.fileHandleForWriting.write(Data(text.utf8))
            try? pipe.fileHandleForWriting.close()
        }
        return p
    }

    /// 一次性拿全部输出，适合状态查询这种小命令。
    /// 这里不走 ssh() 的逐行回调：onLine/onExit 都是异步派发到主线程的，
    /// 谁先到不保证，onExit 先到就会丢掉 JSON 尾部（表现为 "Unexpected end of file"、会话读出来是空的）。
    /// 改成同步读管道：读到 EOF 再取退出码，顺序一定是完整的。
    static func collect(_ script: String, timeout: TimeInterval = 40,
                        stdinText: String? = nil) async -> (Int32, String) {
        await withCheckedContinuation { cont in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/ssh")
            p.arguments = [
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10",
                "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=4",
                "-o", "ControlMaster=auto",
                "-o", "ControlPath=/tmp/router-ssh-%h-%p",
                "-o", "ControlPersist=300",
                sshHost,
                "bash -lc \(q(script))",
            ]
            let out = Pipe(), err = Pipe()
            p.standardOutput = out
            p.standardError = err
            let inPipe: Pipe? = stdinText == nil ? nil : Pipe()
            p.standardInput = inPipe ?? FileHandle.nullDevice

            let guardLock = NSLock()
            var finished = false
            func finish(_ code: Int32, _ text: String) {
                guardLock.lock()
                let done = finished
                finished = true
                guardLock.unlock()
                if done { return }
                cont.resume(returning: (code, text))
            }

            DispatchQueue.global(qos: .userInitiated).async {
                do { try p.run() } catch {
                    finish(-1, "无法启动 ssh: \(error.localizedDescription)")
                    return
                }
                if let text = stdinText, let pipe = inPipe {
                    pipe.fileHandleForWriting.write(Data(text.utf8))
                    try? pipe.fileHandleForWriting.close()
                }
                let killer = DispatchWorkItem { if p.isRunning { p.terminate() } }
                DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: killer)
                let data = out.fileHandleForReading.readDataToEndOfFile()
                let errData = err.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                killer.cancel()
                let text = String(data: data, encoding: .utf8) ?? ""
                let errText = String(data: errData, encoding: .utf8) ?? ""
                finish(p.terminationStatus, text.isEmpty ? errText : text)
            }
        }
    }

    /// 传一个本地文件到远端，返回是否成功。
    static func scp(_ local: String, _ dest: String) async -> Bool {
        await withCheckedContinuation { cont in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/scp")
            p.arguments = ["-q", "-o", "BatchMode=yes", local, dest]
            p.standardError = FileHandle.nullDevice
            p.terminationHandler = { proc in
                cont.resume(returning: proc.terminationStatus == 0)
            }
            do { try p.run() } catch { cont.resume(returning: false) }
        }
    }

    /// 整个目录传到远端（用于导入 skill 目录）。
    static func scpDir(_ local: String, _ dest: String) async -> Bool {
        await withCheckedContinuation { cont in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/scp")
            p.arguments = ["-q", "-r", "-o", "BatchMode=yes", local, dest]
            p.standardError = FileHandle.nullDevice
            p.terminationHandler = { proc in
                cont.resume(returning: proc.terminationStatus == 0)
            }
            do { try p.run() } catch { cont.resume(returning: false) }
        }
    }

    static func q(_ s: String) -> String {
        "'" + s.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }
}

/// 把文件句柄按行切开，边到边回调。
final class LinePump: @unchecked Sendable {
    private let forReading: FileHandle
    private let sink: @Sendable (String) -> Void
    private let lock = NSLock()
    private var buf = Data()

    init(_ handle: FileHandle, onLine: @escaping @Sendable (String) -> Void) {
        forReading = handle
        sink = onLine
        handle.readabilityHandler = { h in
            let d = h.availableData
            if d.isEmpty {
                h.readabilityHandler = nil
                self.flush()
                return
            }
            self.lock.lock()
            self.buf.append(d)
            var lines: [String] = []
            while let idx = self.buf.firstIndex(of: 0x0A) {
                let sub = self.buf[self.buf.startIndex..<idx]
                if let s = String(data: sub, encoding: .utf8) { lines.append(s) }
                self.buf.removeSubrange(self.buf.startIndex...idx)
            }
            self.lock.unlock()
            for l in lines { self.sink(l) }
        }
    }

    private func flush() {
        lock.lock()
        let rest = buf
        buf = Data()
        lock.unlock()
        if !rest.isEmpty, let s = String(data: rest, encoding: .utf8) { sink(s) }
    }

    /// 进程退出后调用：停掉异步读取，把管道里剩下的全部读出来并返回。
    func drain() -> String {
        forReading.readabilityHandler = nil
        var all = Data()
        lock.lock(); all.append(buf); buf = Data(); lock.unlock()
        if let d = try? forReading.readToEnd() { all.append(d) }
        return String(data: all, encoding: .utf8) ?? ""
    }
}
