import AppKit
import CryptoKit
import UserNotifications
import WebKit

private let kPrefServerURL = "XiaorWorkbenchURL"
private let kDefaultURL = "http://127.0.0.1:8788"
private let kNotifiedIDs = "XiaorNotifiedAlertIDs"

private let workbenchSessionName = "xiaor_workbench_session"
private let alertPageSize = 50
private let alertBaseInterval: TimeInterval = 30
private let alertMaxInterval: TimeInterval = 120
private let alertTimerToleranceRatio: Double = 0.2

private struct WorkbenchOrigin: Equatable {
    let scheme: String
    let host: String
    let port: Int

    init?(scheme: String?, host: String?, port: Int?) {
        guard let scheme = scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host, !host.isEmpty else { return nil }
        self.scheme = scheme
        self.host = host.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        self.port = port ?? (scheme == "https" ? 443 : 80)
    }

    init?(_ url: URL) {
        self.init(scheme: url.scheme, host: url.host, port: url.port)
    }

    var bindingKey: String { "XiaorWorkbenchSessionDigest.\(scheme)://[\(host)]:\(port)" }

    func matches(_ cookie: HTTPCookie) -> Bool {
        cookie.name == workbenchSessionName && cookie.domain.lowercased() == host &&
        cookie.path == "/" && cookie.isHTTPOnly && cookie.isSecure == (scheme == "https") &&
        (cookie.portList.map { $0.isEmpty || $0.contains(NSNumber(value: port)) } ?? true) &&
        (cookie.expiresDate.map { $0 > Date() } ?? true)
    }

    func sessionHeader(_ cookies: [HTTPCookie]) -> String? {
        guard let boundDigest = UserDefaults.standard.string(forKey: bindingKey) else { return nil }
        let matches = cookies.filter { self.matches($0) && sessionDigest($0.value) == boundDigest }
        guard matches.count == 1 else { return nil }
        return workbenchSessionName + "=" + matches[0].value
    }
}

private func sessionDigest(_ cookieValue: String) -> String {
    Data(SHA256.hash(data: Data(cookieValue.utf8))).base64EncodedString()
}

// Mirror workbench/security.py session_cookie(). Persist only a one-way digest
// of the cookie, so neither the typed token nor a usable credential is stored.
private func expectedSessionDigest(_ token: String) -> String {
    let mac = HMAC<SHA256>.authenticationCode(for: Data("xiaor-workbench/session/v1".utf8),
                                               using: SymmetricKey(data: Data(token.utf8)))
    return sessionDigest(mac.map { String(format: "%02x", $0) }.joined())
}

private struct AlertPage: Decodable {
    struct Alert: Decodable {
        let id: String
        let title: String?
        let body: String?
        let acked: Bool?
    }
    let alerts: [Alert]
}

// A redirected login page is not an alert endpoint. Never forward its session.
private final class AlertSessionDelegate: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

final class RouterAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandlerWithReply, UNUserNotificationCenterDelegate {
    private struct CachedAlertSession {
        let origin: WorkbenchOrigin
        let digest: String
        let header: String
        let expiresDate: Date?
    }

    private var window: NSWindow!
    private var webView: WKWebView!
    private var currentURL: URL!
    private var alertSession: URLSession!
    private var alertTimer: Timer?
    private var alertPoll: Task<Void, Never>?
    private var alertBackoffInterval: TimeInterval = alertBaseInterval
    private var cachedAlertSession: CachedAlertSession?
    private var recentAlertIDs = UserDefaults.standard.stringArray(forKey: kNotifiedIDs) ?? []
    private var submittingAlertIDs = Set<String>()

