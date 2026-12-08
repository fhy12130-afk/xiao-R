import SwiftUI
import AppKit
import UniformTypeIdentifiers

struct ChatView: View {
    @EnvironmentObject var store: Store
    @State private var draft = ""
    @State private var attachments: [String] = []
    @State private var showSlash = false
    @State private var uploading = false
    @State private var dropTarget = false
    @FocusState private var focused: Bool

    @State private var showRewind = false

    /// 输入法是否还在组词（拼音候选框开着、还没上屏）。
    /// 组词中按回车是「选中候选字」，不能当成发送。
    static func imeComposing() -> Bool {
        if let tv = NSApp.keyWindow?.firstResponder as? NSTextView, tv.hasMarkedText() {
            return true
        }
        // 兜底：输入源那边还有未提交的组串
        if let ctx = NSTextInputContext.current, ctx.client != nil {
            return false
        }
        return false
    }

    /// 对话内命令：内建的 + 这个 worker 自己装的 skill，再补上应用特有的三条。
    var commands: [(String, String, String)] {
        var out: [(String, String, String)] = []
        out.append(("/btw", "旁支提问：不打断主线，答案不留在会话里", "app"))
        out.append(("/subtask", "派个子任务去跑，结果回到这里并保留", "app"))
        out.append(("/rewind", "回退：从某个用户输入处重新开始", "app"))
        for c in store.commands?.builtin ?? [] where c.name != "rewind" {
            out.append(("/" + c.name, c.description, "builtin"))
        }
        for sk in store.commands?.skills ?? [] {
            out.append(("/" + sk.name, sk.description.isEmpty ? "（这个 worker 装的 skill）" : sk.description, "skill"))
        }
        return out
    }

    func filtered(_ q: String) -> [(String, String, String)] {
        let key = q.hasPrefix("/") ? String(q.dropFirst()) : q
        let head = key.split(separator: " ").first.map(String.init) ?? ""
        guard !head.isEmpty else { return commands }
        return commands.filter { $0.0.dropFirst().hasPrefix(head) }
    }

