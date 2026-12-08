import Foundation

/// 命令行自检：用 App 的同一套 Store / Agentctl 代码跑一轮。
/// 用法：Router --selftest "<prompt>" [target]
@MainActor
func runSelfTest() async {
    let args = CommandLine.arguments
    guard let i = args.firstIndex(of: "--selftest"), i + 1 < args.count else { return }
    let prompt = args[i + 1]
    let target = i + 2 < args.count ? args[i + 2] : "router"

    let store = Store()
    await store.refreshAll()
    out("targets=\(store.targets.map(\.name).joined(separator: ","))")
    store.select(target)
    await store.loadSessions()
    out("target=\(store.currentTarget) sessions=\(store.sessions.count) sid=\(store.sessionId ?? "nil")")
    store.send(prompt)
    var n = 0
    while store.busy && n < 1200 {
        try? await Task.sleep(for: .milliseconds(500))
        n += 1
    }
    let m = store.messages.last
    out("tokens=\(store.tokens) percent=\(String(format: "%.1f", store.percent))")
    out("blocks=\(m?.blocks.map(\.kind).joined(separator: ",") ?? "-")")
    out("text=<<<")
    out(m?.text ?? "")
    out(">>>")
    exit(0)
}

func out(_ s: String) {
    FileHandle.standardError.write(Data((s + "\n").utf8))
}

@MainActor
func runProbe() async {
    let args = CommandLine.arguments
    guard let i = args.firstIndex(of: "--probe"), i + 1 < args.count else { return }
    let target = args[i + 1]
    let store = Store()
    await store.refreshAll()
    store.select(target)
    await store.loadSessions()
    if let sid = store.sessions.first?.id {
        await store.loadTranscript(sid)
    }
    out("target=\(store.currentTarget) sessions=\(store.sessions.count)")
    out("history=\(store.history.count) tokens=\(store.tokens) pct=\(String(format: "%.1f", store.percent))")
    let kinds = store.history.flatMap { $0.blocks.map(\.kind) }
    var counts: [String: Int] = [:]
    for k in kinds { counts[k, default: 0] += 1 }
    out("blocks=\(counts)")
    for m in store.history.suffix(3) {
        out("  \(m.role): \(m.blocks.map(\.kind).joined(separator: ",")) | \(m.blocks.first?.text.prefix(60).replacingOccurrences(of: "\n", with: " ") ?? "")")
    }
    await store.refreshTodos()
    out("todos=\(store.todos.count) tasks=\(store.tasks.count)")
    if let c = store.workerConfig {
        out("cfg: name=\(c.name) cfg=\(c.cfg) skills=\(c.skills.count) mcp=\(c.mcp.count) plugins=\(c.plugins.count) style=\(c.style ?? "-") tail=\(c.keyTail ?? "-") prompt=\(c.prompt?.count ?? 0)字")
    } else {
        out("cfg: nil")
    }
    for t in store.tasks { out("  task: \(t.task.prefix(40)) | \(t.worker) | \(t.state)") }
    exit(0)
}