    private static func shellBackgroundColor() -> NSColor {
        NSColor(name: nil) { appearance in
            if appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua {
                return NSColor(srgbRed: 0x0d / 255.0, green: 0x0f / 255.0, blue: 0x14 / 255.0, alpha: 1.0)
            }
            return NSColor(srgbRed: 0xf6 / 255.0, green: 0xf7 / 255.0, blue: 0xf9 / 255.0, alpha: 1.0)
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenus()
        currentURL = resolveInitialURL()

        let alertConfig = URLSessionConfiguration.ephemeral
        alertConfig.httpCookieStorage = nil
        alertConfig.httpShouldSetCookies = false
        alertConfig.urlCredentialStorage = nil
        alertConfig.httpMaximumConnectionsPerHost = 1
        alertConfig.timeoutIntervalForRequest = 8
        alertSession = URLSession(configuration: alertConfig, delegate: AlertSessionDelegate(), delegateQueue: nil)

        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        cfg.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "workbenchLogin")
        // WebKit cookies carry no issuing port. Bind the credential from an
        // actual login at this origin before the native poller can use it.
        cfg.userContentController.addUserScript(WKUserScript(source: """
            (() => {
              const fetch = window.fetch.bind(window);
              window.fetch = async (input, init) => {
                const response = await fetch(input, init);
                if (input === '/api/auth/login' && init?.method === 'POST' && response.ok &&
                    !response.redirected && response.url === new URL(input, location.origin).href) {
                  try {
                    await window.webkit.messageHandlers.workbenchLogin.postMessage(JSON.parse(init.body).token);
                  } catch {}
                }
                return response;
              };
            })();
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        cfg.defaultWebpagePreferences.allowsContentJavaScript = true

        let bgColor = Self.shellBackgroundColor()
        webView = WKWebView(frame: .zero, configuration: cfg)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        // Keep WKWebView opaque (drawsBackground = true) so WindowServer avoids
        // per-frame full-window alpha compositing while still matching theme color.
        webView.underPageBackgroundColor = bgColor

        let rect = NSRect(x: 0, y: 0, width: 1380, height: 880)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Router · 小r 工作台"
        window.minSize = NSSize(width: 960, height: 640)
        window.isOpaque = true
        window.backgroundColor = bgColor
        window.contentView = webView
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.center()
        window.setFrameAutosaveName("XiaorRouterWorkbenchWindow")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        loadWorkbench(currentURL)
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound, .badge]) { granted, _ in
            DispatchQueue.main.async {
                if granted {
                    self.checkAlerts(nil)
                } else {
                    self.scheduleAlertTimer(interval: alertMaxInterval)
                }
            }
        }
        scheduleAlertTimer(interval: alertBaseInterval)
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(didWake(_:)),
                                                         name: NSWorkspace.didWakeNotification, object: nil)
    }

    func applicationWillTerminate(_ notification: Notification) {
        alertTimer?.invalidate()
        alertPoll?.cancel()
        alertSession?.invalidateAndCancel()
        NSWorkspace.shared.notificationCenter.removeObserver(self)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window.makeKeyAndOrderFront(nil)
        }
        syncWebWindowState()
        return true
    }

    // MARK: - Window activity sync

    private func syncWebWindowState() {
        guard webView != nil, window != nil else { return }
        let visible = window.isVisible && window.occlusionState.contains(.visible) && !window.isMiniaturized
        let active = visible && window.isKeyWindow && NSApp.isActive
        let js = "document.documentElement.classList.toggle('is-window-hidden', \(!visible));document.documentElement.classList.toggle('is-window-inactive', \(!active));"
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        syncWebWindowState()
    }

    func applicationDidResignActive(_ notification: Notification) {
        syncWebWindowState()
    }

    func windowDidBecomeKey(_ notification: Notification) {
        syncWebWindowState()
    }

    func windowDidResignKey(_ notification: Notification) {
        syncWebWindowState()
    }

    func windowDidChangeOcclusionState(_ notification: Notification) {
        syncWebWindowState()
    }

    func windowDidMiniaturize(_ notification: Notification) {
        syncWebWindowState()
    }

    func windowDidDeminiaturize(_ notification: Notification) {
        syncWebWindowState()
    }

    func windowWillClose(_ notification: Notification) {
        webView?.evaluateJavaScript(
            "document.documentElement.classList.add('is-window-hidden','is-window-inactive');",
            completionHandler: nil
        )
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        syncWebWindowState()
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
        var req = URLRequest(url: url, cachePolicy: ignoreCache ? .reloadIgnoringLocalAndRemoteCacheData : .useProtocolCachePolicy, timeoutInterval: 20)
        req.setValue("XiaorRouterApp/2.0 (macOS)", forHTTPHeaderField: "X-Client")
        webView.load(req)
    }

    // MARK: - Evolve alerts

    private func scheduleAlertTimer(interval: TimeInterval) {
        alertTimer?.invalidate()
        let clamped = max(alertBaseInterval, min(alertMaxInterval, interval))
        let timer = Timer(timeInterval: clamped, target: self, selector: #selector(checkAlerts(_:)), userInfo: nil, repeats: false)
        timer.tolerance = clamped * alertTimerToleranceRatio
        RunLoop.main.add(timer, forMode: .common)
        alertTimer = timer
    }

    @MainActor
    private func resolveSessionHeader(for origin: WorkbenchOrigin, forceRefresh: Bool = false) async -> (header: String?, fromCache: Bool) {
        guard let boundDigest = UserDefaults.standard.string(forKey: origin.bindingKey) else {
            cachedAlertSession = nil
            return (nil, false)
        }
        if !forceRefresh,
           let cached = cachedAlertSession,
           cached.origin == origin,
           cached.digest == boundDigest,
           (cached.expiresDate.map { $0 > Date() } ?? true) {
            return (cached.header, true)
        }
        let cookies = await webView.configuration.websiteDataStore.httpCookieStore.allCookies()
        let matches = cookies.filter { origin.matches($0) && sessionDigest($0.value) == boundDigest }
        guard matches.count == 1 else {
            cachedAlertSession = nil
            return (nil, false)
        }
        let cookie = matches[0]
        let header = workbenchSessionName + "=" + cookie.value
        cachedAlertSession = CachedAlertSession(origin: origin, digest: boundDigest, header: header, expiresDate: cookie.expiresDate)
        return (header, false)
    }

    @objc private func didWake(_ notification: Notification) {
        DispatchQueue.main.asyncAfter(deadline: .now() + 3) {
            self.restartAlertPoll()
        }
    }

    private func restartAlertPoll() {
        alertPoll?.cancel()
        alertPoll = nil
        alertBackoffInterval = alertBaseInterval
        cachedAlertSession = nil
        checkAlerts(nil)
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        let frame = message.frameInfo.securityOrigin
        guard message.name == "workbenchLogin", message.webView === webView, message.frameInfo.isMainFrame,
              let token = message.body as? String, !token.isEmpty,
              let origin = WorkbenchOrigin(currentURL),
              origin == WorkbenchOrigin(scheme: frame.protocol, host: frame.host, port: frame.port == 0 ? nil : frame.port)
        else { replyHandler(nil, "Invalid login origin"); return }
        UserDefaults.standard.set(expectedSessionDigest(token), forKey: origin.bindingKey)
        cachedAlertSession = nil
        replyHandler(nil, nil)
        restartAlertPoll()
    }

    // A cookie from an older login has no issuing-port metadata. Only an
    // explicit menu action may obtain a fresh session from the configured origin.
    private func renewSession(_ endpoint: URL, session: URLSession, origin: WorkbenchOrigin) async throws -> String? {
        guard var login = URLComponents(url: endpoint, resolvingAgainstBaseURL: false) else { return nil }
        login.path = "/api/auth/login"
        guard let url = login.url, WorkbenchOrigin(url) == origin else { return nil }
        let prompt = NSAlert()
        prompt.messageText = "登录工作台以接收告警"
        prompt.informativeText = "工作台令牌将发送至 \(url.absoluteString)"
        prompt.addButton(withTitle: "登录")
        prompt.addButton(withTitle: "取消")
        let field = NSSecureTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        prompt.accessoryView = field
        prompt.window.initialFirstResponder = field
        guard prompt.runModal() == .alertFirstButtonReturn, !field.stringValue.isEmpty else { return nil }
        try Task.checkCancellation()
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8)
        request.httpMethod = "POST"
        request.httpShouldHandleCookies = false
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["token": field.stringValue])
        let (_, response) = try await session.data(for: request)
        try Task.checkCancellation()
        guard let http = response as? HTTPURLResponse, http.statusCode == 200, http.url == url,
              let raw = http.value(forHTTPHeaderField: "Set-Cookie") else { return nil }
        let cookies = HTTPCookie.cookies(withResponseHeaderFields: ["Set-Cookie": raw], for: url).filter(origin.matches)
        guard cookies.count == 1, sessionDigest(cookies[0].value) == expectedSessionDigest(field.stringValue) else { return nil }
        let store = webView.configuration.websiteDataStore.httpCookieStore
        await store.setCookie(cookies[0])
        UserDefaults.standard.set(sessionDigest(cookies[0].value), forKey: origin.bindingKey)
        cachedAlertSession = nil
        return await resolveSessionHeader(for: origin, forceRefresh: true).header
    }

    @objc private func checkAlerts(_ sender: Any?) {
        let manuallyRequested = sender is NSMenuItem
        if manuallyRequested {
            alertPoll?.cancel()
            alertPoll = nil
            alertBackoffInterval = alertBaseInterval
            cachedAlertSession = nil
        }
        guard alertPoll == nil, let base = currentURL, let origin = WorkbenchOrigin(base) else { return }
        alertTimer?.invalidate()
        alertPoll = Task { @MainActor in
            var nextDelay = alertBaseInterval
            defer {
                if !Task.isCancelled {
                    alertPoll = nil
                    scheduleAlertTimer(interval: nextDelay)
                }
            }
            let center = UNUserNotificationCenter.current()
            let authorization = await center.notificationSettings().authorizationStatus
            guard !Task.isCancelled else { return }
            guard authorization == .authorized || authorization == .provisional else {
                nextDelay = alertMaxInterval
                return
            }

            let endpoint = base.appendingPathComponent("api/evolve/alerts")
            guard var parts = URLComponents(url: endpoint, resolvingAgainstBaseURL: false) else { return }
            parts.fragment = nil
            parts.query = nil
            parts.user = nil
            parts.password = nil
            guard let url = parts.url, WorkbenchOrigin(url) == origin else { return }
            let checkpointKey = "XiaorAlertCheckpoint." + url.absoluteString
            var cursor = UserDefaults.standard.string(forKey: checkpointKey) ?? ""
            let session = alertSession!
            var canBind = manuallyRequested
            do {
                while !Task.isCancelled {
                    let resolved = await resolveSessionHeader(for: origin, forceRefresh: false)
                    var header = resolved.header
                    try Task.checkCancellation()
                    let page: AlertPage
                    do {
                        page = try await fetchAlerts(url, session: session, after: cursor, cookie: header)
                    } catch URLError.userAuthenticationRequired {
                        try Task.checkCancellation()
                        cachedAlertSession = nil
                        if resolved.fromCache,
                           let refreshed = await resolveSessionHeader(for: origin, forceRefresh: true).header,
                           refreshed != header {
                            header = refreshed
                            page = try await fetchAlerts(url, session: session, after: cursor, cookie: header)
                        } else if canBind && header == nil {
                            canBind = false
                            header = try await renewSession(url, session: session, origin: origin)
                            guard header != nil else { return }
                            page = try await fetchAlerts(url, session: session, after: cursor, cookie: header)
                        } else {
                            throw URLError(.userAuthenticationRequired)
                        }
                    }
                    guard page.alerts.count <= alertPageSize, !page.alerts.contains(where: { $0.id == cursor }) else { return }
                    for alert in page.alerts {
                        try Task.checkCancellation()
                        if alert.acked != true && !recentAlertIDs.contains(alert.id) {
                            guard submittingAlertIDs.insert(alert.id).inserted else { return }
                            defer { submittingAlertIDs.remove(alert.id) }
                            let content = UNMutableNotificationContent()
                            content.title = alert.title ?? "自迭代告警"
                            content.body = alert.body ?? ""
                            content.sound = .default
                            let request = UNNotificationRequest(identifier: alert.id, content: content, trigger: nil)
                            try await center.add(request)
                            recentAlertIDs.append(alert.id)
                            recentAlertIDs = Array(recentAlertIDs.suffix(200))
                            UserDefaults.standard.set(recentAlertIDs, forKey: kNotifiedIDs)
                        }
                        try Task.checkCancellation()
                        cursor = alert.id
                        UserDefaults.standard.set(cursor, forKey: checkpointKey)
                    }
                    if page.alerts.count < alertPageSize { break }
                }
                alertBackoffInterval = alertBaseInterval
                nextDelay = alertBaseInterval
            } catch {
                // Back off gracefully while offline or logged out to save battery/wakeups.
                alertBackoffInterval = min(alertMaxInterval, max(alertBaseInterval, alertBackoffInterval * 2))
                nextDelay = alertBackoffInterval
            }
        }
    }

    private func fetchAlerts(_ endpoint: URL, session: URLSession, after cursor: String, cookie: String?) async throws -> AlertPage {
        guard var parts = URLComponents(url: endpoint, resolvingAgainstBaseURL: false) else { throw URLError(.badURL) }
        parts.queryItems = [URLQueryItem(name: "unread", value: "1"), URLQueryItem(name: "after_id", value: cursor),
                            URLQueryItem(name: "limit", value: String(alertPageSize))]
        guard let url = parts.url else { throw URLError(.badURL) }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8)
        request.httpShouldHandleCookies = false
        request.setValue(cookie, forHTTPHeaderField: "Cookie")
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        if http.statusCode == 401 { throw URLError(.userAuthenticationRequired) }
        guard http.statusCode == 200 else { throw URLError(.badServerResponse) }
        return try JSONDecoder().decode(AlertPage.self, from: data)
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                             withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                             withCompletionHandler completionHandler: @escaping () -> Void) {
        guard response.actionIdentifier == UNNotificationDefaultActionIdentifier else {
            completionHandler()
            return
        }
        DispatchQueue.main.async {
            defer { completionHandler() }
            self.window.deminiaturize(nil)
            self.window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            var page = URLComponents(url: self.currentURL, resolvingAgainstBaseURL: false)
            page?.fragment = "overview"
            if let url = page?.url { self.loadWorkbench(url) }
        }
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
                currentURL = u
                loadWorkbench(u, ignoreCache: true)
                restartAlertPoll()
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
        viewMenu.addItem(withTitle: "立即检查告警", action: #selector(checkAlerts(_:)), keyEquivalent: "")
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
