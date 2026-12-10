import SwiftUI
import AppKit

@main
struct RouterApp: App {
    @StateObject private var store = Store()

    init() {
        if CommandLine.arguments.contains("--selftest") {
            Task { @MainActor in
                await runSelfTest()
                exit(0)
            }
        }
        if CommandLine.arguments.contains("--rewindtest") {
            Task { @MainActor in await runRewindTest(); exit(0) }
        }
        if CommandLine.arguments.contains("--cmdtest") {
            Task { @MainActor in await runCmdTest(); exit(0) }
        }
        if CommandLine.arguments.contains("--sidetest") {
            Task { @MainActor in await runSideTest(); exit(0) }
        }
        if CommandLine.arguments.contains("--forktest") {
            Task { @MainActor in
                await runForkTest()
                exit(0)
            }
        }
        if CommandLine.arguments.contains("--ops") {
            Task { @MainActor in
                await runOps()
                exit(0)
            }
        }
        if CommandLine.arguments.contains("--probe") {
            Task { @MainActor in
                await runProbe()
                exit(0)
            }
        }
    }

    var body: some Scene {
        WindowGroup("Router") {
            MainView()
                .environmentObject(store)
                .frame(minWidth: 900, minHeight: 560)
                .task { await store.startup() }
        }
        .windowToolbarStyle(.unifiedCompact)
        Window("设置", id: "settings") {
            SettingsView().environmentObject(store)
        }
        .defaultSize(width: 860, height: 660)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("新会话") { store.newSession() }
                    .keyboardShortcut("n", modifiers: .command)
            }
            CommandGroup(after: .sidebar) {
                Button("刷新") { Task { await store.refreshAll() } }
                    .keyboardShortcut("r", modifiers: .command)
            }
        }
    }
}

struct MainView: View {
    @EnvironmentObject var store: Store
    @Environment(\.openWindow) private var openWindow
    @State private var showTasks = false
    @State private var showDocs = false
    @State private var showNew = false
    @State private var showBeat = false
    @State private var showConfig = false

    var stuckCount: Int {
        store.beats.filter { $0.state == "stuck" }.count
    }

    var body: some View {
        NavigationSplitView {
            TargetSidebar()
                .navigationSplitViewColumnWidth(min: 200, ideal: 225, max: 300)
        } content: {
            SessionColumn()
                .navigationSplitViewColumnWidth(min: 180, ideal: 215, max: 300)
        } detail: {
            // 右侧文档预览：中间的分隔线可以拖动调宽窄
            HSplitView {
                VStack(spacing: 0) {
                    TargetHeader()
                    Divider()
                    ChatView()
                }
                .frame(minWidth: 380)
                if let path = store.previewFilePath {
                    FilePreviewPanel(path: path)
                        .frame(minWidth: 340, idealWidth: 520)
                        .environmentObject(store)
                }
            }
            .toolbar {
                ToolbarItemGroup(placement: .primaryAction) {
                    Button {
                        showBeat.toggle()
                    } label: {
                        Label("心跳", systemImage: stuckCount > 0
                              ? "exclamationmark.heart.fill" : "heart")
                    }
                    .popover(isPresented: $showBeat, arrowEdge: .bottom) {
                        HeartbeatPanel().environmentObject(store)
                    }

                    Button {
                        showDocs.toggle()
                    } label: {
                        Label("文档", systemImage: "doc.text.magnifyingglass")
                    }
                    .help("这个 worker 最近写过、改过的文档，点开在右侧预览")
                    .popover(isPresented: $showDocs, arrowEdge: .bottom) {
                        DocsPanel(shown: $showDocs).environmentObject(store)
                    }

                    Button {
                        showTasks.toggle()
                    } label: {
                        Label("任务", systemImage: "checklist")
                    }
                    .popover(isPresented: $showTasks, arrowEdge: .bottom) {
                        TasksPanel().environmentObject(store)
                    }

                    Button {
                        openWindow(id: "settings")
                    } label: {
                        Label("设置", systemImage: "slider.horizontal.3")
                    }
                    .help("router 和每个 worker 的独立设置：模型、权限、提示词、API、skills、MCP")

                    Button {
                        showNew = true
                    } label: {
                        Label("新建 worker", systemImage: "person.badge.plus")
                    }
                }
            }
            .sheet(isPresented: $showNew) {
                NewWorkerSheet().environmentObject(store)
            }
        }
    }
}

