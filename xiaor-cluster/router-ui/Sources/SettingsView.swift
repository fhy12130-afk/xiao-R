import SwiftUI
import AppKit

/// 设置窗口：左边选 router 或某个 worker，右边改这个目标的独立设置。
/// 和 Claude Desktop 的 Settings 一样，一个窗口管所有目标。
struct SettingsView: View {
    @EnvironmentObject var store: Store
    @State private var selected: String = "router"
    @State private var tab: Tab = .general

    enum Tab: String, CaseIterable, Identifiable {
        case general, prompt, api, skills, mcp, plugins, auto
        var id: String { rawValue }
        var title: String {
            switch self {
            case .general: return "常规"
            case .prompt: return "提示词"
            case .api: return "API"
            case .skills: return "Skills"
            case .mcp: return "MCP"
            case .plugins: return "插件"
            case .auto: return "自主巡检"
            }
        }
    }

    var names: [String] {
        var n = ["router"]
        n += store.targets.filter { $0.name != "router" }.map(\.name)
        return n
    }

    var body: some View {
        NavigationSplitView {
            List(selection: $selected) {
                Section("Router") {
                    Label("router", systemImage: "circle.grid.2x2")
                        .tag("router")
                }
                Section("Workers") {
                    ForEach(names.filter { $0 != "router" }, id: \.self) { n in
                        Label(n, systemImage: "person.crop.circle").tag(n)
                    }
                }
            }
            .navigationSplitViewColumnWidth(min: 170, ideal: 190)
        } detail: {
            VStack(spacing: 0) {
                HStack(spacing: 10) {
                    Text(selected).font(.system(size: 15, weight: .semibold))
                    if !selected.isEmpty {
                        Text(store.targets.first { $0.name == selected }?.kind ?? "")
                            .font(.system(size: 9))
                            .padding(.horizontal, 5).padding(.vertical, 1)
                            .background(Color.primary.opacity(0.07), in: Capsule())
                    }
                    Spacer()
                }
                .padding(.horizontal, 16).padding(.top, 14).padding(.bottom, 8)

                Picker("", selection: $tab) {
                    ForEach(tabs, id: \.self) { t in
                        Text(t.title).tag(t)
                    }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .padding(.horizontal, 16)
                .padding(.bottom, 8)

                Divider()

                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        switch tab {
                        case .general: GeneralPane(target: selected)
                        case .prompt: PromptPane(target: selected)
                        case .api: APIPane(target: selected)
                        case .skills: SkillsPane(target: selected)
                        case .mcp: MCPPane(target: selected)
                        case .plugins: PluginsPane(target: selected)
                        case .auto: AutopilotPane()
                        }
                    }
                    .padding(16)
                }
            }
            .frame(minWidth: 560)
        }
        .frame(minWidth: 760, minHeight: 620)
        .task { await store.refreshAll() }
    }

    var tabs: [Tab] {
        selected == "router" ? Tab.allCases : Tab.allCases.filter { $0 != .auto }
    }
}

// MARK: - 各分页共用的状态

/// 每个分页自己拉一次配置，避免互相干扰。
@MainActor
final class PaneModel: ObservableObject {
    @Published var cfg: WorkerConfig?
    @Published var loading = true
    @Published var msg = ""
    @Published var err = ""

    func load(_ target: String) async {
        loading = true
        cfg = await Agentctl.workerConfig(target)
        loading = false
    }

    func ok(_ s: String) { msg = s; err = "" }
    func fail(_ s: String) { err = s; msg = "" }
}

private struct PaneHeader: View {
    var title: String
    var hint: String? = nil
    var reload: (() -> Void)? = nil
    var body: some View {
        HStack(alignment: .firstTextBaseline) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.system(size: 14, weight: .semibold))
                if let h = hint {
                    Text(h).font(.system(size: 10)).foregroundStyle(.tertiary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer()
            if let r = reload {
                Button(action: r) { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless)
            }
        }
    }
}

