import SwiftUI
import AppKit

// MARK: - 新建 worker

struct NewWorkerSheet: View {
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss

    @State private var name = ""
    @State private var kind = "claude"
    @State private var base = "main"
    @State private var result = ""
    @State private var busy = false
    @State private var failed = false

    var validName: Bool {
        let ok = try? NSRegularExpression(pattern: "^[A-Za-z0-9][A-Za-z0-9._-]*$")
        let r = NSRange(name.startIndex..., in: name)
        return !name.isEmpty && ok?.firstMatch(in: name, range: r) != nil
            && !store.targets.contains { $0.name == name }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("新建 worker").font(.headline)
            Text("会给它单独建一个 git 工作树和分支、一份独立的上下文目录（自己的会话、CLAUDE.md、skills、MCP），互不干扰。")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 10) {
                GridRow {
                    Text("名字").font(.system(size: 12))
                    TextField("比如 train-runner", text: $name)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 220)
                }
                GridRow {
                    Text("类型").font(.system(size: 12))
                    Picker("", selection: $kind) {
                        Text("Claude").tag("claude")
                        Text("Codex").tag("codex")
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .frame(width: 220)
                }
                GridRow {
                    Text("基础分支").font(.system(size: 12))
                    Picker("", selection: $base) {
                        Text("main").tag("main")
                    }
                    .labelsHidden()
                    .frame(width: 220)
                }
            }

            if !name.isEmpty && !validName {
                Text(store.targets.contains { $0.name == name }
                     ? "这个名字已经存在了"
                     : "只能用字母、数字和 . _ -，且不能以符号开头")
                    .font(.caption2)
                    .foregroundStyle(.red)
            }

            if !result.isEmpty {
                ScrollView {
                    Text(result)
                        .font(.system(size: 10, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(height: 90)
                .padding(6)
                .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 6))
            }

            HStack {
                Spacer()
                Button("取消") { dismiss() }
                Button(busy ? "创建中…" : "创建") {
                    busy = true
                    result = ""
                    Task {
                        let (ok, msg) = await store.createWorker(name, kind: kind)
                        failed = !ok
                        result = ok ? "建好了：\(name)\n\n\(msg)" : "失败：\(msg)"
                        busy = false
                        if ok {
                            try? await Task.sleep(for: .milliseconds(900))
                            store.select(name)
                            dismiss()
                        }
                    }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(busy || !validName)
            }
        }
        .padding(18)
        .frame(width: 560)
    }
}

// MARK: - 心跳总览

struct HeartbeatPanel: View {
    @EnvironmentObject var store: Store
    @State private var jobs: [String: [JobRow]] = [:]        // target -> jobs
    @State private var bgTasks: [String: [BgTask]] = [:]     // jobId -> bg tasks
    @State private var loadingJobs = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("Worker 状态").font(.headline)
                Spacer()
                let schedWorkers = store.targets.filter(\.hasSched)
                if !schedWorkers.isEmpty {
                    let anyActive = schedWorkers.contains { !$0.isPaused }
                    Button(anyActive ? "全部休息" : "全部开启") {
                        Task { await store.setAllSchedules(enabled: !anyActive) }
                    }
                    .controlSize(.small)
                    .disabled(!store.togglingSched.isEmpty)
                    .help(anyActive ? "一键暂停所有带定时调度的 worker（含 overseer）" : "一键恢复所有 worker 的自动调度")
                }
                if loadingJobs { ProgressView().controlSize(.mini) }
                Button {
                    Task { await store.refreshAll(); await loadAllJobs() }
                } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless)
            }
            .padding(12)

            Divider()

            ScrollView {
                VStack(spacing: 4) {
                    // 所有 worker：先有活的，再空闲的
                    let allWorkers = store.targets.filter { $0.name != "router" }
                    let beats = store.beats.filter { $0.name != "router" }
                    let beatMap = Dictionary(beats.map { ($0.name, $0) }, uniquingKeysWith: { a, _ in a })
                    ForEach(allWorkers) { t in
                        WorkerStatusRow(
                            target: t,
                            beat: beatMap[t.name],
                            jobs: jobs[t.name] ?? [],
                            bgTasks: bgTasks,
                            toggling: store.togglingSched.contains(t.name),
                            onToggleSched: t.hasSched ? { enabled in
                                Task { await store.setWorkerSchedule(t.name, enabled: enabled) }
                            } : nil,
                            onSelectJob: { sid in
                                // 切到这个 worker 的会话
                                store.select(t.name)
                                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                                    if !sid.isEmpty { Task { await store.loadTranscript(sid) } }
                                }
                            }
                        )
                        Divider().opacity(0.4)
                    }
                    if allWorkers.isEmpty {
                        Text("还没有 worker").font(.caption).foregroundStyle(.secondary).padding()
                    }
                }
                .padding(8)
            }

            if let t = store.lastBeat {
                Divider()
                Text("刷新于 \(t.formatted(date: .omitted, time: .standard))")
                    .font(.system(size: 9)).foregroundStyle(.tertiary).padding(8)
            }
        }
        .frame(width: 580, height: 500)
        .task { await loadAllJobs() }
    }

    func loadAllJobs() async {
        loadingJobs = true
        let targets = store.targets.filter { $0.name != "router" }.map(\.name)
        var allJobs: [String: [JobRow]] = [:]
        var allBg: [String: [BgTask]] = [:]
        await withTaskGroup(of: (String, [JobRow]).self) { group in
            for t in targets {
                group.addTask { (t, await Agentctl.jobs(t)) }
            }
            for await (t, rows) in group {
                allJobs[t] = rows
                // running 任务：拉一次 tail 拿后台任务列表
                for r in rows where r.state == "running" {
                    if let tr = await Agentctl.tail(r.id, from: 0), let bgs = tr.bgTasks, !bgs.isEmpty {
                        allBg[r.id] = bgs
                    }
                }
            }
        }
        jobs = allJobs
        bgTasks = allBg
        loadingJobs = false
    }
}