// MARK: - 左：目标列表

struct TargetSidebar: View {
    @EnvironmentObject var store: Store

    var body: some View {
        List(selection: Binding(
            get: { store.currentTarget },
            set: { v in
                guard let v else { return }
                // 推迟到下一拍，避免在表格视图回调里同步改状态
                DispatchQueue.main.async { store.select(v) }
            }
        )) {
            Section("Router") {
                ForEach(store.targets.filter { $0.name == "router" }) { t in
                    TargetRow(t: t).tag(t.name)
                }
            }
            Section {
                ForEach(store.targets.filter { $0.name != "router" }) { t in
                    TargetRow(
                        t: t,
                        beat: store.beat(t.name),
                        toggling: store.togglingSched.contains(t.name),
                        onToggleSched: t.hasSched ? { enabled in
                            Task { await store.setWorkerSchedule(t.name, enabled: enabled) }
                        } : nil
                    )
                    .tag(t.name)
                    .contextMenu {
                        if t.hasSched {
                            Button(t.isPaused ? "恢复自动调度" : "暂停自动调度（休息）") {
                                Task { await store.setWorkerSchedule(t.name, enabled: t.isPaused) }
                            }
                            Divider()
                        }
                        Button("配置 skills / MCP…") {
                            store.select(t.name)
                            NotificationCenter.default.post(name: .openConfig, object: nil)
                        }
                        Button("在这里新建会话") {
                            store.select(t.name)
                            DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) {
                                store.newSession()
                            }
                        }
                        Divider()
                        Button("删除 worker…", role: .destructive) {
                            store.pendingDeleteWorker = t.name
                        }
                    }
                }
            } header: {
                HStack {
                    Text("Workers")
                    Spacer()
                    Button {
                        NotificationCenter.default.post(name: .newWorker, object: nil)
                    } label: {
                        Image(systemName: "plus").font(.system(size: 9))
                    }
                    .buttonStyle(.borderless)
                    .help("新建 worker")
                }
            }
        }
        .listStyle(.sidebar)
        .overlay {
            if store.targets.isEmpty {
                ProgressView().controlSize(.small)
            }
        }
    }
}

struct TargetRow: View {
    var t: Target
    var beat: Beat? = nil
    var toggling: Bool = false
    var onToggleSched: ((Bool) -> Void)? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 5) {
                Circle()
                    .fill(dotColor)
                    .frame(width: 6, height: 6)
                Text(t.name)
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(t.isPaused ? .secondary : .primary)
                if t.isPaused {
                    Text("休眠")
                        .font(.system(size: 8, weight: .medium))
                        .padding(.horizontal, 4).padding(.vertical, 1)
                        .background(Color.orange.opacity(0.14), in: Capsule())
                        .foregroundStyle(.orange)
                }
                Spacer(minLength: 2)
                if t.kind == "codex" {
                    Text("codex").font(.system(size: 8)).foregroundStyle(.teal)
                }
                if t.hasSched, let toggle = onToggleSched {
                    Toggle("", isOn: Binding(
                        get: { !t.isPaused },
                        set: { toggle($0) }
                    ))
                    .labelsHidden()
                    .toggleStyle(.switch)
                    .controlSize(.mini)
                    .disabled(toggling)
                    .help(t.isPaused
                          ? "自动调度已暂停\((t.pauseNote ?? "").isEmpty ? "" : "（\(t.pauseNote!)）")。点击恢复；暂停期间仍可手动对话。"
                          : "自动调度运行中。点击关闭即可让该 worker 暂停自动唤醒（仍可手动对话）。")
                }
            }
            Text(t.lastTitle)
                .font(.system(size: 10))
                .foregroundStyle(.secondary)
                .lineLimit(1)

            if let b = beat, b.state == "stuck" {
                Text("可能卡住 · 空闲 \(b.idleText)")
                    .font(.system(size: 9))
                    .foregroundStyle(.orange)
            }

            // 最近一次任务失败了：把原因摆出来，不用点进去才看得见
            if let j = t.lastJob, j.failed {
                HStack(alignment: .top, spacing: 3) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 8))
                    Text(Self.oneLine(j.error))
                        .font(.system(size: 9))
                        .lineLimit(2)
                }
                .foregroundStyle(.red.opacity(0.9))
                .help(j.error ?? "任务出错")
            }

            if t.tokens > 0 {
                HStack(spacing: 5) {
                    ContextBar(percent: t.percent, width: 54, height: 3)
                    Text(String(format: "%.0f%%", t.percent))
                        .font(.system(size: 9))
                        .foregroundStyle(.tertiary)
                        .monospacedDigit()
                    Spacer()
                    Text("\(t.sessions) 段")
                        .font(.system(size: 9))
                        .foregroundStyle(.quaternary)
                }
            }
        }
        .padding(.vertical, 2)
    }

    /// 报错往往多行，侧栏里压成一行给个大意
    static func oneLine(_ s: String?) -> String {
        let t = (s ?? "").split(separator: "\n")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
            .joined(separator: " · ")
        return t.isEmpty ? "任务出错（没有错误信息）" : t
    }

    var dotColor: Color {
        if t.lastJob?.failed == true { return .red }
        switch beat?.state {
        case "running": return .green
        case "stuck": return .orange
        case "asleep": return .purple.opacity(0.6)
        case "idle": return t.isPaused ? .orange.opacity(0.45) : .secondary.opacity(0.4)
        default:
            if t.running { return .green }
            return t.isPaused ? .orange.opacity(0.45) : .secondary.opacity(0.35)
        }
    }
}

