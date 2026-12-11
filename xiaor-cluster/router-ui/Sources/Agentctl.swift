import Foundation

/// 远端 agentctl 的调用封装。所有读操作一次 ssh 拿 JSON，
/// 发消息走长连接流式读取。
enum Agentctl {
    static let host = ProcessInfo.processInfo.environment["XIAOR_HUB_SSH"] ?? "your-hub-host"
    static let bin = "python3 -u $HOME/opt/bin/agentctl"

    /// 远端统一环境
    static var env: String {
        """
        export PATH=$HOME/opt/bin:$HOME/opt/node/bin:$HOME/.npm-global/bin:$PATH
        """
    }

    // MARK: 读

    static func json<T: Decodable>(_ type: T.Type, _ sub: String) async -> T? {
        let (code, out) = await Tool.collect(env + "\n" + "\(bin) \(sub)")
        guard code == 0 else {
            FileHandle.standardError.write(Data("[json fail] \(sub) code=\(code): \(out.prefix(300))\n".utf8))
            return nil
        }
        guard let d = out.data(using: .utf8) else { return nil }
        do { return try JSONDecoder().decode(T.self, from: d) }
        catch {
            FileHandle.standardError.write(Data("[json decode] \(sub): \(error)\n head=\(out.prefix(200))\n".utf8))
            return nil
        }
    }

    static func targets() async -> [Target] {
        await json([Target].self, "targets") ?? []
    }

    static func sessions(_ target: String) async -> [SessionMeta] {
        await json([SessionMeta].self, "sessions \(q(target))") ?? []
    }

    static func transcript(_ target: String, _ sid: String, job: String? = nil) async -> Transcript? {
        let suffix = job.map { " --job " + q($0) } ?? ""
        return await json(Transcript.self, "transcript \(q(target)) \(q(sid)) 1500\(suffix)")
    }

    static func todos(_ target: String) async -> TodosPayload? {
        await json(TodosPayload.self, "todos \(q(target))")
    }

    // MARK: 写

    /// 上传本地文件到中心机的 /data/agents/upload/，返回远端路径。
    static func upload(_ local: URL) async -> String? {
        let stamp = Int(Date().timeIntervalSince1970)
        let id = UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(12)
        let safe = local.lastPathComponent.replacingOccurrences(
            of: "[^A-Za-z0-9._一-鿿-]+", with: "_", options: .regularExpression)
        let remote = "/data/agents/upload/\(stamp)-\(id)-\(safe)"
        let (code, out) = await Tool.collect(
            "mkdir -p /data/agents/upload && echo ok", timeout: 15)
        guard code == 0, out.contains("ok") else { return nil }
        let ok = await Tool.scp(local.path, "\(host):\(remote)")
        return ok ? remote : nil
    }

    /// 发一条消息，流式回调（原始 JSON 行）。
    @discardableResult
    static func send(
        target: String,
        prompt: String,
        model: String?,
        resume: String?,
        fork: Bool = false,
        images: [String],
        onLine: @MainActor @escaping (String) -> Void,
        onExit: @MainActor @escaping (Int32, String) -> Void
    ) -> Process {
        var cmd = "\(bin) send \(q(target))"
        if let m = model, !m.isEmpty { cmd += " --model \(q(m))" }
        if let r = resume, !r.isEmpty {
            cmd += " --resume \(q(r))"
            if fork { cmd += " --fork" }
        }
        if !images.isEmpty { cmd += " --images \(q(images.joined(separator: ",")))" }
        return Tool.ssh(env + "\n" + cmd,
                        stdinText: prompt + "\n",
                        onLine: onLine,
                        onExit: onExit)
    }

    static func q(_ s: String) -> String {
        "'" + s.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }
}

// MARK: - worker 管理 / 心跳 / 配置