struct WorkerStatusRow: View {
    var target: Target
    var beat: Beat?
    var jobs: [JobRow]
    var bgTasks: [String: [BgTask]]
    var toggling: Bool = false
    var onToggleSched: ((Bool) -> Void)? = nil
    var onSelectJob: (String) -> Void

    @State private var expanded = false

    var runningJobs: [JobRow] { jobs.filter { $0.state == "running" } }
    var recentDone: [JobRow] { jobs.filter { $0.state != "running" }.prefix(3).map { $0 } }

    var stateColor: Color {
        guard let b = beat else { return .secondary }
        switch b.state {
        case "running": return .green
        case "stuck": return .orange
        case "asleep": return .purple
        case "error": return .red
        default: return .secondary
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            // 标题行
            HStack(spacing: 8) {
                Button { expanded.toggle() } label: {
                    HStack(spacing: 8) {
                        Image(systemName: expanded ? "chevron.down" : "chevron.right")
                            .font(.system(size: 9)).foregroundStyle(.tertiary)
                        Circle().fill(stateColor).frame(width: 8, height: 8)
                        Text(target.name).font(.system(size: 12, weight: .semibold))
                        if let b = beat {
                            Text(b.label).font(.system(size: 10)).foregroundStyle(stateColor)
                        } else {
                            Text("空闲").font(.system(size: 10)).foregroundStyle(.secondary)
                        }
                        if target.isPaused {
                            Text("已休眠")
                                .font(.system(size: 9))
                                .padding(.horizontal, 5).padding(.vertical, 2)
                                .background(Color.orange.opacity(0.15), in: Capsule())
                                .foregroundStyle(.orange)
                        }
                        if !runningJobs.isEmpty {
                            Text("\(runningJobs.count) 任务在跑")
                                .font(.system(size: 9))
                                .padding(.horizontal, 5).padding(.vertical, 2)
                                .background(Color.green.opacity(0.15), in: Capsule())
                                .foregroundStyle(.green)
                        }
                        Spacer()
                        if let b = beat, b.percent > 0 {
                            Text(String(format: "上下文 %.0f%%", b.percent))
                                .font(.system(size: 9)).foregroundStyle(.tertiary)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)

                if target.hasSched, let toggle = onToggleSched {
                    Toggle("", isOn: Binding(
                        get: { !target.isPaused },
                        set: { toggle($0) }
                    ))
                    .labelsHidden()
                    .toggleStyle(.switch)
                    .controlSize(.mini)
                    .disabled(toggling)
                    .help(target.isPaused ? "恢复自动调度" : "暂停自动调度（休息）")
                }
            }
            .padding(.horizontal, 6).padding(.vertical, 4)

            if expanded {
                VStack(alignment: .leading, spacing: 3) {
                    // 运行中的任务
                    ForEach(runningJobs) { j in
                        jobRow(j, running: true)
                    }
                    // 最近完成的
                    if !recentDone.isEmpty {
                        Text("最近完成").font(.system(size: 9)).foregroundStyle(.tertiary)
                            .padding(.leading, 20).padding(.top, 2)
                        ForEach(recentDone) { j in
                            jobRow(j, running: false)
                        }
                    }
                    if jobs.isEmpty {
                        Text("没有任务记录").font(.system(size: 10)).foregroundStyle(.tertiary)
                            .padding(.leading, 20)
                    }
                }
                .padding(.leading, 12)
            }
        }
    }

    @ViewBuilder
    func jobRow(_ j: JobRow, running: Bool) -> some View {
        let bgs = bgTasks[j.id] ?? []
        VStack(alignment: .leading, spacing: 2) {
            Button { onSelectJob(j.resume ?? "") } label: {
                HStack(spacing: 6) {
                    Image(systemName: running ? "play.circle.fill" : "checkmark.circle")
                        .font(.system(size: 9))
                        .foregroundStyle(running ? Color.green : .secondary)
                    Text(j.id.dropFirst(9).prefix(6))
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                    if let sid = j.sid, !sid.isEmpty {
                        Text(sid.prefix(8))
                            .font(.system(size: 9, design: .monospaced))
                            .foregroundStyle(.tertiary)
                    }
                    if !bgs.isEmpty {
                        HStack(spacing: 3) {
                            Image(systemName: "terminal").font(.system(size: 8)).foregroundStyle(.teal)
                            Text("\(bgs.count) 后台任务").font(.system(size: 9)).foregroundStyle(.teal)
                        }
                    }
                    Spacer()
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            // 展开后台任务
            ForEach(bgs) { bg in
                HStack(spacing: 5) {
                    Image(systemName: bg.done ? "checkmark.circle.fill" : "arrow.clockwise")
                        .font(.system(size: 8))
                        .foregroundStyle(bg.done ? Color.secondary : .teal)
                    Text(bg.id).font(.system(size: 9, design: .monospaced)).foregroundStyle(.secondary)
                    Text(bg.tail.suffix(80))
                        .font(.system(size: 9))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                .padding(.leading, 16)
            }
        }
    }
}

struct BeatRow: View {
    var b: Beat

    var color: Color {
        switch b.state {
        case "running": return .green
        case "stuck": return .orange
        case "idle": return .secondary
        case "asleep": return .purple
        default: return .red
        }
    }

    var icon: String {
        switch b.state {
        case "running": return "play.circle.fill"
        case "stuck": return "exclamationmark.triangle.fill"
        case "idle": return "circle"
        case "asleep": return "moon.zzz.fill"
        default: return "xmark.octagon.fill"
        }
    }

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: icon)
                .font(.system(size: 11))
                .foregroundStyle(color)
                .frame(width: 14)

            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 5) {
                    Text(b.name).font(.system(size: 12, weight: .medium))
                    Text(b.label).font(.system(size: 10)).foregroundStyle(color)
                    if b.kind == "codex" {
                        Text("codex").font(.system(size: 8)).foregroundStyle(.teal)
                    }
                }
                HStack(spacing: 8) {
                    Text("空闲 \(b.idleText)")
                    if let p = b.procs.first {
                        Text("pid \(p.pid) · \(p.cmd) · 已跑 \(b.idleText)")
                    }
                    if !b.lastLog.isEmpty {
                        Text(b.lastLog).lineLimit(1)
                    }
                }
                .font(.system(size: 9))
                .foregroundStyle(.tertiary)
            }

            Spacer()

            if b.percent > 0 {
                VStack(alignment: .trailing, spacing: 2) {
                    ContextBar(percent: b.percent, width: 60, height: 4)
                    Text(String(format: "%.0f%%", b.percent))
                        .font(.system(size: 9))
                        .foregroundStyle(.tertiary)
                        .monospacedDigit()
                }
            }
        }
        .padding(.horizontal, 9)
        .padding(.vertical, 6)
        .background(color.opacity(b.state == "stuck" ? 0.10 : 0.03),
                    in: RoundedRectangle(cornerRadius: 7))
    }
}