    var body: some View {
        VStack(spacing: 0) {
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        if store.history.isEmpty && store.messages.isEmpty {
                            EmptyHint()
                        }
                        ForEach(mergeHistory(store.history)) { m in
                            HistoryRow(m: m)
                        }
                        if !store.history.isEmpty {
                            HStack {
                                Rectangle().fill(.quaternary).frame(height: 1)
                                Text("以上为历史记录").font(.caption2).foregroundStyle(.tertiary)
                                Rectangle().fill(.quaternary).frame(height: 1)
                            }
                            .padding(.vertical, 4)
                        }
                        ForEach(store.messages) { m in
                            LiveRow(m: m).id(m.id)
                        }
                        Color.clear.frame(height: 1).id("bottom")
                    }
                    .padding(16)
                }
                .onChange(of: store.messages.last?.text) { _, _ in
                    proxy.scrollTo("bottom", anchor: .bottom)
                }
                .onChange(of: store.messages.count) { _, _ in
                    withAnimation { proxy.scrollTo("bottom", anchor: .bottom) }
                }
                // 切会话时历史先清空再载入，count 一定会变；等这一帧排版完再滚到最底
                .onChange(of: store.history.count) { _, _ in
                    DispatchQueue.main.async { proxy.scrollTo("bottom", anchor: .bottom) }
                }
                .onAppear {
                    DispatchQueue.main.async { proxy.scrollTo("bottom", anchor: .bottom) }
                }
            }
            .onDrop(of: [.fileURL, .image], isTargeted: $dropTarget) { providers in
                handleDrop(providers)
                return true
            }
            .overlay {
                if dropTarget {
                    RoundedRectangle(cornerRadius: 10)
                        .strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 2, dash: [6]))
                        .padding(8)
                        .allowsHitTesting(false)
                }
            }

            Divider()
            composer
        }
        .sheet(isPresented: $showRewind) {
            RewindSheet().environmentObject(store)
        }
        .alert("回退到这里？", isPresented: Binding(
            get: { store.pendingRewind != nil },
            set: { if !$0 { store.pendingRewind = nil } }
        )) {
            Button("取消", role: .cancel) { store.pendingRewind = nil }
            Button("回退", role: .destructive) {
                let t = store.pendingRewind ?? ""
                let occ = store.pendingOcc
                store.pendingRewind = nil
                Task {
                    let (ok, msg) = await store.rewindToMessage(t, occ: occ)
                    store.statusLine = msg
                    if !ok { store.notice = msg }
                }
            }
        } message: {
            Text("从这条消息之前重新开始：复制出一段新会话，这条及之后的内容不带过去。原会话保留不动。")
        }
        .alert("从这里分叉？", isPresented: Binding(
            get: { store.pendingFork != nil },
            set: { if !$0 { store.pendingFork = nil } }
        )) {
            Button("取消", role: .cancel) { store.pendingFork = nil }
            Button("分叉") {
                let t = store.pendingFork ?? ""
                let occ = store.pendingOcc
                store.pendingFork = nil
                Task {
                    let (ok, msg) = await store.forkFromMessage(t, occ: occ)
                    store.statusLine = msg
                    if !ok { store.notice = msg }
                }
            }
        } message: {
            Text("保留到这条消息为止，接下去是一段独立的新会话，原会话保留。")
        }
        .alert("没有成功", isPresented: Binding(
            get: { store.notice != nil },
            set: { if !$0 { store.notice = nil } }
        )) {
            Button("好") { store.notice = nil }
        } message: {
            Text(store.notice ?? "")
        }
    }

    // MARK: 输入区

    var composer: some View {
        VStack(spacing: 6) {
            if !attachments.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(attachments, id: \.self) { p in
                            HStack(spacing: 4) {
                                Image(systemName: Store.isImage(p) ? "photo" : "doc")
                                    .font(.system(size: 9))
                                Text((p as NSString).lastPathComponent)
                                    .font(.system(size: 10))
                                    .lineLimit(1)
                                Button {
                                    attachments.removeAll { $0 == p }
                                } label: {
                                    Image(systemName: "xmark")
                                        .font(.system(size: 8))
                                }
                                .buttonStyle(.borderless)
                            }
                            .padding(.horizontal, 7).padding(.vertical, 3)
                            .background(Color.accentColor.opacity(0.12), in: Capsule())
                        }
                    }
                    .padding(.horizontal, 12)
                }
            }

            if showSlash {
                ScrollView {
                    VStack(alignment: .leading, spacing: 0) {
                        ForEach(filtered(draft), id: \.0) { cmd, desc, kind in
                            Button {
                                if cmd == "/rewind" {
                                    showSlash = false
                                    draft = ""
                                    Task { await store.loadCheckpoints() }
                                    showRewind = true
                                } else if cmd == "/btw" || cmd == "/subtask" {
                                    draft = cmd + " "
                                    showSlash = false
                                    focused = true
                                } else {
                                    draft = cmd + " "
                                    showSlash = false
                                    focused = true
                                }
                            } label: {
                                HStack(spacing: 8) {
                                    Text(cmd)
                                        .font(.system(size: 11, weight: .medium, design: .monospaced))
                                        .frame(width: 96, alignment: .leading)
                                    Text(desc)
                                        .font(.system(size: 11))
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                    Spacer()
                                    if kind != "builtin" {
                                        Text(kind == "skill" ? "skill" : "应用")
                                            .font(.system(size: 8))
                                            .foregroundStyle(kind == "skill" ? Color.blue : Color.purple)
                                    }
                                }
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5)
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }
                        if filtered(draft).isEmpty {
                            Text("没有匹配的命令").font(.system(size: 10))
                                .foregroundStyle(.tertiary).padding(10)
                        }
                    }
                    .padding(.vertical, 4)
                }
                .frame(maxHeight: 180)
                .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(.quaternary))
                .padding(.horizontal, 12)
            }

            HStack(alignment: .bottom, spacing: 8) {
                Menu {
                    Button("选择文件…") { pickFiles() }
                    Button("选择图片…") { pickFiles(imagesOnly: true) }
                } label: {
                    Image(systemName: "paperclip").font(.system(size: 15))
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .frame(width: 24)
                .help("附件（也可直接拖进来，或 ⌘V 粘贴图片）")

                TextEditor(text: $draft)
                    .font(.system(size: 13))
                    .focused($focused)
                    .frame(minHeight: 40, maxHeight: 130)
                    .scrollContentBackground(.hidden)
                    .padding(6)
                    .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(.separator))
                    .overlay(alignment: .topLeading) {
                        if draft.isEmpty {
                            Text("对 \(store.currentTarget) 说点什么…  ⌘↩ 发送，输入 / 看命令")
                                .foregroundStyle(.tertiary)
                                .padding(.horizontal, 11)
                                .padding(.vertical, 14)
                                .allowsHitTesting(false)
                        }
                    }
                    .onChange(of: draft) { _, v in
                        showSlash = v.hasPrefix("/") && !v.contains("\n")
                    }
                    .onKeyPress(.tab) {
                        if showSlash, let first = filtered(draft).first {
                            draft = first.0 + " "
                            showSlash = false
                            return .handled
                        }
                        return .ignored
                    }
                    .onKeyPress(.return) {
                        // 输入法还在候选状态（比如拼音没上屏）时不能当成发送：
                        // 这时候回车是「选词/上屏」，交给输入法处理。
                        if Self.imeComposing() { return .ignored }
                        // 回车发送；按住 Shift 时不拦，交给编辑器换行
                        if NSEvent.modifierFlags.contains(.shift) { return .ignored }
                        guard !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !attachments.isEmpty
                        else { return .handled }
                        let t = draft, a = attachments
                        draft = ""
                        attachments = []
                        showSlash = false
                        submit(t, a)
                        return .handled
                    }

                VStack(spacing: 6) {
                    Button {
                        let t = draft
                        let a = attachments
                        draft = ""
                        attachments = []
                        showSlash = false
                        submit(t, a)
                    } label: {
                        Image(systemName: "arrow.up.circle.fill").font(.system(size: 22))
                    }
                    .buttonStyle(.borderless)
                    .disabled(draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && attachments.isEmpty)
                    .keyboardShortcut(.return, modifiers: .command)
                    .help("发送 ⌘↩")

                    if store.busy {
                        Button { store.stop() } label: {
                            Image(systemName: "stop.circle.fill").font(.system(size: 18))
                        }
                        .buttonStyle(.borderless)
                    }
                }
                .padding(.bottom, 4)
            }
            .padding(.horizontal, 12)
            .padding(.top, 6)

            HStack(spacing: 10) {
                Picker("", selection: $store.model) {
                    // 每项取值必须不同：取值 = "claude-" + 标签
                    ForEach(["opus-5-5", "sonnet-5-5", "haiku-5-5"], id: \.self) { s in
                        Text(s).tag("claude-" + s)
                    }
                    Text("gpt-6.1-sol").tag("gpt-6.1-sol")
                }
                .labelsHidden()
                .pickerStyle(.menu)
                .fixedSize()
                .controlSize(.mini)
                // 权限档位：存在该 worker 自己的 permission-mode 文件里，下次发送生效
                if store.target?.kind == "claude" {
                    Picker("", selection: Binding(
                        get: { store.perm },
                        set: { v in Task { await store.setPerm(v) } }
                    )) {
                        ForEach(PermMode.allCases) { m in
                            Text(m.label).tag(m)
                        }
                    }
                    .labelsHidden()
                    .pickerStyle(.menu)
                    .fixedSize()
                    .controlSize(.mini)
                    .help(store.perm.hint)
                }
                if uploading {
                    HStack(spacing: 3) {
                        ProgressView().controlSize(.mini)
                        Text("上传中").font(.system(size: 9)).foregroundStyle(.tertiary)
                    }
                }
                Spacer()
                if store.busy {
                    Text(store.statusLine).font(.system(size: 9)).foregroundStyle(.orange)
                }
                if let sid = store.sessionId {
                    Text(String(sid.prefix(8)))
                        .font(.system(size: 9, design: .monospaced))
                        .foregroundStyle(.quaternary)
                        .textSelection(.enabled)
                }
            }
            .padding(.horizontal, 14)
            .padding(.bottom, 6)
        }
    }

    /// 发送前的分派：/btw 走旁支，/subtask 走保留副本的旁支，其余正常发。
    func submit(_ text: String, _ attachments: [String]) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if t.hasPrefix("/btw ") || t == "/btw" {
            let q = String(t.dropFirst(4)).trimmingCharacters(in: .whitespaces)
            guard !q.isEmpty else { draft = "/btw "; return }
            store.askSide(q, keep: false)
            return
        }
        if t.hasPrefix("/subtask ") || t == "/subtask" {
            let q = String(t.dropFirst(8)).trimmingCharacters(in: .whitespaces)
            guard !q.isEmpty else { draft = "/subtask "; return }
            store.askSide(q, keep: true)
            return
        }
        if t == "/rewind" {
            Task { await store.loadCheckpoints() }
            showRewind = true
            return
        }
        store.send(text, attachments: attachments)
    }

    // MARK: 附件

    func pickFiles(imagesOnly: Bool = false) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        if imagesOnly {
            panel.allowedContentTypes = [.image]
        }
        guard panel.runModal() == .OK else { return }
        let urls = panel.urls
        Task { await upload(urls) }
    }

    func handleDrop(_ providers: [NSItemProvider]) {
        Task {
            var urls: [URL] = []
            for p in providers {
                if p.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) {
                    if let item = try? await p.loadItem(forTypeIdentifier: UTType.fileURL.identifier),
                       let data = item as? Data,
                       let url = URL(dataRepresentation: data, relativeTo: nil) {
                        urls.append(url)
                    }
                }
            }
            await upload(urls)
        }
    }

    func upload(_ urls: [URL]) async {
        guard !urls.isEmpty else { return }
        uploading = true
        for u in urls {
            if let remote = await Agentctl.upload(u) {
                attachments.append(remote)
            }
        }
        uploading = false
    }

    // 粘贴图片：⌘V 时若剪贴板里有图，存成本地临时文件再上传
    func pasteImageIfAny() {
        let pb = NSPasteboard.general
        guard let data = pb.data(forType: .png) ?? pb.data(forType: .tiff) else { return }
        let tmp = FileManager.default.temporaryDirectory
            .appendingPathComponent("paste-\(Int(Date().timeIntervalSince1970)).png")
        try? data.write(to: tmp)
        Task { await upload([tmp]) }
    }
}