extension Notification.Name {
    static let newWorker = Notification.Name("RouterNewWorker")
    static let openConfig = Notification.Name("RouterOpenConfig")
}

struct ContextBar: View {
    var percent: Double
    var width: CGFloat = 100
    var height: CGFloat = 5

    var color: Color {
        switch percent {
        case ..<50: return .green
        case ..<75: return .yellow
        default: return .red
        }
    }

    var body: some View {
        ZStack(alignment: .leading) {
            Capsule().fill(Color.primary.opacity(0.10))
            Capsule()
                .fill(color)
                .frame(width: max(2, width * min(percent, 100) / 100))
        }
        .frame(width: width, height: height)
    }
}

// MARK: - 中：会话列表

struct SessionColumn: View {
    @EnvironmentObject var store: Store
    @State private var renaming: SideRow?
    @State private var renameText = ""
    @State private var newGroup = ""
    @State private var askGroup = false
    @State private var showArchived = false
    @State private var confirmDelete: SideRow?

    var visible: [SideRow] {
        store.rows.filter { showArchived || !$0.archived }
    }

    var pinned: [SideRow] { visible.filter { $0.pinned } }
    var ungrouped: [SideRow] { visible.filter { !$0.pinned && $0.group == nil } }

    func inGroup(_ g: String) -> [SideRow] {
        visible.filter { !$0.pinned && $0.group == g }
    }

    var groups: [String] {
        store.meta.groups[store.currentTarget] ?? []
    }

    /// 折叠起来的分组名，换行分隔；「自动」默认折叠。
    @AppStorage("collapsedGroups") private var collapsedRaw = "自动"
    private var collapsed: Set<String> { Set(collapsedRaw.split(separator: "\n").map(String.init)) }
    private func toggleCollapse(_ g: String) {
        var c = collapsed
        if c.contains(g) { c.remove(g) } else { c.insert(g) }
        collapsedRaw = c.sorted().joined(separator: "\n")
    }

    /// 折叠时仍然露出来的行：正在跑的、当前选中的，不然在跑的会话就看不见了。
    private func shown(_ g: String, _ items: [SideRow]) -> [SideRow] {
        guard collapsed.contains(g) else { return items }
        return items.filter { store.runningSids.contains($0.sid) || $0.sid == store.currentSid }
    }