// MARK: - 单 worker 配置

struct WorkerConfigSheet: View {
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss

    @State private var newSkill = ""
    @State private var newSkillDesc = ""
    @State private var mcpName = ""
    @State private var mcpSpec = ""
    @State private var msg = ""

    var cfg: WorkerConfig? { store.workerConfig }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("\(store.currentTarget) 的配置").font(.headline)
                    Text(cfg?.cfg ?? "")
                        .font(.system(size: 9, design: .monospaced))
                        .foregroundStyle(.tertiary)
                }
                Spacer()
                Button {
                    Task { await store.loadConfig() }
                } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless)
            }
            .padding(12)

            Divider()

            if store.configLoading {
                Spacer()
                ProgressView().frame(maxWidth: .infinity)
                Spacer()
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        modelSection
                        Divider()
                        skillSection
                        Divider()
                        mcpSection
                        Divider()
                        pluginSection
                    }
                    .padding(12)
                }
            }

            if !msg.isEmpty {
                Divider()
                Text(msg).font(.caption2).foregroundStyle(.secondary)
                    .padding(8).frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(width: 600, height: 560)
        .task { await store.loadConfig() }
    }

    var modelSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("默认模型").font(.system(size: 12, weight: .semibold))
            Picker("", selection: Binding(
                get: { cfg?.model ?? "" },
                set: { v in Task { await store.setWorkerModel(v) } }
            )) {
                Text("跟随全局").tag("")
                Text("opus-5-5").tag("claude-opus-5-5")
                Text("sonnet-5-5").tag("claude-sonnet-5-5")
                Text("haiku-5-5").tag("claude-haiku-5-5")
                Text("gpt-6.1-sol").tag("gpt-6.1-sol")
            }
            .labelsHidden()
            .frame(width: 200)
            Text("存进 worker.env 的 WORKER_MODEL；界面顶栏的选择只影响单次对话。")
                .font(.system(size: 9))
                .foregroundStyle(.tertiary)
        }
    }

    var skillSection: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack {
                Text("Skills").font(.system(size: 12, weight: .semibold))
                Text("\(cfg?.skills.count ?? 0) 个")
                    .font(.system(size: 9)).foregroundStyle(.tertiary)
            }

            ForEach(cfg?.skills ?? []) { s in
                HStack(spacing: 7) {
                    VStack(alignment: .leading, spacing: 1) {
                        Text(s.name).font(.system(size: 11, weight: .medium, design: .monospaced))
                        if !s.description.isEmpty {
                            Text(s.description).font(.system(size: 9)).foregroundStyle(.secondary)
                        }
                    }
                    Spacer()
                    Button {
                        Task { await store.removeSkill(s.dir) }
                    } label: {
                        Image(systemName: "minus.circle").font(.system(size: 10))
                    }
                    .buttonStyle(.borderless)
                    .help("删除")
                }
                .padding(.horizontal, 8).padding(.vertical, 4)
                .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 5))
            }

            HStack(spacing: 6) {
                TextField("skill 名字", text: $newSkill)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 130)
                TextField("一句话说明", text: $newSkillDesc)
                    .textFieldStyle(.roundedBorder)
                Button("加") {
                    guard !newSkill.isEmpty else { return }
                    Task {
                        await store.addSkill(newSkill, newSkillDesc)
                        msg = "已加 skill \(newSkill)，目录 \(cfg?.cfg ?? "")/skills/\(newSkill)/SKILL.md"
                        newSkill = ""
                        newSkillDesc = ""
                    }
                }
                .disabled(newSkill.isEmpty)
            }
        }
    }

    var mcpSection: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack {
                Text("MCP 服务器").font(.system(size: 12, weight: .semibold))
                Text("\(cfg?.mcp.count ?? 0) 个")
                    .font(.system(size: 9)).foregroundStyle(.tertiary)
            }

            ForEach(cfg?.mcp ?? []) { m in
                HStack(spacing: 7) {
                    VStack(alignment: .leading, spacing: 1) {
                        Text(m.name).font(.system(size: 11, weight: .medium, design: .monospaced))
                        Text(m.command ?? m.url ?? "")
                            .font(.system(size: 9, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    Spacer()
                    Button {
                        Task { await store.removeMCP(m.name) }
                    } label: {
                        Image(systemName: "minus.circle").font(.system(size: 10))
                    }
                    .buttonStyle(.borderless)
                }
                .padding(.horizontal, 8).padding(.vertical, 4)
                .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 5))
            }

            HStack(spacing: 6) {
                TextField("名字", text: $mcpName)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 100)
                TextField(#"{"command":"npx","args":["-y","xxx"]}"#, text: $mcpSpec)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 10, design: .monospaced))
                Button("加") {
                    guard !mcpName.isEmpty, !mcpSpec.isEmpty else { return }
                    Task {
                        await store.addMCP(mcpName, mcpSpec)
                        msg = "已写入 .claude.json 的 mcpServers"
                        mcpName = ""
                        mcpSpec = ""
                    }
                }
                .disabled(mcpName.isEmpty || mcpSpec.isEmpty)
            }
            Text("会写进该 worker 的 .claude.json，下次启动 CLI 时生效。")
                .font(.system(size: 9))
                .foregroundStyle(.tertiary)
        }
    }

    var pluginSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("插件").font(.system(size: 12, weight: .semibold))
            if let ps = cfg?.plugins, !ps.isEmpty {
                FlowText(items: ps.map(\.name))
            } else {
                Text("没有额外插件").font(.system(size: 10)).foregroundStyle(.tertiary)
            }
            Text("插件目录：\((cfg?.cfg ?? ""))/plugins。加插件把目录放进去，然后重启该 worker 的会话。")
                .font(.system(size: 9))
                .foregroundStyle(.tertiary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

struct FlowText: View {
    var items: [String]

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            ForEach(items, id: \.self) { i in
                Text(i)
                    .font(.system(size: 10, design: .monospaced))
                    .padding(.horizontal, 6).padding(.vertical, 2)
                    .background(Color.primary.opacity(0.05), in: Capsule())
            }
        }
    }
}