// MARK: - 历史行

struct HistoryRow: View {
    @EnvironmentObject var store: Store
    var m: HistMsg

    var body: some View {
        switch m.role {
        case "user":
            HStack {
                Spacer(minLength: 40)
                VStack(alignment: .trailing, spacing: 4) {
                    ForEach(m.blocks) { b in
                        if b.kind == "text" {
                            // 不开 textSelection：开了之后右键会被系统的文本菜单接管，
                            // 就看不到下面的 Rewind/Fork。复制走菜单项。
                            Text(b.text)
                                .font(.system(size: 13))
                                .padding(.horizontal, 11).padding(.vertical, 8)
                                .background(Color.accentColor.opacity(0.14), in: RoundedRectangle(cornerRadius: 10))
                        }
                    }
                }
            }
            .contextMenu {
                MessageMenu(text: m.blocks.first(where: { $0.kind == "text" })?.text ?? "", id: m.id)
            }
        case "tool":
            ToolGroupView(blocks: m.blocks)
                .padding(.leading, 2)
        default:
            VStack(alignment: .leading, spacing: 6) {
                ForEach(segmentBlocks(m.blocks)) { seg in
                    switch seg {
                    case .tools(let bs):
                        ToolGroupView(blocks: bs)
                    case .single(let b):
                        switch b.kind {
                        case "thinking":
                            ThinkingView(text: b.text)
                        default:
                            MarkdownText(b.text)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

// MARK: - 实时行

struct LiveRow: View {
    @EnvironmentObject var store: Store
    var m: ChatMessage

    var body: some View {
        if m.role == "user" {
            HStack {
                Spacer(minLength: 40)
                VStack(alignment: .trailing, spacing: 4) {
                    ForEach(m.blocks) { b in
                        if b.kind == "text" {
                            Text(b.text)
                                .font(.system(size: 13))
                                .padding(.horizontal, 11).padding(.vertical, 8)
                                .background(Color.accentColor.opacity(0.16), in: RoundedRectangle(cornerRadius: 10))
                        }
                    }
                }
            }
            .contextMenu {
                MessageMenu(text: m.blocks.first(where: { $0.kind == "text" })?.text ?? "", id: m.id)
            }
        } else {
            VStack(alignment: .leading, spacing: 7) {
                ForEach(segmentBlocks(m.blocks)) { seg in
                    switch seg {
                    case .tools(let bs):
                        ToolGroupView(blocks: bs)
                    case .single(let b):
                        switch b.kind {
                        case "thinking":
                            ThinkingView(text: b.text)
                        case "error":
                            ErrorBlock(text: b.text)
                        default:
                            MarkdownText(b.text)
                        }
                    }
                }
                if m.blocks.isEmpty && !m.finished {
                    TypingIndicator()
                }
                if m.cost > 0 {
                    Text(String(format: "$%.4f", m.cost))
                        .font(.system(size: 9))
                        .foregroundStyle(.quaternary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

// MARK: - 工具调用折叠

/// 把 blocks 里连续的 tool 段合并成一组，其余各自保留。
enum BlockSegment: Identifiable {
    case tools([Block])
    case single(Block)

    var id: String {
        switch self {
        case .tools(let bs): return "tools-" + (bs.first?.id.uuidString ?? "")
        case .single(let b): return "single-" + b.id.uuidString
        }
    }
}

/// 历史记录里一轮回答被拆成很多条（每次工具调用一条、工具结果又一条），
/// 两条用户消息之间的都并成一条 assistant，后面才能把连续的工具调用折成一组。
func mergeHistory(_ h: [HistMsg]) -> [HistMsg] {
    var out: [HistMsg] = []
    for m in h {
        if m.role == "user" { out.append(m); continue }
        if let last = out.last, last.role != "user" {
            out[out.count - 1].blocks += m.blocks
        } else {
            var c = m
            c.role = "assistant"
            out.append(c)
        }
    }
    return out
}

/// 连续的工具调用（中间夹的思考块也算进去）并成一组；工具结果挂到对应的调用上。
func segmentBlocks(_ blocks: [Block]) -> [BlockSegment] {
    var result: [BlockSegment] = []
    var run: [Block] = []
    func flush() {
        guard !run.isEmpty else { return }
        if run.contains(where: { $0.kind == "tool" }) {
            result.append(.tools(run))
        } else {
            for x in run { result.append(.single(x)) }
        }
        run = []
    }
    for b in blocks {
        switch b.kind {
        case "tool", "thinking":
            run.append(b)
        case "result":
            if let i = run.lastIndex(where: { $0.kind == "tool" && $0.output == nil }) {
                run[i].output = b.text
                if b.error == true { run[i].error = true }
            }
        default:
            flush()
            result.append(.single(b))
        }
    }
    flush()
    return result
}

/// 折叠一组连续工具调用：头部显示 "Ran N commands (M failed) >"，展开后逐行。
struct ToolGroupView: View {
    var blocks: [Block]
    @State private var expanded = false

    private var tools: [Block] { blocks.filter { $0.kind == "tool" } }
    private var failCount: Int { tools.filter { $0.error == true }.count }

    private var label: String {
        let n = tools.count
        let base = n == 1 ? "Ran 1 command" : "Ran \(n) commands"
        return failCount > 0 ? "\(base) (\(failCount) failed)" : base
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Button {
                withAnimation(.easeInOut(duration: 0.15)) { expanded.toggle() }
            } label: {
                HStack(spacing: 5) {
                    Image(systemName: expanded ? "chevron.down" : "chevron.right")
                        .font(.system(size: 9, weight: .medium))
                        .foregroundStyle(.tertiary)
                    Text(label)
                        .font(.system(size: 11))
                        .foregroundStyle(failCount > 0 ? Color.orange : .secondary)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 7).padding(.vertical, 4)
                .background(Color.primary.opacity(0.05), in: RoundedRectangle(cornerRadius: 6))
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if expanded {
                VStack(alignment: .leading, spacing: 3) {
                    ForEach(blocks) { b in
                        if b.kind == "thinking" {
                            ThinkingView(text: b.text)
                        } else {
                            ToolRow(b: b)
                        }
                    }
                }
                .padding(.leading, 12)
            }
        }
    }
}

/// 一次工具调用：点开看完整命令和它的输出。
struct ToolRow: View {
    var b: Block
    @State private var expanded = false

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 5) {
                Image(systemName: b.error == true ? "xmark.circle" : "wrench.and.screwdriver")
                    .font(.system(size: 9))
                    .foregroundStyle(b.error == true ? Color.orange : .blue)
                Text(b.name ?? "工具")
                    .font(.system(size: 11, weight: .medium, design: .monospaced))
                if !b.text.isEmpty {
                    Text(b.text)
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(expanded ? nil : 1)
                }
                Spacer(minLength: 0)
            }
            if expanded, let out = b.output, !out.isEmpty {
                Text(out)
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(b.error == true ? Color.orange : .secondary)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(6)
                    .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 5))
            }
        }
        .padding(.horizontal, 7).padding(.vertical, 3)
        .background(Color.primary.opacity(0.05), in: RoundedRectangle(cornerRadius: 8))
        .contentShape(Rectangle())
        .onTapGesture { expanded.toggle() }
    }
}

/// worker / claude 的报错：显眼地摆在对话里，不用去翻日志才知道哪个挂了。
struct ErrorBlock: View {
    var text: String
    @State private var expanded = false

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 5) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.system(size: 10))
                Text("出错").font(.system(size: 11, weight: .semibold))
                Spacer(minLength: 0)
                if text.count > 200 {
                    Text(expanded ? "收起" : "展开")
                        .font(.system(size: 9))
                        .foregroundStyle(.secondary)
                }
            }
            Text(text.isEmpty ? "（没有错误信息）" : text)
                .font(.system(size: 11, design: .monospaced))
                .textSelection(.enabled)
                .lineLimit(expanded ? nil : 6)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(8)
        .background(Color.red.opacity(0.10), in: RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.red.opacity(0.35)))
        .foregroundStyle(Color.red.opacity(0.95))
        .onTapGesture { if text.count > 200 { expanded.toggle() } }
    }
}

struct ThinkingView: View {
    var text: String
    @State private var expanded = false

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Button {
                expanded.toggle()
            } label: {
                HStack(spacing: 4) {
                    Image(systemName: expanded ? "chevron.down" : "chevron.right")
                        .font(.system(size: 8))
                    Text("思考过程")
                        .font(.system(size: 10, weight: .medium))
                    Text("\(text.count) 字")
                        .font(.system(size: 9))
                        .foregroundStyle(.tertiary)
                }
                .foregroundStyle(.secondary)
            }
            .buttonStyle(.plain)

            if expanded {
                Text(text)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
                    .padding(8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 6))
            }
        }
    }
}