extension Agentctl {
    static func newWorker(_ name: String, kind: String, base: String = "main") async -> (Bool, String) {
        let (code, out) = await Tool.collect(env + "\n" + "\(bin) newworker \(q(name)) \(q(kind)) \(q(base))")
        guard let d = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        let ok = o["ok"] as? Bool ?? false
        let msg = (o["error"] as? String) ?? (o["out"] as? String) ?? ""
        return (ok, msg)
    }

    static func deleteWorker(_ name: String, force: Bool = false) async -> (Bool, String) {
        let extra = force ? " --force" : ""
        let (code, out) = await Tool.collect(env + "\n" + "\(bin) delworker \(q(name))\(extra)")
        guard let d = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        let ok = o["ok"] as? Bool ?? false
        var msg = (o["error"] as? String) ?? ""
        if let files = o["files"] as? [String], !files.isEmpty {
            msg += "\n" + files.joined(separator: "\n")
        }
        return (ok, msg)
    }

    static func heartbeat() async -> HeartbeatPayload {
        await json(HeartbeatPayload.self, "heartbeat") ?? HeartbeatPayload(rows: [], idleWorkers: 0)
    }

    static func workerConfig(_ name: String) async -> WorkerConfig? {
        await json(WorkerConfig.self, "config get \(q(name))")
    }

    static func addSkill(_ worker: String, _ name: String, _ desc: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config skill-add \(q(worker)) \(q(name)) \(q(desc))")
        return code == 0 && out.contains("\"ok\": true")
    }

    static func deleteSkill(_ worker: String, _ dir: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config skill-del \(q(worker)) \(q(dir))")
        return code == 0 && out.contains("\"ok\": true")
    }

    static func addMCP(_ worker: String, name: String, spec: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config mcp-add \(q(worker)) \(q(name)) \(q(spec))")
        return code == 0 && out.contains("\"ok\": true")
    }

    static func deleteMCP(_ worker: String, _ name: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config mcp-del \(q(worker)) \(q(name))")
        return code == 0 && out.contains("\"ok\": true")
    }

    static func deleteSession(_ target: String, _ sid: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) delsession \(q(target)) \(q(sid))")
        return code == 0 && out.contains("\"ok\": true")
    }

    static func setModel(_ worker: String, _ model: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config model \(q(worker)) \(q(model))")
        return code == 0 && out.contains("\"ok\": true")
    }

    /// 暂停或恢复 worker 的自动定时/事件调度（对应 workers/<名>/sched/PAUSE）。
    static func setSchedule(_ worker: String, paused: Bool, reason: String? = nil) async -> (Bool, String) {
        let op = paused ? "pause" : "resume"
        var cmd = "\(bin) schedule \(op) \(q(worker))"
        if paused, let r = reason, !r.isEmpty {
            cmd += " --reason \(q(r))"
        }
        let (code, out) = await Tool.collect(env + "\n" + cmd, timeout: 20)
        if let line = out.split(separator: "\n").last(where: { $0.hasPrefix("{") }),
           let d = String(line).data(using: .utf8),
           let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
            let ok = o["ok"] as? Bool ?? false
            let err = o["error"] as? String ?? ""
            return (ok, err)
        }
        return (false, code == 0 ? "没有返回" : String(out.prefix(200)))
    }
}

// MARK: - 命令清单 / 回退 / 旁支

struct CmdItem: Codable, Hashable, Identifiable {
    var name: String
    var description: String
    var id: String { name }
}

struct CommandSet: Codable {
    var target: String
    var kind: String
    var builtin: [CmdItem]
    var skills: [CmdItem]
    var plugins: [CmdItem]
}

struct Checkpoint: Codable, Hashable, Identifiable {
    var index: Int
    var line: Int
    var text: String
    var ts: String
    var id: Int { index }
}

struct CheckpointList: Codable {
    var sid: String
    var checkpoints: [Checkpoint]
}

struct RewindResult: Codable {
    var ok: Bool
    var old_sid: String?
    var sid: String?
    var rewound_to: Int?
    var kept_turns: Int?
    var dropped_turns: Int?
    var error: String?