private struct MsgLine: View {
    var ok: String
    var err: String
    var body: some View {
        if !err.isEmpty {
            Text(err).font(.system(size: 10)).foregroundStyle(.red)
                .fixedSize(horizontal: false, vertical: true)
        } else if !ok.isEmpty {
            Text(ok).font(.system(size: 10)).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

// MARK: - 常规

struct GeneralPane: View {
    @EnvironmentObject var store: Store
    var target: String
    @StateObject private var m = PaneModel()
    @State private var name = ""
    @State private var model = ""
    @State private var perm: PermMode = .bypassPermissions
    @State private var effort: String = "high"
    @State private var style = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            PaneHeader(title: "常规", hint: "名字、模型、权限档位、输出风格。改动立刻生效到下一次对话。",
                       reload: { Task { await reload() } })

            if m.loading {
                ProgressView().controlSize(.small)
            } else {
                field("名字") {
                    HStack(spacing: 8) {
                        TextField("worker 名字", text: $name)
                            .textFieldStyle(.roundedBorder)
                            .frame(width: 220)
                            .disabled(target == "router")
                        Button("改名") { Task { await rename() } }
                            .disabled(target == "router" || name.isEmpty || name == m.cfg?.name)
                        if target == "router" {
                            Text("router 不能改名").font(.system(size: 9)).foregroundStyle(.tertiary)
                        }
                    }
                    Text("会挪目录、改 git 工作树和分支名、改上下文路径；有任务在跑时会拒绝。")
                        .font(.system(size: 9)).foregroundStyle(.tertiary)
                }

                if let t = store.targets.first(where: { $0.name == target }), t.hasSched {
                    field("自动调度") {
                        HStack(spacing: 10) {
                            Toggle(t.isPaused ? "已休眠（定时 / 事件唤醒已暂停）" : "运行中（允许自动定时 / 事件唤醒）", isOn: Binding(
                                get: { !t.isPaused },
                                set: { v in Task { await store.setWorkerSchedule(target, enabled: v) } }
                            ))
                            .toggleStyle(.switch)
                            .disabled(store.togglingSched.contains(target))
                        }
                        if t.isPaused, let note = t.pauseNote, !note.isEmpty {
                            Text("暂停记录：\(note)")
                                .font(.system(size: 9)).foregroundStyle(.orange)
                        }
                        Text("控制服务器上的 sched/PAUSE 开关。关闭后停止自动定时轮次、事件监听唤醒与定时体检；手动在界面发消息不受影响。")
                            .font(.system(size: 9)).foregroundStyle(.tertiary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }

                field("默认模型") {
                    Picker("", selection: $model) {
                        Text("跟随全局").tag("")
                        Text("opus-5-5").tag("claude-opus-5-5")
                        Text("sonnet-5-5").tag("claude-sonnet-5-5")
                        Text("haiku-5-5").tag("claude-haiku-5-5")
                        Text("gpt-6.1-sol").tag("gpt-6.1-sol")
                    }
                    .labelsHidden().frame(width: 200)
                    .onChange(of: model) { _, v in
                        Task { await Agentctl.setModel(target, v); await reload() }
                    }
                }

                field("权限档位") {
                    Picker("", selection: $perm) {
                        ForEach(PermMode.allCases) { p in Text(p.label).tag(p) }
                    }
                    .labelsHidden().frame(width: 240)
                    .onChange(of: perm) { _, v in
                        Task { await Agentctl.setPerm(target, v.rawValue); await reload() }
                    }
                    Text(perm.hint).font(.system(size: 9)).foregroundStyle(.tertiary)
                }

                field("思考档位") {
                    Picker("", selection: $effort) {
                        Text("low").tag("low")
                        Text("medium").tag("medium")
                        Text("high").tag("high")
                        Text("extra").tag("extra")
                        Text("max").tag("max")
                    }
                    .labelsHidden().frame(width: 160)
                    .onChange(of: effort) { _, v in
                        Task { await Agentctl.setEffort(target, v); await reload() }
                    }
                    Text("控制每次回应前 extended thinking 的深度，high 是推荐起点。")
                        .font(.system(size: 9)).foregroundStyle(.tertiary)
                }

                field("输出风格") {
                    HStack(spacing: 8) {
                        Picker("", selection: $style) {
                            Text("默认").tag("")
                            Text("Explanatory").tag("Explanatory")
                            Text("Learning").tag("Learning")
                        }
                        .labelsHidden().frame(width: 180)
                        .onChange(of: style) { _, v in
                            Task { await Agentctl.setStyle(target, v); await reload() }
                        }
                    }
                }

                field("位置") {
                    Text(m.cfg?.cfg ?? "").font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary).textSelection(.enabled)
                    Text(m.cfg?.tree ?? "").font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.tertiary).textSelection(.enabled)
                }

                MsgLine(ok: m.msg, err: m.err)
            }
        }
        .task { await reload() }
    }

    func reload() async {
        await m.load(target)
        name = m.cfg?.name ?? target
        model = m.cfg?.model ?? ""
        style = m.cfg?.style ?? ""
        perm = PermMode(rawValue: m.cfg?.perm ?? "") ?? .bypassPermissions
        effort = m.cfg?.effort ?? "high"
    }

    func rename() async {
        let old = target
        let (ok, e) = await Agentctl.renameWorker(old, name)
        if ok {
            m.ok("已改名为 \(name)，正在刷新列表")
            await store.refreshAll()
            store.select(name)
        } else {
            m.fail("改名失败：\(e)")
        }
    }

    func field<C: View>(_ label: String, @ViewBuilder _ content: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(label).font(.system(size: 11, weight: .medium))
            content()
        }
    }
}

