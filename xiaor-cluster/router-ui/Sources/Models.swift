import Foundation

// MARK: - 远端数据模型（与 agentctl 的 JSON 对齐）

struct SessionMeta: Codable, Hashable, Identifiable {
    var id: String
    var title: String
    var turns: Int
    var tokens: Int
    var percent: Double
    var model: String
    var mtime: Double
    var last: String
    var rewoundFrom: String?   // 这段是从哪段会话回退出来的
    var initiator: String?     // user / router / cron / weclaw

    enum CodingKeys: String, CodingKey {
        case id, title, turns, tokens, percent, model, mtime, last
        case rewoundFrom = "rewound_from"
        case initiator
    }

    var updated: Date { Date(timeIntervalSince1970: mtime) }
}

struct Target: Codable, Hashable, Identifiable {
    var name: String
    var kind: String          // claude | codex
    var cwd: String
    var branch: String
    var dirty: Int
    var running: Bool
    var sessions: Int
    var latest: SessionMeta?
    var activity: Double
    var lastJob: LastJob?
    var sched: Bool?          // 是否有独立自动调度器（sched/ 目录）
    var paused: Bool?         // sched/PAUSE 是否存在（自动调度已暂停）
    var pauseNote: String?    // PAUSE 文件里的时间/原因

    enum CodingKeys: String, CodingKey {
        case name, kind, cwd, branch, dirty, running, sessions, latest, activity, lastJob
        case sched, paused
        case pauseNote = "pause_note"
    }

    var id: String { name }
    var tokens: Int { latest?.tokens ?? 0 }
    var percent: Double { latest?.percent ?? 0 }
    var lastTitle: String { latest?.title ?? "还没有会话" }
    var hasSched: Bool { sched == true }
    var isPaused: Bool { paused == true }
}

/// 某个目标最近一次任务的结局；失败了就把 stderr 摘要带给界面。
struct LastJob: Codable, Hashable {
    var id: String
    var state: String          // running / done / failed / cancelled
    var started: Double?
    var error: String?
    var exit: String?

    var failed: Bool { state == "failed" }
}

struct Todo: Codable, Hashable {
    var content: String
    var status: String
    var activeForm: String?
}

struct Block: Codable, Hashable, Identifiable {
    var id = UUID()
    var kind: String          // text | thinking | tool | result
    var text: String = ""
    var name: String?
    var error: Bool?
    var todos: [Todo]?
    var output: String? = nil  // 工具调用的结果，界面上把 result 块挂到对应的调用上

    enum CodingKeys: String, CodingKey { case kind, text, name, error, todos }
}

struct HistMsg: Codable, Hashable, Identifiable {
    var id = UUID()
    var role: String
    var blocks: [Block]
    var ts: String = ""

    enum CodingKeys: String, CodingKey { case role, blocks, ts }
}

struct TranscriptCursor: Codable {
    var answerInHistory: Bool
    var offset: Int
    var records: Set<String>
    var blocks: Set<String>
}

struct Transcript: Codable {
    var cursor: TranscriptCursor?
    var id: String
    var model: String
    var messages: [HistMsg]
    var tokens: Int
    var percent: Double
}

struct TodosPayload: Codable {
    var todos: [Todo]
    var source: String?
    var board: String
    var at: String?
}

// MARK: - 心跳

struct BeatProc: Codable, Hashable {
    var pid: Int
    var cmd: String
    var startedAgo: Int?

    enum CodingKeys: String, CodingKey {
        case pid, cmd
        case startedAgo = "started_ago"
    }
}

struct Beat: Codable, Hashable, Identifiable {
    var name: String
    var kind: String
    var state: String        // running | stuck | idle | asleep | error
    var procs: [BeatProc]
    var idleFor: Int
    var lastSession: String
    var lastLog: String
    var percent: Double
    var tokens: Int?
    var error: String?
    var job: String?

    enum CodingKeys: String, CodingKey {
        case name, kind, state, procs, percent, tokens, error, job
        case idleFor = "idle_for"
        case lastSession = "last_session"
        case lastLog = "last_log"
    }

    var id: String { name }

    var label: String {
        switch state {
        case "running": return "在跑"
        case "stuck": return "可能卡住"
        case "idle": return "空闲"
        case "asleep": return "长时间没动"
        case "error": return "异常"
        default: return state
        }
    }

    var idleText: String {
        guard idleFor >= 0 else { return "—" }
        if idleFor < 60 { return "\(idleFor) 秒" }
        if idleFor < 3600 { return "\(idleFor / 60) 分钟" }
        return String(format: "%.1f 小时", Double(idleFor) / 3600)
    }
}

// MARK: - 每 worker 配置

struct SkillItem: Codable, Hashable, Identifiable {
    var name: String
    var dir: String
    var description: String
    var id: String { dir }
}

struct MCPItem: Codable, Hashable, Identifiable {
    var name: String
    var command: String?
    var args: [String]?
    var url: String?
    var id: String { name }
}

struct PluginItem: Codable, Hashable, Identifiable {
    var name: String
    var id: String { name }
}

struct WorkerConfig: Codable {
    var name: String
    var kind: String
    var cfg: String
    var tree: String
    var model: String
    var perm: String?          // 权限档位；旧版 agentctl 没有这个键时为 nil，按 Bypass 处理
    var effort: String?        // thinking 档位：low/medium/high/extra/max
    var skills: [SkillItem]
    var mcp: [MCPItem]
    var plugins: [PluginItem]
    var envKeys: [String]
    var prompt: String?
    var style: String?
    var keyTail: String?
    var base: String?

    enum CodingKeys: String, CodingKey {
        case name, kind, cfg, tree, model, perm, skills, mcp, plugins, prompt, style, base
        case envKeys = "env_keys"
        case keyTail = "key_tail"
    }
}

/// heartbeat 现在返回 {rows, idle_workers}：router 单列，worker 只列有活的。
struct HeartbeatPayload: Codable {
    var rows: [Beat]
    var idleWorkers: Int

    enum CodingKeys: String, CodingKey {
        case rows
        case idleWorkers = "idle_workers"
    }
}

// MARK: - 本地 UI 模型

struct ChatMessage: Identifiable, Hashable {
    var id = UUID()
    var role: String
    var blocks: [Block] = []
    var finished = true
    var cost: Double = 0

    var text: String {
        blocks.filter { $0.kind == "text" }.map(\.text).joined()
    }
    var thinking: String {
        blocks.filter { $0.kind == "thinking" }.map(\.text).joined()
    }
    var tools: [Block] {
        blocks.filter { $0.kind == "tool" }
    }
}

struct TaskRow: Identifiable, Hashable {
    var id = UUID()
    var task: String
    var worker: String
    var state: String
    var detail: String
}