    enum CodingKeys: String, CodingKey {
        case ok, sid, error
        case old_sid = "old_sid"
        case rewound_to = "rewound_to"
        case kept_turns = "kept_turns"
        case dropped_turns = "dropped_turns"
    }
}

extension Agentctl {
    static func commands(_ target: String) async -> CommandSet? {
        await json(CommandSet.self, "commands \(q(target))")
    }

    static func checkpoints(_ target: String, _ sid: String) async -> [Checkpoint] {
        await json(CheckpointList.self, "checkpoints \(q(target)) \(q(sid))")?.checkpoints ?? []
    }

    static func rewind(_ target: String, _ sid: String, to index: Int) async -> RewindResult? {
        await json(RewindResult.self, "rewind \(q(target)) \(q(sid)) \(index)")
    }

    /// 从第 index 个用户输入处分叉，保留到那一条为止。
    static func forkAt(_ target: String, _ sid: String, at index: Int) async -> RewindResult? {
        await json(RewindResult.self, "forkat \(q(target)) \(q(sid)) \(index)")
    }

    /// 旁支提问。keep = true 时保留会话副本（subtask），否则跑完删掉（btw）。
    @discardableResult
    static func side(
        target: String, sid: String, question: String, keep: Bool,
        onLine: @MainActor @escaping (String) -> Void,
        onExit: @MainActor @escaping (Int32, String) -> Void
    ) -> Process {
        let flag = keep ? " --keep" : ""
        return Tool.ssh(env + "\n" + "\(bin) side \(q(target)) \(q(sid)) \(q(question))\(flag)",
                        onLine: onLine, onExit: onExit)
    }
}

// MARK: - 后台任务（脱离 ssh）与权限档位

struct EvolveAlert: Codable, Identifiable {
    var id: String
    var ts: String?
    var kind: String?
    var level: String?
    var title: String?
    var body: String?
    var acked: Bool?
    var ackedAt: String?

    enum CodingKeys: String, CodingKey {
        case id, ts, kind, level, title, body, acked
        case ackedAt = "acked_at"
    }
}

/// 切换目标/会话要用的全部数据，一次 ssh 拿齐。
struct Overview: Codable {
    var target: String
    var sessions: [SessionMeta]?
    var commands: CommandSet?
    var todos: TodosPayload?
    var config: WorkerConfig?
    var jobs: [JobRow]?
    var evolveAlerts: [EvolveAlert]?

    enum CodingKeys: String, CodingKey {
        case target, sessions, commands, todos, config, jobs
        case evolveAlerts = "evolve_alerts"
    }
}

struct JobStartResult: Codable {
    var ok: Bool
    var job: String?
    var error: String?
    var offset: Int?
    var injected: Bool?        // 这段会话已有任务在跑，消息直接插进了它
}

struct BgTask: Codable, Hashable, Identifiable {
    var id: String
    var path: String
    var size: Int
    var done: Bool
    var tail: String
}

struct TailResult: Codable {
    var state: String          // running / done / failed / cancelled
    var offset: Int
    var lines: [String]
    var more: Bool?
    var err: String?
    var exit: String?
    var lastTs: String?        // 最后一条事件的 ISO 8601 时间戳
    var idle: Bool?            // 这一轮答完了，进程留着等后台命令；发消息会直接插进去
    var bgTasks: [BgTask]?     // 这个任务关联的后台命令

    enum CodingKeys: String, CodingKey {
        case state, offset, lines, more, err, exit, idle
        case lastTs = "last_ts"
        case bgTasks = "bg_tasks"
    }
}

struct JobRow: Codable, Hashable, Identifiable {
    var id: String
    var target: String?
    var state: String
    var started: Double?
    var resume: String?
    var sid: String?           // 任务实际写入的会话；同一 worker 的多个任务靠它区分
    var initiator: String?     // user / router / cron / weclaw
}