// MARK: - 提示词

struct PromptPane: View {
    var target: String
    @StateObject private var m = PaneModel()
    @State private var text = ""
    @State private var dirty = false

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            PaneHeader(title: "提示词 / 规矩",
                       hint: "每次新会话都会读这份内容。相当于这个目标的 CLAUDE.md（codex 是 AGENTS.md）。",
                       reload: { Task { await reload() } })

            if m.loading {
                ProgressView().controlSize(.small)
            } else {
                TextEditor(text: $text)
                    .font(.system(size: 12, design: .monospaced))
                    .frame(minHeight: 360)
                    .padding(6)
                    .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 6))
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(.separator))
                    .onChange(of: text) { _, _ in dirty = true }

                HStack {
                    Text(dirty ? "有未保存的修改" : "已保存")
                        .font(.system(size: 10))
                        .foregroundStyle(dirty ? AnyShapeStyle(Color.orange) : AnyShapeStyle(.tertiary))
                    Spacer()
                    Button("保存") {
                        Task {
                            if await Agentctl.setPrompt(target, text) {
                                dirty = false
                                m.ok("已保存（旧文件已备份为 .bak-时间）")
                            } else {
                                m.fail("保存失败")
                            }
                        }
                    }
                    .disabled(!dirty)
                    .keyboardShortcut("s", modifiers: .command)
                }
                MsgLine(ok: m.msg, err: m.err)
            }
        }
        .task { await reload() }
    }

    func reload() async {
        await m.load(target)
        text = m.cfg?.prompt ?? ""
        dirty = false
    }
}

// MARK: - API

struct APIPane: View {
    var target: String
    @StateObject private var m = PaneModel()
    @State private var base = ""
    @State private var key = ""
    @State private var testing = false
    @State private var testMsg = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            PaneHeader(title: "API",
                       hint: "每个目标可以有自己的中转地址和 key。key 只经 stdin 传给远端，不出现在命令行里；界面上只显示后 4 位。",
                       reload: { Task { await reload() } })