@MainActor
func runOps() async {
    let store = Store()
    await store.refreshAll()
    out("targets=\(store.targets.map(\.name).joined(separator: ","))")
    out("beats=\(store.beats.count) lastBeat=\(store.lastBeat != nil)")
    for b in store.beats {
        out("  \(b.name) state=\(b.state) idle=\(b.idleText) pct=\(String(format: "%.0f", b.percent))")
    }
    // 建一个临时 worker，配 skill + mcp，读回来，再删掉
    let name = "tmp-\(Int(Date().timeIntervalSince1970) % 10000)"
    let (ok, msg) = await store.createWorker(name, kind: "claude")
    out("create \(name): \(ok) \(ok ? "" : msg)")
    if ok {
        store.select(name)
        await store.loadConfig()
        out("cfg skills=\(store.workerConfig?.skills.count ?? -1) mcp=\(store.workerConfig?.mcp.count ?? -1)")
        await store.addSkill("smoke", "冒烟测试用")
        await store.addMCP("echo", #"{"command":"/bin/echo","args":["hi"]}"#)
        await store.setWorkerModel("claude-sonnet-5-5")
        await store.loadConfig()
        out("after: skills=\(store.workerConfig?.skills.map(\.name) ?? []) mcp=\(store.workerConfig?.mcp.map(\.name) ?? []) model=\(store.workerConfig?.model ?? "")")
        let (dok, dmsg) = await store.deleteWorker(name, force: true)
        out("delete: \(dok) \(dok ? "" : dmsg)")
    }
    exit(0)
}

@MainActor
func runForkTest() async {
    let store = Store()
    store.loadMeta()
    await store.refreshAll()
    store.select("hpc-ops")
    await store.loadSessions()
    out("rows=\(store.rows.count)")
    for r in store.rows.prefix(3) { out("  \(r.sid.prefix(8)) pinned=\(r.pinned) arch=\(r.archived) group=\(r.group ?? "-") | \(r.title.prefix(30))") }
    guard let src = store.rows.first else { out("no rows"); exit(1) }

    // 元数据操作
    store.togglePin(src.sid)
    store.rename(src.sid, "改过的标题")
    store.newGroup("测试组")
    store.setGroup(src.sid, "测试组")
    out("after meta: pinned=\(store.rows.first?.pinned ?? false) title=\(store.rows.first?.title ?? "") group=\(store.rows.first?.group ?? "-")")

    // 分叉
    store.fork(src.sid)
    out("forkMode=\(store.forkMode) from=\(store.forkFromTitle.prefix(20))")
    store.send("一句话回答：这是分叉出来的会话吗？")
    var n = 0
    while store.busy && n < 600 { try? await Task.sleep(for: .milliseconds(500)); n += 1 }
    out("new sid=\(store.sessionId ?? "nil") (原 \(src.sid.prefix(8)))")
    out("forkMode after=\(store.forkMode)")
    out("reply=\(store.messages.last?.text.prefix(80) ?? "")")
    await store.loadSessions()
    let found = store.rows.first { $0.sid == store.sessionId }
    out("新行: isFork=\(found?.isFork ?? false) title=\(found?.title ?? "-")")
    exit(0)
}

@MainActor
func runCmdTest() async {
    let store = Store()
    await store.refreshAll()
    store.select("hpc-ops")
    await store.loadSessions()

    out("=== 命令清单（hpc-ops）")
    let cs = store.commands
    out("builtin=\(cs?.builtin.count ?? -1) skills=\(cs?.skills.count ?? -1) plugins=\(cs?.plugins.count ?? -1)")
    if let sk = cs?.skills { for s in sk { out("  skill /\(s.name): \(s.description)") } }
    if let pl = cs?.plugins { for p in pl { out("  plugin: \(p.name)") } }

    // 给这个 worker 装一个 skill，看命令表会不会多出来
    await store.addSkill("check-data", "检查数据集完整性")
    store.select("router")
    store.select("hpc-ops")
    await store.loadSessions()
    out("装 skill 后 skills=\(store.commands?.skills.map(\.name) ?? [])")
    await store.removeSkill("check-data")
    exit(0)
}

@MainActor
func runSideTest() async {
    let store = Store()
    await store.refreshAll()
    store.select("router")
    await store.loadSessions()
    guard let sid = store.sessionId else { out("没有会话"); exit(1) }
    out("session=\(sid.prefix(8))")

    out("=== /btw 旁支提问（不保留）")
    let before = store.sessions.count
    store.askSide("一句话说明你现在的工作目录", keep: false)
    var n = 0
    while store.sideBusy && n < 400 { try? await Task.sleep(for: .milliseconds(500)); n += 1 }
    out("答案块: \(store.messages.last?.blocks.first?.text.prefix(150) ?? "-")")
    await store.loadSessions()
    out("会话数 \(before) -> \(store.sessions.count)（btw 不该增加）")

    exit(0)
}

@MainActor
func runRewindTest() async {
    let store = Store()
    await store.refreshAll()
    store.select("router")
    await store.loadSessions()
    guard let sid = store.sessionId else { out("没有会话"); exit(1) }
    await store.loadCheckpoints()
    out("session=\(sid.prefix(8)) checkpoints=\(store.checkpoints.count)")
    for c in store.checkpoints.prefix(5) { out("  [\(c.index)] \(c.text.prefix(50))") }
    guard let last = store.checkpoints.last else { out("没有回退点"); exit(0) }
    out("回退到第 \(last.index) 个点（等于丢掉最后一轮）")
    let msg = await store.rewind(to: last.index)
    out(msg)
    out("新 session=\(store.sessionId?.prefix(8) ?? "nil") 历史=\(store.history.count) 条")
    exit(0)
}