    @ViewBuilder
    private func groupHeader(_ g: String, label: String, icon: String? = nil, tint: Color = .secondary,
                             items: [SideRow]) -> some View {
        let isCollapsed = collapsed.contains(g)
        let running = items.filter { store.runningSids.contains($0.sid) }.count
        Button {
            withAnimation(.easeInOut(duration: 0.15)) { toggleCollapse(g) }
        } label: {
            HStack(spacing: 4) {
                Image(systemName: "chevron.right")
                    .font(.system(size: 7, weight: .bold))
                    .rotationEffect(.degrees(isCollapsed ? 0 : 90))
                    .foregroundStyle(.tertiary)
                    .frame(width: 8)
                if let icon {
                    Image(systemName: icon).font(.system(size: 8)).foregroundStyle(tint)
                }
                Text(label).font(.system(size: 10)).foregroundStyle(tint)
                Text("\(items.count)").font(.system(size: 9)).foregroundStyle(.tertiary)
                if running > 0 {
                    ProgressView().controlSize(.mini).scaleEffect(0.6).frame(width: 10, height: 10)
                    Text("\(running) 在跑").font(.system(size: 9)).foregroundStyle(.green)
                }
                Spacer()
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(isCollapsed ? "展开" : "折叠（在跑的和当前选中的仍会显示）")
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 6) {
                Text("会话").font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Button {
                    showArchived.toggle()
                } label: {
                    Image(systemName: showArchived ? "archivebox.fill" : "archivebox")
                        .font(.system(size: 9))
                }
                .buttonStyle(.borderless)
                .help(showArchived ? "隐藏归档" : "显示归档")
                Button {
                    store.newSession()
                } label: {
                    Image(systemName: "plus").font(.system(size: 10))
                }
                .buttonStyle(.borderless)
                .help("新会话 ⌘N")
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)

            Divider()

            List(selection: Binding(
                get: { store.currentSid },
                set: { v in
                    // 选中值没变（程序自己改 currentSid 引起的回调）就不重载
                    guard let v, v != store.currentSid else { return }
                    DispatchQueue.main.async { Task { await store.loadTranscript(v) } }
                }
            )) {
                if !pinned.isEmpty {
                    Section("置顶") {
                        ForEach(pinned) { r in row(r) }
                    }
                }
                // 「自动」分组：router/weclaw/cron 发起的会话，系统自动归入，显示在上方
                let autoItems = inGroup("自动")
                if !autoItems.isEmpty {
                    Section(header: groupHeader("自动", label: "自动", icon: "bolt.fill", tint: .teal,
                                                items: autoItems)) {
                        ForEach(shown("自动", autoItems)) { r in row(r) }
                    }
                }
                Section(header: groupHeader("未分组", label: "未分组", items: ungrouped)) {
                    ForEach(shown("未分组", ungrouped)) { r in row(r) }
                }
                ForEach(groups.filter { $0 != "自动" }, id: \.self) { g in
                    let items = inGroup(g)
                    Section(header: groupHeader(g, label: g, items: items)) {
                        if items.isEmpty && !collapsed.contains(g) {
                            Text("空").font(.system(size: 9)).foregroundStyle(.tertiary)
                        }
                        ForEach(shown(g, items)) { r in row(r) }
                    }
                }
            }
            .listStyle(.sidebar)

            if store.rows.isEmpty {
                Text("这个目标还没有历史").font(.caption2).foregroundStyle(.tertiary)
                    .padding(8)
            }
        }
        .sheet(item: $renaming) { r in
            RenameSheet(title: r.title) { t in
                store.rename(r.sid, t)
                renaming = nil
            } onCancel: { renaming = nil }
        }
        .sheet(isPresented: $askGroup) {
            GroupSheet(groups: groups) { name in
                store.newGroup(name)
                askGroup = false
            } onCancel: { askGroup = false }
        }
        .confirmationDialog("删除这段会话？", isPresented: Binding(
            get: { confirmDelete != nil },
            set: { if !$0 { confirmDelete = nil } }
        ), presenting: confirmDelete) { r in
            Button("删除", role: .destructive) {
                Task { await store.deleteSession(r.sid) }
                confirmDelete = nil
            }
            Button("取消", role: .cancel) { confirmDelete = nil }
        } message: { r in
            Text("「\(r.title)」的对话记录会从 \(Agentctl.host) 上删掉，不能恢复。")
        }
    }