            if m.loading {
                ProgressView().controlSize(.small)
            } else {
                VStack(alignment: .leading, spacing: 5) {
                    Text("Base URL").font(.system(size: 11, weight: .medium))
                    TextField("https://...", text: $base)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                }

                VStack(alignment: .leading, spacing: 5) {
                    Text("API Key").font(.system(size: 11, weight: .medium))
                    SecureField(currentHint, text: $key)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                    Text("留空表示不改，只在填写时才覆盖。当前：\(currentHint)")
                        .font(.system(size: 9)).foregroundStyle(.tertiary)
                }

                HStack(spacing: 10) {
                    Button("保存") { Task { await save() } }
                        .disabled(base.isEmpty && key.isEmpty)
                    Button(testing ? "测试中…" : "测试连接") { Task { await test() } }
                        .disabled(testing)
                    if testing { ProgressView().controlSize(.mini) }
                }

                if !testMsg.isEmpty {
                    Text(testMsg).font(.system(size: 10))
                        .foregroundStyle(testMsg.hasPrefix("可用") ? .green : .red)
                        .fixedSize(horizontal: false, vertical: true)
                }
                MsgLine(ok: m.msg, err: m.err)
            }
        }
        .task { await reload() }
    }

    var currentHint: String {
        guard let t = m.cfg?.keyTail, !t.isEmpty else { return "还没有设置" }
        return "已设置（尾号 \(t)）"
    }

    func reload() async {
        await m.load(target)
        base = m.cfg?.base ?? ""
        key = ""
    }

    func save() async {
        let (ok, e) = await Agentctl.setAPI(target, base: base, key: key)
        if ok {
            key = ""
            m.ok("已保存")
            await reload()
        } else {
            m.fail("保存失败：\(e)")
        }
    }

    func test() async {
        testing = true
        let (ok, msg) = await Agentctl.apiTest(target)
        testing = false
        testMsg = (ok ? "可用：" : "失败：") + String(msg.prefix(300))
    }
}

// MARK: - Skills

struct SkillsPane: View {
    var target: String
    @StateObject private var m = PaneModel()
    @State private var editing: SkillDraft? = nil
    @State private var genDesc = ""
    @State private var generating = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            PaneHeader(title: "Skills",
                       hint: "存成 \(m.cfg?.cfg ?? "")/skills/<名字>/SKILL.md，新会话就能用，也会出现在 / 菜单里。",
                       reload: { Task { await reload() } })

            if m.loading {
                ProgressView().controlSize(.small)
            } else {
                ForEach(m.cfg?.skills ?? []) { s in
                    HStack(spacing: 10) {
                        Image(systemName: "doc.text").font(.system(size: 12)).foregroundStyle(.secondary)
                        VStack(alignment: .leading, spacing: 1) {
                            Text(s.name).font(.system(size: 12, weight: .medium, design: .monospaced))
                            if !s.description.isEmpty {
                                Text(s.description).font(.system(size: 10)).foregroundStyle(.secondary)
                                    .lineLimit(2)
                            }
                        }
                        Spacer()
                        Button("编辑") {
                            Task {
                                let t = await Agentctl.skillText(target, s.dir) ?? ""
                                editing = SkillDraft(name: s.dir, text: t, isNew: false)
                            }
                        }
                        .buttonStyle(.borderless)
                        Button {
                            Task { await Agentctl.deleteSkill(target, s.dir); await reload() }
                        } label: { Image(systemName: "trash").font(.system(size: 10)) }
                            .buttonStyle(.borderless)
                    }
                    .padding(8)
                    .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 6))
                }

                if (m.cfg?.skills ?? []).isEmpty {
                    Text("还没有 skill").font(.system(size: 11)).foregroundStyle(.tertiary)
                }

                Divider()

                Text("新增").font(.system(size: 11, weight: .medium))
                HStack(spacing: 8) {
                    Button("手写一个") {
                        editing = SkillDraft(name: "", text: template(), isNew: true)
                    }
                    Button("从本地导入目录…") { Task { await importDir() } }
                    Spacer()
                }

                HStack(spacing: 8) {
                    TextField("描述这个 skill 要做什么，让 agent 起草", text: $genDesc)
                        .textFieldStyle(.roundedBorder)
                    Button(generating ? "生成中…" : "AI 生成") { Task { await generate() } }
                        .disabled(generating || genDesc.isEmpty)
                    if generating { ProgressView().controlSize(.mini) }
                }
                MsgLine(ok: m.msg, err: m.err)
            }
        }
        .task { await reload() }
        .sheet(item: $editing) { d in
            SkillEditor(target: target, draft: d) { await reload() }
        }
    }

    func template() -> String {
        """
        ---
        name: my-skill
        description: 一句话说明什么时候该用
        ---

        # my-skill

        ## 什么时候用

        ## 步骤

        ## 注意
        """
    }

    func reload() async { await m.load(target) }

    func generate() async {
        generating = true
        let (ok, text) = await Agentctl.generateSkill(target, genDesc)
        generating = false
        if ok {
            editing = SkillDraft(name: "", text: text, isNew: true)
            genDesc = ""
        } else {
            m.fail("生成失败：\(text)")
        }
    }

    func importDir() async {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.message = "选一个含 SKILL.md 的目录"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        // 先整目录上传到远端 upload/
        let stamp = Int(Date().timeIntervalSince1970)
        let remote = "/data/agents/upload/\(stamp)-\(url.lastPathComponent)"
        let up = await Tool.collect("mkdir -p /data/agents/upload && echo ok", timeout: 20)
        guard up.0 == 0 else { m.fail("上传目录失败"); return }
        let scpOK = await Tool.scpDir(url.path, "\(Agentctl.host):\(remote)")
        guard scpOK else { m.fail("上传目录失败"); return }
        let (ok, e) = await Agentctl.importSkill(target, remote)
        if ok { m.ok("已导入 \(e)"); await reload() } else { m.fail("导入失败：\(e)") }
    }
}

