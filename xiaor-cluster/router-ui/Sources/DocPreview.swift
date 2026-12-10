import SwiftUI
import AppKit
import WebKit

// MARK: - worker 写的文档：列表、点链接、右侧预览

struct DocItem: Codable, Hashable, Identifiable {
    var path: String
    var rel: String
    var mtime: Double
    var size: Int
    var dirty: Bool
    var id: String { path }
}

extension Agentctl {
    /// 这个目标最近写过/改过的文档（工作目录里最近两周动过的 + 任务板上以它命名的）。
    static func docs(_ target: String) async -> [DocItem] {
        await json([DocItem].self, "docs \(q(target))") ?? []
    }
}

/// 预览的文件按扩展名分三类：Markdown 渲染、纯文本、二进制（只能拉到本机打开）。
enum DocKind {
    case markdown, text, binary

    init(_ path: String) {
        switch (path as NSString).pathExtension.lowercased() {
        case "md", "markdown": self = .markdown
        case "pdf", "png", "jpg", "jpeg", "gif", "webp", "xlsx", "xls", "docx", "doc", "pptx", "zip", "gz":
            self = .binary
        default: self = .text
        }
    }
}

// MARK: - 聊天文字里的路径变成可点链接

/// 一段正文：Markdown 行内渲染，再把里面的文件路径（含写在 `代码样式` 里的、只写文件名的）挂上链接，
/// 点了在右侧预览。只写文件名的按当前目标的工作目录去找。
struct FileLinkText: View {
    @EnvironmentObject var store: Store
    let raw: String
    init(_ s: String) { raw = s }

    private static let absRx = try! NSRegularExpression(
        pattern: #"(?<![\w.~])/(?:data|home|tmp|var|etc|opt|Users|root|mnt|srv)/[^\s\)\]\"'`,，。；：！？、（）【】《》「」]+"#)
    private static let relRx = try! NSRegularExpression(
        pattern: #"(?<![\w./:~-])(?:[\w\-\x{4e00}-\x{9fff}]+/)*[\w\-\x{4e00}-\x{9fff}]+\.(?:md|markdown|txt|py|sh|ps1|lsf|json|csv|ya?ml|toml|tex|log|ipynb)(?![\w])"#)

    /// Apple 的 Markdown 解析把单个 ~ 也当删除线（「1~3 天 … 2~3 个」会把中间整段划掉）。
    /// 代码段外的单个 ~ 转义掉，只有 ~~ 才算删除线。
    static func escapeLoneTilde(_ s: String) -> String {
        guard s.contains("~") else { return s }
        let cs = Array(s)
        var out = ""
        var i = 0
        var fence = 0                       // 当前所在代码段的反引号个数，0 表示不在代码段里
        while i < cs.count {
            let c = cs[i]
            if c == "`" {
                var n = 0
                while i + n < cs.count, cs[i + n] == "`" { n += 1 }
                if fence == 0 { fence = n } else if fence == n { fence = 0 }
                out += String(repeating: "`", count: n)
                i += n
                continue
            }
            if c == "~", fence == 0 {
                var n = 0
                while i + n < cs.count, cs[i + n] == "~" { n += 1 }
                let prevBackslash = i > 0 && cs[i - 1] == "\\"
                if n == 1 && !prevBackslash { out += "\\~" } else { out += String(repeating: "~", count: n) }
                i += n
                continue
            }
            out.append(c)
            i += 1
        }
        return out
    }

    static func url(for path: String) -> URL? {
        var c = URLComponents()
        c.scheme = "routerfile"
        c.host = "open"
        c.queryItems = [URLQueryItem(name: "p", value: path)]
        return c.url
    }

    var attributed: AttributedString {
        var a = (try? AttributedString(markdown: Self.escapeLoneTilde(raw),
                    options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)))
            ?? AttributedString(raw)
        let plain = String(a.characters)
        let full = NSRange(location: 0, length: (plain as NSString).length)
        var taken: [NSRange] = []

        func mark(_ r: NSRange, _ path: String) {
            guard let sr = Range(r, in: plain), let u = Self.url(for: path) else { return }
            let lo = plain.distance(from: plain.startIndex, to: sr.lowerBound)
            let n = plain.distance(from: sr.lowerBound, to: sr.upperBound)
            let s = a.index(a.startIndex, offsetByCharacters: lo)
            let e = a.index(s, offsetByCharacters: n)
            a[s..<e].link = u
            taken.append(r)
        }

        for m in Self.absRx.matches(in: plain, range: full) {
            var r = m.range
            var p = (plain as NSString).substring(with: r)
            while let last = p.last, ".:;,".contains(last) {   // 句末标点不算路径
                p.removeLast(); r.length -= 1
            }
            guard p.count > 6 else { continue }
            mark(r, p)
        }
        for m in Self.relRx.matches(in: plain, range: full) {
            let r = m.range
            if taken.contains(where: { NSIntersectionRange($0, r).length > 0 }) { continue }
            let p = (plain as NSString).substring(with: r)
            if p.hasPrefix("www.") { continue }
            mark(r, p)
        }
        return a
    }

    var body: some View {
        Text(attributed)
            .font(.system(size: 13))
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true)
            .environment(\.openURL, OpenURLAction { url in
                guard url.scheme == "routerfile",
                      let p = URLComponents(url: url, resolvingAgainstBaseURL: false)?
                        .queryItems?.first(where: { $0.name == "p" })?.value
                else { return .systemAction }
                store.previewFilePath = p
                return .handled
            })
    }
}