    @ViewBuilder
    func row(_ r: SideRow) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 4) {
                if r.isFork {
                    Image(systemName: "arrow.triangle.branch")
                        .font(.system(size: 8))
                        .foregroundStyle(.blue)
                }
                if store.runningSids.contains(r.sid) {
                    ProgressView()
                        .controlSize(.mini)
                        .scaleEffect(0.7)
                        .frame(width: 10, height: 10)
                        .help("这段会话有任务正在跑")
                }
                Text(r.title).font(.system(size: 11)).lineLimit(2)
                if r.archived {
                    Image(systemName: "archivebox")
                        .font(.system(size: 8))
                        .foregroundStyle(.tertiary)
                }
                Spacer(minLength: 0)
            }
            HStack(spacing: 5) {
                Text(r.subtitle)
                if r.percent > 0 {
                    Text(String(format: "%.0f%%", r.percent))
                        .foregroundStyle(r.percent > 70 ? .red : .secondary)
                }
            }
            .font(.system(size: 9))
            .foregroundStyle(.tertiary)
        }
        .padding(.vertical, 1)
        .tag(r.sid)
        .contextMenu {
            Button("Fork") { store.fork(r.sid) }
                .keyboardShortcut("f")
            Button("Rename…") { renaming = r; renameText = r.title }
                .keyboardShortcut("r")
            Button(r.pinned ? "Unpin" : "Pin") { store.togglePin(r.sid) }
                .keyboardShortcut("p")
            Button(r.archived ? "Unarchive" : "Archive") { store.toggleArchive(r.sid) }
                .keyboardShortcut("a")
            Divider()
            Menu("Move to group") {
                Button("不分组") { store.setGroup(r.sid, nil) }
                ForEach(groups, id: \.self) { g in
                    Button(g) { store.setGroup(r.sid, g) }
                }
                Divider()
                Button("新建分组…") { newGroup = ""; askGroup = true }
            }
            Divider()
            Button("Delete…", role: .destructive) { confirmDelete = r }
                .keyboardShortcut(.delete, modifiers: [])
        }
    }
}

struct RenameSheet: View {
    var title: String
    var onOK: (String) -> Void
    var onCancel: () -> Void
    @State private var text = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("重命名会话").font(.headline)
            TextField("标题", text: $text).textFieldStyle(.roundedBorder)
            HStack {
                Spacer()
                Button("取消") { onCancel() }
                Button("确定") { onOK(text) }
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(18)
        .frame(width: 380)
        .onAppear { text = title }
    }
}

struct GroupSheet: View {
    var groups: [String]
    var onOK: (String) -> Void
    var onCancel: () -> Void
    @State private var text = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("新建分组").font(.headline)
            TextField("组名", text: $text).textFieldStyle(.roundedBorder)
            if !groups.isEmpty {
                Text("已有：" + groups.joined(separator: "、"))
                    .font(.caption2).foregroundStyle(.secondary)
            }
            HStack {
                Spacer()
                Button("取消") { onCancel() }
                Button("创建") { onOK(text) }
                    .keyboardShortcut(.defaultAction)
                    .disabled(text.isEmpty)
            }
        }
        .padding(18)
        .frame(width: 360)
    }
}

// MARK: - 右上：目标信息

struct TargetHeader: View {
    @EnvironmentObject var store: Store
    @State private var custom = ""

