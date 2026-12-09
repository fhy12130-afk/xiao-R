import AppKit
import WebKit

private let kPrefServerURL = "XiaorWorkbenchURL"
private let kDefaultURL = "http://127.0.0.1:8788"

final class RouterAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var currentURL: URL!

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenus()
        currentURL = resolveInitialURL()

        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        cfg.defaultWebpagePreferences.allowsContentJavaScript = true

        webView = WKWebView(frame: .zero, configuration: cfg)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        webView.setValue(false, forKey: "drawsBackground")

        let rect = NSRect(x: 0, y: 0, width: 1380, height: 880)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Router · 小r 工作台"
        window.minSize = NSSize(width: 960, height: 640)
        window.contentView = webView
        window.delegate = self
        window.center()
        window.setFrameAutosaveName("XiaorRouterWorkbenchWindow")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        loadWorkbench(currentURL)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window.makeKeyAndOrderFront(nil)
        }
        return true
    }

    private func resolveInitialURL() -> URL {
        if let env = ProcessInfo.processInfo.environment["XIAOR_WORKBENCH_URL"],
           let u = sanitizeURL(env) {
            return u
        }
        if let saved = UserDefaults.standard.string(forKey: kPrefServerURL),
           let u = sanitizeURL(saved) {
            return u
        }
        if let bundled = Bundle.main.object(forInfoDictionaryKey: "XiaorDefaultURL") as? String,
           let u = sanitizeURL(bundled) {
            return u
        }
        return URL(string: kDefaultURL)!
    }

    private func sanitizeURL(_ raw: String) -> URL? {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if s.isEmpty { return nil }
        if !s.contains("://") { s = "http://" + s }
        guard let u = URL(string: s), let scheme = u.scheme, ["http", "https"].contains(scheme.lowercased()) else {
            return nil
        }
        return u
    }

    private func loadWorkbench(_ url: URL, ignoreCache: Bool = false) {
        currentURL = url
        var req = URLRequest(url: url, cachePolicy: ignoreCache ? .reloadIgnoringLocalAndRemoteCacheData : .useProtocolCachePolicy, timeoutInterval: 20)
        req.setValue("XiaorRouterApp/2.0 (macOS)", forHTTPHeaderField: "X-Client")
        webView.load(req)
    }

    // MARK: - Actions

    @objc private func openPreferences(_ sender: Any?) {
        let alert = NSAlert()
        alert.messageText = "设置工作台中枢地址"
        alert.informativeText = "填写 6 页签工作台 URL（支持内网 Headscale 地址或本机 http://127.0.0.1:8788）："
        alert.addButton(withTitle: "保存并连接")
        alert.addButton(withTitle: "取消")

        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 340, height: 26))
        field.stringValue = currentURL.absoluteString
        field.placeholderString = "http://127.0.0.1:8788"
        alert.accessoryView = field
        alert.window.initialFirstResponder = field

        if alert.runModal() == .alertFirstButtonReturn {
            if let u = sanitizeURL(field.stringValue) {
                UserDefaults.standard.set(u.absoluteString, forKey: kPrefServerURL)
                loadWorkbench(u, ignoreCache: true)
            } else {
                let err = NSAlert()
                err.alertStyle = .warning
                err.messageText = "地址格式无效"
                err.informativeText = "请输入以 http:// 或 https:// 开头的有效地址。"
                err.runModal()
            }
        }
    }

    @objc private func reloadPage(_ sender: Any?) {
        if webView.url != nil {
            webView.reload()
        } else {
            loadWorkbench(currentURL)
        }
    }

    @objc private func hardReloadPage(_ sender: Any?) {
        let target = webView.url ?? currentURL!
        loadWorkbench(target, ignoreCache: true)
    }

    @objc private func openInBrowser(_ sender: Any?) {
        NSWorkspace.shared.open(webView.url ?? currentURL)
    }

    @objc private func zoomIn(_ sender: Any?) {
        webView.pageZoom = min(webView.pageZoom + 0.1, 2.0)
    }

    @objc private func zoomOut(_ sender: Any?) {
        webView.pageZoom = max(webView.pageZoom - 0.1, 0.6)
    }

    @objc private func zoomReset(_ sender: Any?) {
        webView.pageZoom = 1.0
    }

    @objc private func goBack(_ sender: Any?) {
        if webView.canGoBack { webView.goBack() }
    }

    @objc private func goForward(_ sender: Any?) {
        if webView.canGoForward { webView.goForward() }
    }

    @objc private func showAbout(_ sender: Any?) {
        let alert = NSAlert()
        alert.messageText = "Router · 小r 统一工作台"
        alert.informativeText = "跨端 6 页签工作台 macOS 原生客户端外壳。\n当前中枢：\(currentURL.absoluteString)\n\n按 ⌘, 可随时切换中枢地址。"
        alert.runModal()
    }

    // MARK: - WKNavigationDelegate

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let targetURL = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        if targetURL.scheme == "xiaor-app" {
            if targetURL.host == "prefs" {
                DispatchQueue.main.async { self.openPreferences(nil) }
            } else if targetURL.host == "retry" {
                DispatchQueue.main.async { self.loadWorkbench(self.currentURL, ignoreCache: true) }
            }
            decisionHandler(.cancel)
            return
        }
        // Keep same-origin (including /mail iframe) inside the app; open external domains in default browser
        if let curHost = currentURL.host, let dstHost = targetURL.host,
           dstHost != curHost && navigationAction.targetFrame?.isMainFrame == true {
            NSWorkspace.shared.open(targetURL)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        showOfflinePage(reason: error.localizedDescription)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        showOfflinePage(reason: error.localizedDescription)
    }

    private func showOfflinePage(reason: String) {
        let escapedURL = currentURL.absoluteString.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        let escapedReason = reason.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        let html = """
        <!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
        <style>
          body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
               font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;
               background:#f6f7f9;color:#1f2329;}
          @media (prefers-color-scheme:dark){body{background:#121417;color:#e6e8ec;} .card{background:#1b1f24;border-color:#2b313a;} .muted{color:#9aa3af;}}
          .card{max-width:460px;padding:28px 32px;border-radius:14px;background:#fff;border:1px solid #e5e7eb;box-shadow:0 8px 30px rgba(0,0,0,.06);}
          h2{margin:0 0 10px;font-size:18px;}
          .muted{color:#6b7280;font-size:13px;line-height:1.6;word-break:break-all;}
          .btns{display:flex;gap:10px;margin-top:20px;}
          a{display:inline-block;padding:8px 16px;border-radius:8px;text-decoration:none;font-size:13px;font-weight:500;}
          .primary{background:#2563eb;color:#fff;}
          .secondary{background:#e5e7eb;color:#111827;}
        </style></head><body>
        <div class="card">
          <h2>暂时连不上工作台中枢</h2>
          <div class="muted">地址：\(escapedURL)<br>原因：\(escapedReason)<br><br>请确认 Headscale / 内网已连通，或中枢服务已启动。</div>
          <div class="btns">
            <a class="primary" href="xiaor-app://retry">重试连接</a>
            <a class="secondary" href="xiaor-app://prefs">修改地址 (⌘,)</a>
          </div>
        </div></body></html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    // MARK: - WKUIDelegate (file upload, popups, JS alerts)

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        panel.beginSheetModal(for: window) { resp in
            completionHandler(resp == .OK ? panel.urls : nil)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "提示"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "确认"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { resp in completionHandler(resp == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = prompt
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        let tf = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        tf.stringValue = defaultText ?? ""
        alert.accessoryView = tf
        alert.beginSheetModal(for: window) { resp in
            completionHandler(resp == .alertFirstButtonReturn ? tf.stringValue : nil)
        }
    }

    // MARK: - Menus

    private func setupMenus() {
        let mainMenu = NSMenu()

        // App menu
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 Router", action: #selector(showAbout(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "设置中枢地址…", action: #selector(openPreferences(_:)), keyEquivalent: ",")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 Router", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(withTitle: "隐藏其他", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "全部显示", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 Router", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)

        // Edit menu (essential for Cmd+C/V/A/Z inside WKWebView!)
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)

        // View menu
        let viewItem = NSMenuItem()
        let viewMenu = NSMenu(title: "视图")
        viewMenu.addItem(withTitle: "重新加载", action: #selector(reloadPage(_:)), keyEquivalent: "r")
        let hardReload = viewMenu.addItem(withTitle: "强制刷新", action: #selector(hardReloadPage(_:)), keyEquivalent: "r")
        hardReload.keyEquivalentModifierMask = [.command, .shift]
        viewMenu.addItem(.separator())
        viewMenu.addItem(withTitle: "放大", action: #selector(zoomIn(_:)), keyEquivalent: "+")
        viewMenu.addItem(withTitle: "缩小", action: #selector(zoomOut(_:)), keyEquivalent: "-")
        viewMenu.addItem(withTitle: "实际大小", action: #selector(zoomReset(_:)), keyEquivalent: "0")
        viewMenu.addItem(.separator())
        viewMenu.addItem(withTitle: "后退", action: #selector(goBack(_:)), keyEquivalent: "[")
        viewMenu.addItem(withTitle: "前进", action: #selector(goForward(_:)), keyEquivalent: "]")
        let openExt = viewMenu.addItem(withTitle: "在浏览器中打开", action: #selector(openInBrowser(_:)), keyEquivalent: "o")
        openExt.keyEquivalentModifierMask = [.command, .shift]
        viewItem.submenu = viewMenu
        mainMenu.addItem(viewItem)

        // Window menu
        let winItem = NSMenuItem()
        let winMenu = NSMenu(title: "窗口")
        winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winItem.submenu = winMenu
        mainMenu.addItem(winItem)

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = winMenu
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = RouterAppDelegate()
app.delegate = delegate
app.run()