// MARK: - 右侧预览面板

struct FilePreviewPanel: View {
    @EnvironmentObject var store: Store
    var path: String
    @State private var resolved: String = ""
    @State private var content: String = ""
    @State private var size: Int = 0
    @State private var loading = true
    @State private var error: String? = nil
    @State private var opening = false
    @State private var copied = false

    private static let limit = 3_000_000

    private var kind: DocKind { DocKind(resolved.isEmpty ? path : resolved) }
    private var filename: String { ((resolved.isEmpty ? path : resolved) as NSString).lastPathComponent }
    private var cwd: String { store.targets.first(where: { $0.name == store.currentTarget })?.cwd ?? "" }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                Text(filename)
                    .font(.system(size: 12, weight: .medium))
                    .lineLimit(1)
                    .truncationMode(.middle)
                Spacer()
                Button {
                    Task { await openLocally() }
                } label: {
                    if opening { ProgressView().controlSize(.mini) }
                    else { Image(systemName: "arrow.up.forward.app").font(.system(size: 11)) }
                }
                .buttonStyle(.borderless)
                .disabled(resolved.isEmpty || opening)
                .help("拷到本机，用默认应用打开（.md 会用 Obsidian/Typora 之类）")
                Button {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(resolved.isEmpty ? path : resolved, forType: .string)
                    copied = true
                    DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) { copied = false }
                } label: {
                    Image(systemName: copied ? "checkmark" : "doc.on.doc").font(.system(size: 11))
                }
                .buttonStyle(.borderless)
                .help("复制路径")
                Button {
                    Task { await load() }
                } label: {
                    Image(systemName: "arrow.clockwise").font(.system(size: 11))
                }
                .buttonStyle(.borderless)
                .help("重新读取")
                Button {
                    store.previewFilePath = nil
                } label: {
                    Image(systemName: "xmark").font(.system(size: 11, weight: .medium))
                }
                .buttonStyle(.borderless)
                .help("关闭预览")
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)
            .background(.bar)

            Divider()

            Group {
                if loading {
                    ProgressView().frame(maxWidth: .infinity, maxHeight: .infinity)
                } else if let err = error {
                    message(icon: "exclamationmark.triangle", text: err)
                } else if kind == .binary {
                    VStack(spacing: 10) {
                        Image(systemName: icon).font(.system(size: 28)).foregroundStyle(.secondary)
                        Text("这种文件没法在这里直接显示（\(sizeText)）").font(.system(size: 12))
                        Button("拷到本机打开") { Task { await openLocally() } }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    DocWebView(content: content, markdown: kind == .markdown)
                }
            }

            Divider()
            HStack {
                Text(resolved.isEmpty ? path : resolved)
                    .lineLimit(1)
                    .truncationMode(.head)
                Spacer()
                if size > 0 { Text(sizeText) }
            }
            .font(.system(size: 9))
            .foregroundStyle(.tertiary)
            .padding(.horizontal, 8).padding(.vertical, 4)
        }
        .task(id: path) { await load() }
    }

    private func message(icon: String, text: String) -> some View {
        VStack(spacing: 6) {
            Image(systemName: icon).foregroundStyle(.secondary)
            Text(text)
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .textSelection(.enabled)
        }
        .padding(16)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var sizeText: String {
        ByteCountFormatter.string(fromByteCount: Int64(size), countStyle: .file)
    }

    private var icon: String {
        switch (filename as NSString).pathExtension.lowercased() {
        case "md", "markdown": return "doc.richtext"
        case "py", "sh", "ps1", "lsf": return "chevron.left.forwardslash.chevron.right"
        case "json", "yaml", "yml", "toml": return "curlybraces"
        case "pdf": return "doc.text.image"
        case "png", "jpg", "jpeg", "gif", "webp": return "photo"
        case "xlsx", "xls", "csv": return "tablecells"
        default: return "doc.plaintext"
        }
    }

    /// 读远端文件。只给了文件名、或路径不对时，在当前目标的工作目录里按文件名找一次。
    private func load() async {
        loading = true; error = nil; content = ""; resolved = ""; size = 0
        let abs = path.hasPrefix("/") ? path : (cwd.isEmpty ? path : cwd + "/" + path)
        let base = (path as NSString).lastPathComponent
        let wantBody = DocKind(path) != .binary
        let script = """
        f=\(Agentctl.q(abs))
        if [ ! -e "$f" ] && [ -n \(Agentctl.q(cwd)) ]; then
          f=$(find \(Agentctl.q(cwd)) -maxdepth 6 -name \(Agentctl.q(base)) -not -path '*/.git/*' 2>/dev/null | head -1)
        fi
        if [ -d "$f" ]; then echo "__PATH__$f"; echo 0; ls -la --time-style=+%m-%d_%H:%M "$f"; exit 0; fi
        if [ -z "$f" ] || [ ! -f "$f" ]; then echo "__NOFILE__"; exit 0; fi
        echo "__PATH__$f"
        stat -c %s "$f"
        \(wantBody ? "head -c \(Self.limit) \"$f\"" : "true")
        """
        let (code, out) = await Tool.collect(script, timeout: 30)
        defer { loading = false }
        guard code == 0 else {
            error = out.isEmpty ? "读不到文件（ssh 失败）" : String(out.prefix(300))
            return
        }
        if out.hasPrefix("__NOFILE__") {
            error = "\(Agentctl.host) 上找不到这个文件：\n\(abs)"
            return
        }
        var lines = out.split(separator: "\n", maxSplits: 2, omittingEmptySubsequences: false)
        guard lines.count >= 2, lines[0].hasPrefix("__PATH__") else {
            error = "返回格式不对：\(out.prefix(200))"
            return
        }
        resolved = String(lines[0].dropFirst("__PATH__".count))
        size = Int(lines[1]) ?? 0
        lines.removeFirst(2)
        content = lines.first.map(String.init) ?? ""
        if size > Self.limit {
            content += "\n\n…（文件 \(sizeText)，只显示前 3 MB）"
        }
    }

    /// 拉到本机缓存目录，用默认应用打开。
    private func openLocally() async {
        guard !resolved.isEmpty else { return }
        opening = true
        defer { opening = false }
        let dir = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("RouterDocs/\(store.currentTarget)", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let local = dir.appendingPathComponent(filename)
        try? FileManager.default.removeItem(at: local)
        let ok = await Tool.scp("\(Agentctl.host):\(resolved)", local.path)
        if ok {
            NSWorkspace.shared.open(local)
        } else {
            error = "拷到本机失败：\(resolved)"
        }
    }
}

// MARK: - Markdown 渲染（WKWebView + 打包进来的 marked.js）

struct DocWebView: NSViewRepresentable {
    var content: String
    var markdown: Bool

    final class Coordinator: NSObject, WKNavigationDelegate {
        var last: String?

        // 文档里的链接：网址交给浏览器，其余一律不跳（不让页面被带走）
        func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            if action.navigationType == .linkActivated {
                if let u = action.request.url, ["http", "https"].contains(u.scheme ?? "") {
                    NSWorkspace.shared.open(u)
                }
                decisionHandler(.cancel)
                return
            }
            decisionHandler(.allow)
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> WKWebView {
        let w = WKWebView(frame: .zero, configuration: WKWebViewConfiguration())
        w.navigationDelegate = context.coordinator
        w.setValue(false, forKey: "drawsBackground")
        return w
    }

    func updateNSView(_ w: WKWebView, context: Context) {
        let key = (markdown ? "md:" : "tx:") + content
        guard context.coordinator.last != key else { return }
        context.coordinator.last = key
        w.loadHTMLString(Self.html(content, markdown: markdown), baseURL: nil)
    }

    static let markedJS: String = {
        guard let u = Bundle.main.url(forResource: "marked.min", withExtension: "js"),
              let s = try? String(contentsOf: u, encoding: .utf8) else { return "" }
        return s
    }()

    static func html(_ src: String, markdown: Bool) -> String {
        let data = (try? JSONEncoder().encode(src)) ?? Data("\"\"".utf8)
        let lit = (String(data: data, encoding: .utf8) ?? "\"\"")
            .replacingOccurrences(of: "</", with: "<\\/")
        let canMD = markdown && !markedJS.isEmpty
        return """
        <!doctype html><html><head><meta charset="utf-8">
        <style>
        :root { color-scheme: light dark; }
        body { font: 14px/1.7 -apple-system, "PingFang SC", sans-serif; margin: 16px 22px 40px;
               background: transparent; word-wrap: break-word; }
        h1 { font-size: 1.55em; border-bottom: 1px solid #8884; padding-bottom: .3em; }
        h2 { font-size: 1.3em; border-bottom: 1px solid #8883; padding-bottom: .2em; margin-top: 1.6em; }
        h3 { font-size: 1.12em; margin-top: 1.3em; }
        table { border-collapse: collapse; margin: 10px 0; font-size: 13px; display: block; overflow-x: auto; }
        th, td { border: 1px solid #8885; padding: 4px 9px; vertical-align: top; }
        th { background: #8881; }
        tr:nth-child(even) td { background: rgba(128,128,128,.06); }
        code { font: 12.5px ui-monospace, Menlo, monospace; background: #8882; padding: 1px 4px; border-radius: 4px; }
        pre { background: #8881; padding: 10px 12px; border-radius: 6px; overflow-x: auto; line-height: 1.45; }
        pre code { background: none; padding: 0; }
        blockquote { margin: 0; padding-left: 12px; border-left: 3px solid #8886; opacity: .8; }
        hr { border: none; border-top: 1px solid #8884; }
        a { color: -apple-system-blue; }
        #raw { white-space: pre-wrap; font: 12px/1.5 ui-monospace, Menlo, monospace; margin: 0; }
        </style>
        <script>\(canMD ? markedJS : "")</script>
        </head><body><div id="c"></div>
        <script>
        const src = \(lit);
        const c = document.getElementById('c');
        function esc(s) { return s.replace(/[&<>]/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[ch])); }
        if (\(canMD ? "true" : "false")) {
          // 文档里夹的原始 HTML 当文字显示，不执行
          marked.use({ gfm: true, breaks: false, renderer: { html(t) { return esc(t.text || t.raw || ''); } } });
          c.innerHTML = marked.parse(src);
        } else {
          const p = document.createElement('pre'); p.id = 'raw'; p.textContent = src; c.appendChild(p);
        }
        </script></body></html>
        """
    }
}

// MARK: - 工具栏「文档」列表

struct DocsPanel: View {
    @EnvironmentObject var store: Store
    @Binding var shown: Bool
    @State private var docs: [DocItem] = []
    @State private var loading = true
    @State private var filter = ""

    var visible: [DocItem] {
        let f = filter.trimmingCharacters(in: .whitespaces).lowercased()
        return f.isEmpty ? docs : docs.filter { $0.rel.lowercased().contains(f) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("\(store.currentTarget) 最近的文档").font(.headline)
                Spacer()
                Button {
                    Task { await reload() }
                } label: { Image(systemName: "arrow.clockwise") }
                .buttonStyle(.borderless)
            }
            .padding(.horizontal, 12).padding(.top, 10)
            TextField("按文件名筛选", text: $filter)
                .textFieldStyle(.roundedBorder)
                .padding(.horizontal, 12).padding(.vertical, 8)
            Divider()
            if loading {
                ProgressView().frame(maxWidth: .infinity).padding(30)
            } else if visible.isEmpty {
                Text("最近两周这里没有写过文档").font(.callout).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity).padding(30)
            } else {
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 0) {
                        ForEach(visible) { d in
                            Button {
                                store.previewFilePath = d.path
                                shown = false
                            } label: { row(d) }
                            .buttonStyle(.plain)
                            Divider().opacity(0.4)
                        }
                    }
                }
            }
        }
        .frame(width: 440, height: 480)
        .task { await reload() }
    }

    private func row(_ d: DocItem) -> some View {
        HStack(spacing: 8) {
            Image(systemName: (d.rel as NSString).pathExtension.lowercased() == "md" ? "doc.richtext" : "doc.plaintext")
                .foregroundStyle(.secondary)
                .frame(width: 16)
            VStack(alignment: .leading, spacing: 2) {
                Text((d.rel as NSString).lastPathComponent)
                    .font(.system(size: 12, weight: .medium))
                    .lineLimit(1)
                let dir = (d.rel as NSString).deletingLastPathComponent
                if !dir.isEmpty {
                    Text(dir).font(.system(size: 10)).foregroundStyle(.tertiary).lineLimit(1).truncationMode(.head)
                }
            }
            Spacer(minLength: 6)
            if d.dirty {
                Text("未提交").font(.system(size: 9)).foregroundStyle(.orange)
            }
            VStack(alignment: .trailing, spacing: 2) {
                Text(Date(timeIntervalSince1970: d.mtime).formatted(.relative(presentation: .named)))
                Text(ByteCountFormatter.string(fromByteCount: Int64(d.size), countStyle: .file))
            }
            .font(.system(size: 9))
            .foregroundStyle(.tertiary)
        }
        .padding(.horizontal, 12).padding(.vertical, 6)
        .contentShape(Rectangle())
    }

    private func reload() async {
        loading = true
        let t = store.currentTarget
        let list = await Agentctl.docs(t)
        guard t == store.currentTarget else { return }
        docs = list
        loading = false
    }
}