/// 权限档位：取值和 claude --permission-mode 一致，界面文字在这里统一维护。
enum PermMode: String, CaseIterable, Identifiable {
    case bypassPermissions, acceptEdits, auto, dontAsk, manual, plan
    var id: String { rawValue }

    var label: String {
        switch self {
        case .bypassPermissions: return "Bypass permissions"
        case .acceptEdits: return "自动接受编辑"
        case .auto: return "Auto"
        case .dontAsk: return "不询问"
        case .manual: return "每次询问（自动拒绝）"
        case .plan: return "计划模式"
        }
    }

    var hint: String {
        switch self {
        case .bypassPermissions: return "所有操作直接执行，不做任何确认"
        case .acceptEdits: return "工作目录内的改动自动通过，其余需要确认的操作被拒绝"
        case .auto: return "由模型判断哪些操作需要确认"
        case .dontAsk: return "不弹确认，没有预先放行的操作一律拒绝"
        case .manual: return "需要确认的操作一律拒绝（-p 模式下没有人能点允许）"
        case .plan: return "只读和规划，不允许改动文件系统"
        }
    }
}

extension Agentctl {
    /// 启动一个脱离 ssh 的后台任务，立刻返回任务号。
    static func startJob(
        target: String, prompt: String, model: String?, resume: String?,
        fork: Bool, images: [String]
    ) async -> JobStartResult {
        var cmd = "\(bin) start \(q(target))"
        if let m = model, !m.isEmpty { cmd += " --model \(q(m))" }
        if let r = resume, !r.isEmpty {
            cmd += " --resume \(q(r))"
            if fork { cmd += " --fork" }
        }
        if !images.isEmpty { cmd += " --images \(q(images.joined(separator: ",")))" }
        // prompt 走 base64 管道：Tool.collect 不带 stdin，也避开引号转义
        let b64 = Data(prompt.utf8).base64EncodedString()
        let (code, out) = await Tool.collect(env + "\n" + "echo \(b64) | base64 -d | \(cmd)", timeout: 30)
        // start 在 busy 时退出码为 1 但仍有 JSON，所以不看退出码，取最后一行 JSON
        if let line = out.split(separator: "\n").last(where: { $0.hasPrefix("{") }),
           let d = String(line).data(using: .utf8),
           let r = try? JSONDecoder().decode(JobStartResult.self, from: d) {
            return r
        }
        return JobStartResult(ok: false, job: nil,
                              error: code == 0 ? "没有返回" : String(out.prefix(300)))
    }

    /// 取任务从某个字节偏移之后的新增事件。
    static func tail(_ job: String, from offset: Int) async -> TailResult? {
        await json(TailResult.self, "tail \(q(job)) --from \(offset)")
    }

    /// 取消任务：远端杀掉整个进程组。
    static func cancel(_ job: String) async -> Bool {
        let (_, out) = await Tool.collect(env + "\n" + "\(bin) cancel \(q(job))", timeout: 20)
        return out.contains("\"ok\": true")
    }