struct EmptyHint: View {
    @EnvironmentObject var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(store.currentTarget == "router" ? "Router" : store.currentTarget)
                .font(.title2.bold())
            Text(store.target?.cwd ?? "")
                .font(.system(size: 11, design: .monospaced))
                .foregroundStyle(.tertiary)
            Text("直接在这里对它说话。可以拖文件进来，输入 / 看可用命令。")
                .font(.callout)
                .foregroundStyle(.secondary)
        }
        .padding(.vertical, 16)
    }
}

struct TypingIndicator: View {
    @State private var phase = 0
    let timer = Timer.publish(every: 0.45, on: .main, in: .common).autoconnect()

    var body: some View {
        Text(String(repeating: "•", count: phase + 1))
            .font(.system(size: 15, weight: .bold))
            .foregroundStyle(.secondary)
            .onReceive(timer) { _ in phase = (phase + 1) % 3 }
    }
}

/// 极简 Markdown：代码块单独渲染，行内交给 AttributedString。
/// 文本里的绝对路径（/data/、/home/、/tmp/ 等）渲染成蓝色可点链接，点击后在侧板预览。
struct MarkdownText: View {
    let raw: String
    @EnvironmentObject var store: Store
    init(_ s: String) { raw = s }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(Array(segments.enumerated()), id: \.offset) { _, seg in
                switch seg {
                case .code(let lang, let body):
                    CodeBlock(lang: lang, code: body)
                case .text(let t):
                    FileLinkText(t)
                }
            }
        }
    }

    enum Seg { case text(String), code(String, String) }

    var segments: [Seg] {
        var out: [Seg] = []
        var rest = Substring(raw)
        while let open = rest.range(of: "```") {
            let head = String(rest[rest.startIndex..<open.lowerBound])
            if !head.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { out.append(.text(head)) }
            let after = rest[open.upperBound...]
            guard let close = after.range(of: "```") else {
                out.append(.code("", String(after)))
                rest = Substring("")
                break
            }
            let block = String(after[after.startIndex..<close.lowerBound])
            let firstLine = block.split(separator: "\n", maxSplits: 1).first.map(String.init) ?? ""
            let lang = firstLine.trimmingCharacters(in: .whitespaces)
            let body = lang.isEmpty || lang.contains(" ")
                ? block
                : (block.split(separator: "\n", maxSplits: 1).dropFirst().first.map(String.init) ?? "")
            out.append(.code(lang, body.trimmingCharacters(in: .newlines)))
            rest = after[close.upperBound...]
        }
        let tail = String(rest)
        if !tail.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { out.append(.text(tail)) }
        if out.isEmpty { out.append(.text(raw)) }
        return out
    }
}