struct SkillDraft: Identifiable {
    var id = UUID()
    var name: String
    var text: String
    var isNew: Bool
}

struct SkillEditor: View {
    var target: String
    var draft: SkillDraft
    var done: () async -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var desc = ""
    @State private var body_ = ""
    @State private var advanced = false
    @State private var full = ""
    @State private var err = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(draft.isNew ? "新建 skill" : "编辑 \(draft.name)").font(.headline)

            VStack(alignment: .leading, spacing: 4) {
                Text("名字").font(.system(size: 10, weight: .medium))
                TextField("小写字母、数字、连字符", text: $name)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 11, design: .monospaced))
                    .disabled(!draft.isNew)
            }
            VStack(alignment: .leading, spacing: 4) {
                Text("什么时候用（一行）").font(.system(size: 10, weight: .medium))
                TextField("description", text: $desc).textFieldStyle(.roundedBorder)
            }
            Toggle("直接编辑全文（SKILL.md）", isOn: $advanced)
                .font(.system(size: 10))

            if advanced {
                TextEditor(text: $full)
                    .font(.system(size: 11, design: .monospaced))
                    .frame(minHeight: 320)
                    .padding(5)
                    .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 6))
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(.separator))
            } else {
                TextEditor(text: $body_)
                    .font(.system(size: 11))
                    .frame(minHeight: 320)
                    .padding(5)
                    .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 6))
                    .overlay(RoundedRectangle(cornerRadius: 6).stroke(.separator))
            }

            if !err.isEmpty {
                Text(err).font(.system(size: 10)).foregroundStyle(.red)
            }

            HStack {
                Spacer()
                Button("取消") { dismiss() }
                Button("保存") { Task { await save() } }
                    .keyboardShortcut("s", modifiers: .command)
            }
        }
        .padding(16)
        .frame(width: 620, height: 560)
        .onAppear { parse() }
        .onChange(of: advanced) { _, on in
            if on { full = compose() } else { parse() }
        }
    }

    func parse() {
        let t = full.isEmpty ? draft.text : full
        var n = draft.name, d = "", b = t
        if let r = t.range(of: "---", options: [], range: t.startIndex..<t.endIndex),
           t.hasPrefix("---") {
            let rest = t[t.index(t.startIndex, offsetBy: 3)...]
            if let e = rest.range(of: "\n---") {
                let fm = rest[rest.startIndex..<e.lowerBound]
                for line in fm.split(separator: "\n") {
                    let s = line.trimmingCharacters(in: .whitespaces)
                    if s.lowercased().hasPrefix("name:") { n = s.dropFirst(5).trimmingCharacters(in: .whitespaces) }
                    if s.lowercased().hasPrefix("description:") { d = s.dropFirst(12).trimmingCharacters(in: .whitespaces) }
                }
                b = String(rest[e.upperBound...]).trimmingCharacters(in: .newlines)
            }
        }
        name = n; desc = d; body_ = b; full = t
    }

    func compose() -> String {
        if advanced { return full }
        return "---\nname: \(name)\ndescription: \(desc)\n---\n\n\(body_)\n"
    }

    func save() async {
        let text = compose()
        let (ok, e) = await Agentctl.saveSkill(target, text)
        if ok {
            await done()
            dismiss()
        } else {
            err = "保存失败：\(e)"
        }
    }
}