    var body: some View {
        HStack(spacing: 10) {
            if let t = store.target {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text(t.name).font(.system(size: 13, weight: .semibold))
                        if t.branch != "-" {
                            Text(t.branch)
                                .font(.system(size: 9, design: .monospaced))
                                .padding(.horizontal, 5).padding(.vertical, 1)
                                .background(Color.primary.opacity(0.07), in: Capsule())
                        }
                        if t.dirty > 0 {
                            Text("\(t.dirty) 改动")
                                .font(.system(size: 9))
                                .foregroundStyle(.orange)
                        }
                    }
                    Text(t.cwd)
                        .font(.system(size: 9, design: .monospaced))
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
            }

            Spacer()

            if let t = store.target, t.hasSched {
                HStack(spacing: 6) {
                    Image(systemName: t.isPaused ? "moon.zzz.fill" : "bolt.circle.fill")
                        .font(.system(size: 11))
                        .foregroundStyle(t.isPaused ? .orange : .green)
                    Text(t.isPaused ? "自动调度已休眠" : "自动调度运行中")
                        .font(.system(size: 10, weight: .medium))
                        .foregroundStyle(t.isPaused ? .orange : .secondary)
                    Toggle("", isOn: Binding(
                        get: { !t.isPaused },
                        set: { v in Task { await store.setWorkerSchedule(t.name, enabled: v) } }
                    ))
                    .labelsHidden()
                    .toggleStyle(.switch)
                    .controlSize(.mini)
                    .disabled(store.togglingSched.contains(t.name))
                }
                .padding(.horizontal, 8).padding(.vertical, 4)
                .background(
                    t.isPaused ? Color.orange.opacity(0.11) : Color.primary.opacity(0.05),
                    in: Capsule()
                )
                .help(t.isPaused
                      ? "定时与事件自动唤醒已暂停\((t.pauseNote ?? "").isEmpty ? "" : "（\(t.pauseNote!)）")；手动发消息不受影响"
                      : "定时与事件自动唤醒已开启；关闭后让该 worker 暂时休息")
            }

            // 上下文
            VStack(alignment: .trailing, spacing: 2) {
                HStack(spacing: 5) {
                    Text("上下文").font(.system(size: 9)).foregroundStyle(.tertiary)
                    Text("\(fmt(store.tokens)) / 1M")
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
                ContextBar(percent: store.percent, width: 110, height: 5)
            }

        }
        // 模型和权限档位已挪到输入框下方，顶栏只放名字和上下文，窄窗口下也不会被撑高
        .lineLimit(1)
        .padding(.horizontal, 12)
        .padding(.vertical, 7)
    }

    func fmt(_ n: Int) -> String {
        n >= 1000 ? String(format: "%.1fk", Double(n) / 1000) : "\(n)"
    }
}

// MARK: - 任务面板

struct TasksPanel: View {
    @EnvironmentObject var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("任务").font(.headline)
                Spacer()
                Button {
                    Task { await store.refreshTodos() }
                } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless)
            }
            .padding(.horizontal, 12).padding(.top, 10).padding(.bottom, 6)

            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if !store.todos.isEmpty {
                        VStack(alignment: .leading, spacing: 5) {
                            Text("TODO（来自 agent 的 TodoWrite）")
                                .font(.system(size: 10, weight: .semibold))
                                .foregroundStyle(.secondary)
                            ForEach(store.todos, id: \.content) { td in
                                HStack(alignment: .top, spacing: 6) {
                                    Image(systemName: icon(td.status))
                                        .font(.system(size: 9))
                                        .foregroundStyle(color(td.status))
                                        .padding(.top, 2)
                                    Text(td.content)
                                        .font(.system(size: 11))
                                        .strikethrough(td.status == "completed")
                                        .foregroundStyle(td.status == "completed" ? .secondary : .primary)
                                }
                            }
                        }
                    }

                    if !store.tasks.isEmpty {
                        VStack(alignment: .leading, spacing: 5) {
                            Text("任务板 INDEX.md")
                                .font(.system(size: 10, weight: .semibold))
                                .foregroundStyle(.secondary)
                            ForEach(store.tasks) { r in
                                HStack(alignment: .top, spacing: 6) {
                                    Text(stateIcon(r.state)).font(.system(size: 10))
                                    VStack(alignment: .leading, spacing: 1) {
                                        Text(r.task).font(.system(size: 11))
                                        Text("\(r.worker) · \(r.state)")
                                            .font(.system(size: 9))
                                            .foregroundStyle(.secondary)
                                    }
                                }
                            }
                        }
                    }

                    if store.todos.isEmpty && store.tasks.isEmpty {
                        Text("还没有任务记录。").font(.caption).foregroundStyle(.secondary)
                    }
                }
                .padding(12)
            }
        }
        .frame(width: 380, height: 420)
    }

    func stateIcon(_ s: String) -> String {
        if s.contains("完成") || s.contains("done") { return "✅" }
        if s.contains("进行") || s.contains("running") { return "🔄" }
        if s.contains("失败") || s.contains("blocked") { return "⛔️" }
        return "⬜️"
    }

    func icon(_ s: String) -> String {
        switch s {
        case "completed": return "checkmark.circle.fill"
        case "in_progress": return "circle.dotted"
        default: return "circle"
        }
    }

    func color(_ s: String) -> Color {
        switch s {
        case "completed": return .green
        case "in_progress": return .blue
        default: return .secondary
        }
    }
}