struct CodeBlock: View {
    let lang: String
    let code: String
    @State private var copied = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(lang.isEmpty ? "code" : lang)
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(.secondary)
                Spacer()
                Button {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(code, forType: .string)
                    copied = true
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { copied = false }
                } label: {
                    Image(systemName: copied ? "checkmark" : "doc.on.doc")
                        .font(.system(size: 10))
                }
                .buttonStyle(.borderless)
                .help("复制")
            }
            .padding(.horizontal, 9)
            .padding(.vertical, 4)

            ScrollView(.horizontal, showsIndicators: false) {
                Text(code)
                    .font(.system(size: 12, design: .monospaced))
                    .textSelection(.enabled)
                    .padding(9)
            }
        }
        .background(Color.primary.opacity(0.05), in: RoundedRectangle(cornerRadius: 7))
        .overlay(RoundedRectangle(cornerRadius: 7).stroke(.quaternary))
    }
}

/// 用户消息上的右键菜单：和 Claude Desktop 一致的两项。
struct MessageMenu: View {
    @EnvironmentObject var store: Store
    var text: String
    var id: UUID
    @State private var note = ""

    var body: some View {
        Button {
            store.pendingOcc = store.occurrenceFromEnd(text: text, id: id)
            store.pendingRewind = text
        } label: {
            Label("Rewind to here", systemImage: "arrow.uturn.backward")
        }

        Button {
            store.pendingOcc = store.occurrenceFromEnd(text: text, id: id)
            store.pendingFork = text
        } label: {
            Label("Fork from here", systemImage: "arrow.triangle.branch")
        }

        Divider()

        Button {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
        } label: {
            Label("Copy message", systemImage: "doc.on.doc")
        }
    }
}