// MARK: - MCP

struct MCPPane: View {
    var target: String
    @StateObject private var m = PaneModel()
    @State private var adding = false
    @State private var edit: MCPDraft? = nil
    @State private var checkOut = ""
    @State private var checking = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            PaneHeader(title: "MCP 服务器",
                       hint: "写进这个目标的 .claude.json，下次启动 CLI 时生效。",
                       reload: { Task { await reload() } })

            if m.loading {
                ProgressView().controlSize(.small)
            } else {
                ForEach(m.cfg?.mcp ?? []) { s in
                    HStack(spacing: 10) {
                        Image(systemName: "server.rack").font(.system(size: 12)).foregroundStyle(.secondary)
                        VStack(alignment: .leading, spacing: 1) {
                            Text(s.name).font(.system(size: 12, weight: .medium, design: .monospaced))
                            Text([s.command, (s.args ?? []).joined(separator: " "), s.url]
                                    .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " "))
                                .font(.system(size: 10, design: .monospaced))
                                .foregroundStyle(.secondary).lineLimit(1)
                        }
                        Spacer()
                        Button("编辑") {
                            edit = MCPDraft(name: s.name, old: s.name, type: "stdio",
                                            command: s.command ?? "", args: (s.args ?? []).joined(separator: " "),
                                            env: "", url: s.url ?? "", headers: "")
                        }
                        .buttonStyle(.borderless)
                        Button {
                            Task { await Agentctl.deleteMCP(target, s.name); await reload() }
                        } label: { Image(systemName: "trash").font(.system(size: 10)) }
                            .buttonStyle(.borderless)
                    }
                    .padding(8)
                    .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 6))
                }

                if (m.cfg?.mcp ?? []).isEmpty {
                    Text("还没有 MCP 服务器").font(.system(size: 11)).foregroundStyle(.tertiary)
                }

                HStack(spacing: 8) {
                    Button("添加服务器…") {
                        edit = MCPDraft(name: "", old: "", type: "stdio", command: "", args: "",
                                        env: "", url: "", headers: "")
                    }
                    Button(checking ? "检查中…" : "检查连接") { Task { await check() } }
                        .disabled(checking)
                    Spacer()
                }

                if !checkOut.isEmpty {
                    Text(checkOut).font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .padding(8)
                        .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 6))
                        .textSelection(.enabled)
                }
                MsgLine(ok: m.msg, err: m.err)
            }
        }
        .task { await reload() }
        .sheet(item: $edit) { d in
            MCPEditor(target: target, draft: d) { await reload() }
        }
    }

    func reload() async { await m.load(target) }

    func check() async {
        checking = true
        checkOut = await Agentctl.mcpCheck(target)
        checking = false
    }
}

struct MCPDraft: Identifiable {
    var id = UUID()
    var name: String
    var old: String
    var type: String
    var command: String
    var args: String
    var env: String
    var url: String
    var headers: String
}

struct MCPEditor: View {
    var target: String
    var draft: MCPDraft
    var done: () async -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var type = "stdio"
    @State private var command = ""
    @State private var args = ""
    @State private var env = ""
    @State private var url = ""
    @State private var headers = ""
    @State private var err = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(draft.old.isEmpty ? "添加 MCP 服务器" : "编辑 \(draft.old)").font(.headline)