    /// 任务正在跑时插一句话：直接写进那个进程的 stdin，它会在这一轮里接着处理（steering）。
    static func inject(_ job: String, text: String) async -> (Bool, String) {
        let (_, out) = await Tool.collect(env + "\n" + "\(bin) inject \(q(job))",
                                          timeout: 20, stdinText: text)
        if let d = out.data(using: .utf8),
           let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
            let ok = o["ok"] as? Bool ?? false
            return (ok, o["error"] as? String ?? "")
        }
        return (false, out.isEmpty ? "没有返回" : String(out.prefix(200)))
    }

    /// 某个目标最近的任务，应用重新连上时用来找正在跑的。
    static func jobs(_ target: String) async -> [JobRow] {
        await json([JobRow].self, "jobs \(q(target))") ?? []
    }

    static func overview(_ target: String) async -> Overview? {
        await json(Overview.self, "overview \(q(target))")
    }

    static func setPerm(_ worker: String, _ mode: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config perm \(q(worker)) \(q(mode))")
        return code == 0 && out.contains("\"ok\": true")
    }

    static func setEffort(_ worker: String, _ level: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config effort \(q(worker)) \(q(level))")
        return code == 0 && (out.contains("\"ok\": true") || out.contains("\"ok\":true"))
    }

    // MARK: 设置窗口用的写操作

    static func renameWorker(_ old: String, _ new: String) async -> (Bool, String) {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) renameworker \(q(old)) \(q(new))", timeout: 60)
        guard let d = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        return (o["ok"] as? Bool ?? false, (o["error"] as? String) ?? "")
    }

    static func setPrompt(_ target: String, _ text: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config prompt \(q(target))", stdinText: text)
        return code == 0 && out.contains("\"ok\": true")
    }

    static func setStyle(_ target: String, _ style: String) async -> Bool {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config style \(q(target)) \(q(style))")
        return code == 0 && out.contains("\"ok\": true")
    }

    /// 写 base 和 key；key 走 stdin，不出现在命令行里。
    static func setAPI(_ target: String, base: String, key: String) async -> (Bool, String) {
        let spec = ["base": base, "key": key]
        guard let d = try? JSONSerialization.data(withJSONObject: spec),
              let json = String(data: d, encoding: .utf8) else { return (false, "参数错误") }
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config api \(q(target))", timeout: 30, stdinText: json)
        guard let od = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: od) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        return (o["ok"] as? Bool ?? false, (o["error"] as? String) ?? "")
    }

    /// 用该目标自己的 key 发一句最短的话，验证能不能通。
    static func apiTest(_ target: String) async -> (Bool, String) {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config api-test \(q(target))", timeout: 180)
        guard let d = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        return (o["ok"] as? Bool ?? false, (o["msg"] as? String) ?? "")
    }

    static func skillText(_ target: String, _ skill: String) async -> String? {
        guard let d = await json(SkillText.self, "config skill-get \(q(target)) \(q(skill))") else { return nil }
        return d.text
    }

    static func saveSkill(_ target: String, _ text: String) async -> (Bool, String) {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config skill-save \(q(target))", stdinText: text)
        guard let d = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        return (o["ok"] as? Bool ?? false, (o["error"] as? String) ?? (o["skill"] as? String) ?? "")
    }

    /// 让这个 worker 自己起草一份 SKILL.md（不落盘，先在界面里给用户看）。
    static func generateSkill(_ target: String, _ desc: String) async -> (Bool, String) {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config skill-gen \(q(target)) \(q(desc))", timeout: 300)
        guard let d = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        let ok = o["ok"] as? Bool ?? false
        return (ok, (o["text"] as? String) ?? (o["error"] as? String) ?? "")
    }

    static func importSkill(_ target: String, _ remoteDir: String) async -> (Bool, String) {
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config skill-import \(q(target)) \(q(remoteDir))", timeout: 60)
        guard let d = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        return (o["ok"] as? Bool ?? false, (o["error"] as? String) ?? (o["skill"] as? String) ?? "")
    }

    static func saveMCP(_ target: String, spec: [String: Any]) async -> (Bool, String) {
        guard let d = try? JSONSerialization.data(withJSONObject: spec),
              let json = String(data: d, encoding: .utf8) else { return (false, "参数错误") }
        let (code, out) = await Tool.collect(
            env + "\n" + "\(bin) config mcp-save \(q(target))", stdinText: json)
        guard let od = out.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: od) as? [String: Any] else {
            return (false, code == 0 ? "没有返回" : out)
        }
        return (o["ok"] as? Bool ?? false, (o["error"] as? String) ?? (o["name"] as? String) ?? "")
    }

    static func mcpCheck(_ target: String) async -> String {
        guard let d = await json(MCPCheck.self, "config mcp-check \(q(target))") else { return "检查失败" }
        return d.out ?? d.err ?? ""
    }
}

struct SkillText: Codable {
    var ok: Bool
    var text: String?
}

struct MCPCheck: Codable {
    var ok: Bool
    var out: String?
    var err: String?
}