/// 回退面板：列出这段会话的每个用户输入，选一个从那里重来。
struct RewindSheet: View {
    @EnvironmentObject var store: Store
    @Environment(\.dismiss) private var dismiss
    @State private var busy = false
    @State private var msg = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("回退").font(.headline)
                    Text("从某一次输入处重新开始。原会话会被移走（不删，放在 rewind-trash 里可捞回）。")
                        .font(.caption2).foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer()
                Button {
                    Task { await store.loadCheckpoints() }
                } label: { Image(systemName: "arrow.clockwise") }
                    .buttonStyle(.borderless)
            }
            .padding(12)

            Divider()

            if store.checkpoints.isEmpty {
                Spacer()
                Text(store.sessionId == nil ? "先有会话才能回退" : "还没有可回退的点")
                    .font(.caption).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity)
                Spacer()
            } else {
                ScrollView {
                    VStack(spacing: 4) {
                        ForEach(store.checkpoints) { c in
                            Button {
                                busy = true
                                Task {
                                    msg = await store.rewind(to: c.index)
                                    busy = false
                                    if msg.hasPrefix("已回退") {
                                        try? await Task.sleep(for: .milliseconds(800))
                                        dismiss()
                                    }
                                }
                            } label: {
                                HStack(alignment: .top, spacing: 8) {
                                    Text("\(c.index)")
                                        .font(.system(size: 9, design: .monospaced))
                                        .foregroundStyle(.tertiary)
                                        .frame(width: 16, alignment: .trailing)
                                    Text(c.text)
                                        .font(.system(size: 11))
                                        .lineLimit(2)
                                        .multilineTextAlignment(.leading)
                                    Spacer(minLength: 0)
                                    Text(c.ts.prefix(16).replacingOccurrences(of: "T", with: " "))
                                        .font(.system(size: 9, design: .monospaced))
                                        .foregroundStyle(.quaternary)
                                }
                                .padding(.horizontal, 8).padding(.vertical, 5)
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .background(Color.primary.opacity(0.04), in: RoundedRectangle(cornerRadius: 6))
                            .disabled(busy)
                        }
                    }
                    .padding(10)
                }
            }

            if !msg.isEmpty {
                Divider()
                Text(msg).font(.caption2).foregroundStyle(.secondary).padding(8)
            }

            Divider()
            Text("回退只管对话，不撤销已经改过的文件。提示：agent 的自动记忆是独立文件，回退不会删它。")
                .font(.system(size: 9)).foregroundStyle(.tertiary)
                .padding(8)
                .fixedSize(horizontal: false, vertical: true)
        }
        .frame(width: 520, height: 440)
        .task { await store.loadCheckpoints() }
    }
}