            row("名字") {
                TextField("例如 filesystem", text: $name)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 11, design: .monospaced))
            }
            row("类型") {
                Picker("", selection: $type) {
                    Text("stdio（本地命令）").tag("stdio")
                    Text("http").tag("http")
                    Text("sse").tag("sse")
                }
                .labelsHidden().frame(width: 200)
            }

            if type == "stdio" {
                row("命令") {
                    TextField("npx", text: $command).textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                }
                row("参数") {
                    TextField("用空格分隔，例如 -y @modelcontextprotocol/server-filesystem /tmp", text: $args)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                }
                row("环境变量") {
                    TextField("每行 KEY=VALUE", text: $env, axis: .vertical)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                        .lineLimit(2...4)
                }
            } else {
                row("URL") {
                    TextField("https://…", text: $url).textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                }
                row("请求头") {
                    TextField("每行 Key: Value", text: $headers, axis: .vertical)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                        .lineLimit(2...4)
                }
            }

            HStack(spacing: 6) {
                Button("常用：filesystem") {
                    name = "filesystem"; type = "stdio"
                    command = "npx"
                    args = "-y @modelcontextprotocol/server-filesystem /data/agents"
                }
                Button("常用：git") {
                    name = "git"; type = "stdio"; command = "uvx"; args = "mcp-server-git"
                }
                Spacer()
            }
            .font(.system(size: 10))

            if !err.isEmpty { Text(err).font(.system(size: 10)).foregroundStyle(.red) }

            HStack {
                Spacer()
                Button("取消") { dismiss() }
                Button("保存") { Task { await save() } }
                    .keyboardShortcut("s", modifiers: .command)
            }
        }
        .padding(16)
        .frame(width: 560, height: 420)
        .onAppear {
            name = draft.name; type = draft.type; command = draft.command
            args = draft.args; env = draft.env; url = draft.url; headers = draft.headers
        }
    }

    func row<C: View>(_ label: String, @ViewBuilder _ c: () -> C) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.system(size: 10, weight: .medium))
            c()
        }
    }

    func parseKV(_ s: String, sep: String) -> [String: String] {
        var d: [String: String] = [:]
        for line in s.split(separator: "\n") {
            let l = line.trimmingCharacters(in: .whitespaces)
            if let r = l.range(of: sep) {
                let k = String(l[l.startIndex..<r.lowerBound]).trimmingCharacters(in: .whitespaces)
                let v = String(l[r.upperBound...]).trimmingCharacters(in: .whitespaces)
                if !k.isEmpty { d[k] = v }
            }
        }
        return d
    }

    func save() async {
        var spec: [String: Any] = ["name": name, "old": draft.old, "type": type]
        if type == "stdio" {
            spec["command"] = command
            spec["args"] = args.split(separator: " ").map(String.init).filter { !$0.isEmpty }
            let e = parseKV(env, sep: "=")
            if !e.isEmpty { spec["env"] = e }
        } else {
            spec["url"] = url
            let h = parseKV(headers, sep: ":")
            if !h.isEmpty { spec["headers"] = h }
        }
        let (ok, e) = await Agentctl.saveMCP(target, spec: spec)
        if ok {
            await done()
            dismiss()
        } else {
            err = "保存失败：\(e)"
        }
    }
}

// MARK: - 插件

struct PluginsPane: View {
    var target: String
    @StateObject private var m = PaneModel()

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            PaneHeader(title: "插件", hint: "插件目录里的每个子目录算一个插件。放进去后要重开会话才生效。",
                       reload: { Task { await reload() } })
            if m.loading {
                ProgressView().controlSize(.small)
            } else {
                if let ps = m.cfg?.plugins, !ps.isEmpty {
                    ForEach(ps) { p in
                        HStack {
                            Image(systemName: "puzzlepiece.extension").foregroundStyle(.secondary)
                            Text(p.name).font(.system(size: 12, design: .monospaced))
                            Spacer()
                        }
                        .padding(8)
                        .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 6))
                    }
                } else {
                    Text("没有额外插件").font(.system(size: 11)).foregroundStyle(.tertiary)
                }
                Text("目录：\((m.cfg?.cfg ?? "") )/plugins")
                    .font(.system(size: 10, design: .monospaced)).foregroundStyle(.tertiary)
                    .textSelection(.enabled)
            }
        }
        .task { await reload() }
    }

    func reload() async { await m.load(target) }
}

// MARK: - 自主巡检（只对 router）

struct AutopilotPane: View {
    @StateObject private var m = PaneModel()
    @State private var status: AutoStatus?
    @State private var msg = ""
    @State private var cooldown = 20

    struct AutoStatus: Codable {
        var enabled: Bool
        var cooldownMin: Int
        var runsToday: Int
        var router: String
        var pending: Int
        var items: [Item]?
        enum CodingKeys: String, CodingKey {
            case enabled, router, pending, items
            case cooldownMin = "cooldown_min"
            case runsToday = "runs_today"
        }
        struct Item: Codable, Hashable {
            var kind: String
            var who: String?
            var what: String?
            var minutes: Int?
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            PaneHeader(title: "自主巡检",
                       hint: "打开后，cron 每 10 分钟问一次 router：有没有该处理的事。router 在跑任务、或者没有待办时直接不启动，不会空转。",
                       reload: { Task { await reload() } })

            if let s = status {
                HStack(spacing: 12) {
                    Toggle("开启", isOn: Binding(
                        get: { s.enabled },
                        set: { v in Task { await setEnabled(v) } }
                    ))
                    .toggleStyle(.switch)
                    Text("router：\(s.router)").font(.system(size: 11)).foregroundStyle(.secondary)
                    Text("今天跑了 \(s.runsToday) 次").font(.system(size: 11)).foregroundStyle(.tertiary)
                }

                HStack(spacing: 8) {
                    Text("冷却").font(.system(size: 11))
                    TextField("20", value: $cooldown, format: .number)
                        .textFieldStyle(.roundedBorder).frame(width: 60)
                    Text("分钟").font(.system(size: 11))
                    Button("保存") { Task { await setCooldown() } }
                    Spacer()
                }

                Divider()

                Text("当前待处理：\(s.pending) 项").font(.system(size: 12, weight: .medium))
                ForEach(Array((s.items ?? []).enumerated()), id: \.offset) { _, i in
                    HStack(alignment: .top, spacing: 6) {
                        Text(i.kind).font(.system(size: 9, design: .monospaced))
                            .padding(.horizontal, 4).padding(.vertical, 1)
                            .background(Color.primary.opacity(0.06), in: Capsule())
                        VStack(alignment: .leading, spacing: 1) {
                            Text(i.what ?? "").font(.system(size: 11))
                            if let m = i.minutes, m > 0 {
                                Text("\(m) 分钟没动").font(.system(size: 9)).foregroundStyle(.tertiary)
                            }
                        }
                    }
                }

                Button("立刻巡检一次") { Task { await tick() } }
                    .font(.system(size: 11))
                if !msg.isEmpty {
                    Text(msg).font(.system(size: 10)).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            } else {
                ProgressView().controlSize(.small)
            }
        }
        .task { await reload() }
    }

    func reload() async {
        let (_, out) = await Tool.collect(
            Agentctl.env + "\n" + "\(Agentctl.bin) autopilot status", timeout: 30)
        status = try? JSONDecoder().decode(AutoStatus.self, from: Data(out.utf8))
        cooldown = status?.cooldownMin ?? 20
    }

    func setEnabled(_ v: Bool) async {
        _ = await Tool.collect(Agentctl.env + "\n" + "\(Agentctl.bin) autopilot \(v ? "on" : "off")", timeout: 30)
        await reload()
    }

    func setCooldown() async {
        _ = await Tool.collect(
            Agentctl.env + "\n" + "\(Agentctl.bin) autopilot cooldown \(cooldown)", timeout: 30)
        await reload()
    }

    func tick() async {
        msg = "巡检中…"
        let (_, out) = await Tool.collect(
            Agentctl.env + "\n" + "\(Agentctl.bin) autopilot tick --force", timeout: 60)
        if let d = out.data(using: .utf8),
           let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
            if let started = o["started"] as? Bool, started {
                msg = "已启动巡检任务 \(o["job"] as? String ?? "")"
            } else {
                msg = "没有启动：" + ((o["reason"] as? String) ?? "")
            }
        } else {
            msg = String(out.prefix(200))
        }
        await reload()
    }
}
