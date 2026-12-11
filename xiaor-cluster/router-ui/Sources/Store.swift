import Foundation
import SwiftUI
import UserNotifications

extension EvolveAlert {
    init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        id = try fields.decode(String.self, forKey: .id)
        ts = try? fields.decode(String.self, forKey: .ts)
        if ts == nil, let seconds = try? fields.decode(Double.self, forKey: .ts) {
            ts = String(seconds)
        }
        kind = try? fields.decode(String.self, forKey: .kind)
        level = try? fields.decode(String.self, forKey: .level)
        title = try? fields.decode(String.self, forKey: .title)
        body = try? fields.decode(String.self, forKey: .body)
        acked = try fields.decodeIfPresent(Bool.self, forKey: .acked)
        ackedAt = try? fields.decode(String.self, forKey: .ackedAt)
    }
}

private struct OverviewSnapshot: Decodable {
    let overview: Overview
    let unreadTotal: Int?

    private enum CodingKeys: String, CodingKey {
        case unreadTotal = "evolve_alerts_total"
    }

    init(from decoder: Decoder) throws {
        overview = try Overview(from: decoder)
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        unreadTotal = try fields.decodeIfPresent(Int.self, forKey: .unreadTotal)
    }

    static func fetch(_ target: String) async -> Self? {
        await Agentctl.json(Self.self, "overview \(Agentctl.q(target))")
    }
}

@MainActor
final class Store: NSObject, ObservableObject, UNUserNotificationCenterDelegate {
    // 目标
    @Published var targets: [Target] = []
    @Published var currentTarget: String = "router"

    // 该目标的会话
    @Published var sessions: [SessionMeta] = []
    @Published var currentSid: String?          // nil = 新会话
    @Published var history: [HistMsg] = []

    // 实时对话（当前这段）
    @Published var messages: [ChatMessage] = []
    @Published var busy = false
    @Published var statusLine = "就绪"
    @Published var percent: Double = 0
    @Published var tokens: Int = 0
    @Published var sessionId: String?

    // todo
    @Published var todos: [Todo] = []
    @Published var tasks: [TaskRow] = []

    // 心跳与每 worker 配置
    @Published var beats: [Beat] = []
    @Published var idleWorkers = 0
    @Published var workerConfig: WorkerConfig? = nil
    @Published var configLoading = false
    @Published var lastBeat: Date? = nil

    // 本地会话元数据：分组、置顶、归档、重命名、分叉
    @Published var meta = MetaStore()
    @Published var rows: [SideRow] = []
    @Published var pendingDeleteWorker: String?
    @Published var commands: CommandSet? = nil
    @Published var checkpoints: [Checkpoint] = []
    @Published var sideBusy = false
    /// 点了「Rewind to here」但还没确认的那条消息；确认框绑定它
    @Published var pendingRewind: String? = nil
    @Published var pendingFork: String? = nil
    /// 被点的那条消息是同样文字里倒数第几个（「继续」这类会重复出现）
    var pendingOcc = 0
    /// 回退/分叉的结果，失败时弹窗告诉用户，不能只写在状态栏里
    @Published var notice: String? = nil
    @Published var previewFilePath: String? = nil   // 侧边文件预览
    /// 当前目标上正在跑任务的会话；同一个 worker 的不同会话可以并行。
    @Published var runningSids: Set<String> = []
    /// 正在远端切换自动调度开关的 worker，防止轮询覆盖乐观状态。
    @Published var togglingSched: Set<String> = []
    /// 当前目标最近的 jobs（用于自动分组判断），随 updateRunning 更新。
    var recentJobs: [JobRow] = []

    var model: String = "claude-opus-5-5"
    var running: Process?
    var currentJob: String?
    private var jobTarget: String?
    private var answerInHistory = false
    private var pollTask: Task<Void, Never>?
    private var timer: Timer?
    private var pendingId: UUID?

    var target: Target? { targets.first { $0.name == currentTarget } }

    private let alertDefaultsKey = "XiaorNotifiedAlertIDs"
    private lazy var deliveredAlertIDs = Set(UserDefaults.standard.stringArray(forKey: alertDefaultsKey) ?? [])
    private var deliveringAlerts = false
    private var lastPagedAlertID: String?
    private var notificationsEnabled = false

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
                                            willPresent notification: UNNotification,
                                            withCompletionHandler completion: @escaping (UNNotificationPresentationOptions) -> Void) {
        completion([.banner, .sound])
    }

    private func notifyUnread(_ snapshot: OverviewSnapshot?) {
        guard notificationsEnabled, !deliveringAlerts, let snapshot,
              let alerts = snapshot.overview.evolveAlerts, !alerts.isEmpty else { return }
        let hasMore = (snapshot.unreadTotal ?? alerts.count) > alerts.count
        guard hasMore || alerts.contains(where: { $0.acked != true && !deliveredAlertIDs.contains($0.id) }) else { return }
        deliveringAlerts = true
        Task {
            defer { deliveringAlerts = false }
            let center = UNUserNotificationCenter.current()
            guard (try? await center.requestAuthorization(options: [.alert, .sound])) == true else { return }
            do {
                // Older hubs omit the total and return this first page newest first.
                let firstPage = snapshot.unreadTotal == nil ? Array(alerts.reversed()) : alerts
                try await deliverAlerts(firstPage, using: center)
                guard hasMore, let tail = firstPage.last else {
                    lastPagedAlertID = firstPage.last?.id
                    return
                }
                var after = lastPagedAlertID ?? tail.id
                if firstPage.contains(where: { $0.id == after }) { after = tail.id }
                let limit = 50
                while let page = await Agentctl.json([EvolveAlert].self,
                    "alerts list --after \(Agentctl.q(after)) --limit \(limit)") {
                    guard let last = page.last, last.id != after else { return }
                    try await deliverAlerts(page, using: center)
                    lastPagedAlertID = last.id
                    if page.count < limit { return }
                    after = last.id
                }
            } catch {
                // Retry the unfinished page on the next overview poll.
                return
            }
        }
    }

    private func deliverAlerts(_ alerts: [EvolveAlert], using center: UNUserNotificationCenter) async throws {
        for alert in alerts where alert.acked != true && !deliveredAlertIDs.contains(alert.id) {
            let content = UNMutableNotificationContent()
            content.title = alert.title ?? "自迭代告警"
            content.subtitle = alert.level ?? ""
            content.body = alert.body ?? ""
            content.sound = .default
            let request = UNNotificationRequest(identifier: alert.id, content: content, trigger: nil)
            try await center.add(request)
            deliveredAlertIDs.insert(alert.id)
            UserDefaults.standard.set(Array(deliveredAlertIDs), forKey: alertDefaultsKey)
        }
    }

    var metaURL: URL {
        let d = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("FHYRouter", isDirectory: true)
        try? FileManager.default.createDirectory(at: d, withIntermediateDirectories: true)
        return d.appendingPathComponent("meta.json")
    }

    func loadMeta() {
        guard let d = try? Data(contentsOf: metaURL),
              let m = try? JSONDecoder().decode(MetaStore.self, from: d) else { return }
        meta = m
    }

    func saveMeta() {
        if let d = try? JSONEncoder().encode(meta) { try? d.write(to: metaURL) }
    }

    /// 窗口出现后启动：首轮刷新 + 定时轮询。
    func startup() async {
        guard !notificationsEnabled else { return }
        notificationsEnabled = true
        UNUserNotificationCenter.current().delegate = self
        loadMeta()
        await loadOverview()
        await refreshAll()
        timer = Timer.scheduledTimer(withTimeInterval: 6, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.refreshAll() }
        }
    }

    // MARK: 刷新

    func refreshAll() async {
        async let b = Agentctl.heartbeat()
        let jt = currentTarget
        async let snapshot = OverviewSnapshot.fetch(jt)
        let t = await Agentctl.targets()
        if !t.isEmpty {
            var updated = t
            for i in updated.indices where togglingSched.contains(updated[i].name) {
                if let local = targets.first(where: { $0.name == updated[i].name }) {
                    updated[i].paused = local.paused
                    updated[i].pauseNote = local.pauseNote
                }
            }
            targets = updated
            if !updated.contains(where: { $0.name == currentTarget }) {
                currentTarget = updated[0].name
            }
        }
        let hb = await b
        beats = hb.rows
        idleWorkers = hb.idleWorkers
        lastBeat = Date()
        let result = await snapshot
        notifyUnread(result)
        let overview = result?.overview
        if jt == currentTarget {
            let disk = t.first { $0.name == jt }?.latest
            let local = sessions.first { $0.id == disk?.id }
            let transcriptChanged = disk != nil && (local?.mtime != disk?.mtime || local?.turns != disk?.turns)
            if let jobs = overview?.jobs {
                updateRunning(jobs, transcriptChanged: transcriptChanged)
            } else {
                let jobs = await Agentctl.jobs(jt)
                if jt == currentTarget { updateRunning(jobs, transcriptChanged: transcriptChanged) }
            }
        }
        if jt == currentTarget, let payload = overview?.todos {
            applyTodos(payload)
        } else {
            await refreshTodos()
        }
    }

    func updateRunning(_ jobs: [JobRow], transcriptChanged: Bool = false) {
        recentJobs = jobs
        var s = Set(jobs.filter { $0.state == "running" }.compactMap { j -> String? in
            let id = j.sid ?? ""
            return id.isEmpty ? (j.resume ?? "") : id
        }.filter { !$0.isEmpty })
        // 自己正盯着的这段刚起头、远端还没报 sid 时也算在跑
        if busy, let sid = currentSid { s.insert(sid) }
        if s != runningSids { runningSids = s }
        // 别处（cron / router）新起的会话不在列表里，或有任务刚收尾：重拉一次会话列表，侧栏才跟得上
        let known = Set(sessions.map(\.id))
        let finished = lastRunning.subtracting(s)
        lastRunning = s
        if transcriptChanged || !s.subtracting(known).isEmpty || !finished.isEmpty, !refreshingSessions {
            refreshingSessions = true
            let t = currentTarget
            Task { [weak self] in
                let list = await Agentctl.sessions(t)
                guard let self else { return }
                self.refreshingSessions = false
                guard t == self.currentTarget, !list.isEmpty else { return }
                let selected = self.currentSid
                let previous = self.sessions.first { $0.id == selected }
                self.sessions = list
                self.rebuildRows()
                if let sid = selected, let item = list.first(where: { $0.id == sid }),
                   previous?.mtime != item.mtime, !self.busy, !self.sideBusy,
                   let tr = await Agentctl.transcript(t, sid),
                   self.currentTarget == t, self.currentSid == sid,
                   !self.busy, !self.sideBusy, tr.id == sid {
                    self.applyHistory(tr)
                    self.messages = []
                }
            }
        }
    }
    private var lastRunning: Set<String> = []
    private var refreshingSessions = false

    /// 自动会话的提示词很长，侧栏只留角色：「你是 hpc-ops 的「拉取」子会话（角色3_pull）…」→「拉取 · 3_pull」
    static func shortAutoTitle(_ t: String) -> String {
        let s = t as NSString
        let rx = try! NSRegularExpression(pattern: #"「([^」]{1,12})」子会话(?:（角色\s*([\w-]+)）)?"#)
        guard let m = rx.firstMatch(in: t, range: NSRange(location: 0, length: s.length)) else { return t }
        let role = s.substring(with: m.range(at: 1))
        let code = m.range(at: 2).location != NSNotFound ? s.substring(with: m.range(at: 2)) : ""
        return code.isEmpty ? role : "\(role) · \(code)"
    }

    /// 把远端会话 + 本地元数据合成侧栏行。
    func rebuildRows() {
        // 回退出来的新会话接替原会话：原会话归档（不删，归档里能找回），
        // 自定义标题、分组、置顶搬到新会话上。每段新会话只处理一次，之后用户手动改的不会被覆盖。
        var changed = false
        for s in sessions {
            guard let old = s.rewoundFrom,
                  meta.note(currentTarget, s.id).rewindHandled != true else { continue }
            let o = meta.note(currentTarget, old)
            meta.update(currentTarget, s.id) { n in
                if n.title == nil { n.title = o.title }
                if n.group == nil { n.group = o.group }
                n.pinned = n.pinned || o.pinned
                n.rewindHandled = true
            }
            meta.update(currentTarget, old) { n in
                n.archived = true
                n.pinned = false
            }
            changed = true
        }

        // 把 router / weclaw / cron 发起的会话自动放进「自动」分组。
        // 只在首次见到这段会话时设置（用户之后手动改了分组就不再覆盖）。
        // initiator 来源：recentJobs（任务还在列表里）或 SessionMeta.initiator（持久化的 sidecar）。
        let autoGroup = "自动"
        let autoInitiators: Set<String> = ["router", "weclaw", "cron"]
        // 1) 从 jobs 列表
        for j in recentJobs where autoInitiators.contains(j.initiator ?? "") {
            let sid = j.sid ?? j.resume ?? ""
            guard !sid.isEmpty else { continue }
            let n = meta.note(currentTarget, sid)
            if n.group == nil && !n.archived {
                meta.update(currentTarget, sid) { $0.group = autoGroup }
                changed = true
            }
        }
        // 2) 从 SessionMeta.initiator（agentctl 持久化的 sidecar，任务消失后仍有效）
        for s in sessions where autoInitiators.contains(s.initiator ?? "") {
            let n = meta.note(currentTarget, s.id)
            if n.group == nil && !n.archived {
                meta.update(currentTarget, s.id) { $0.group = autoGroup }
                changed = true
            }
        }
        if changed { saveMeta() }

        var out: [SideRow] = []
        for s in sessions {
            let n = meta.note(currentTarget, s.id)
            out.append(SideRow(
                sid: s.id,
                title: n.title ?? (["router", "cron", "weclaw"].contains(s.initiator ?? "")
                                    ? Self.shortAutoTitle(s.title) : s.title),
                subtitle: s.updated.formatted(date: .abbreviated, time: .shortened),
                percent: s.percent,
                pinned: n.pinned,
                archived: n.archived,
                group: n.group,
                isFork: n.forkOf != nil))
        }
        rows = out
    }

    // MARK: 会话操作

    func rename(_ sid: String, _ title: String) {
        meta.update(currentTarget, sid) { $0.title = title.isEmpty ? nil : title }
        saveMeta(); rebuildRows()
    }

    func togglePin(_ sid: String) {
        meta.update(currentTarget, sid) { $0.pinned.toggle() }
        saveMeta(); rebuildRows()
    }

    func toggleArchive(_ sid: String) {
        meta.update(currentTarget, sid) { $0.archived.toggle() }
        saveMeta(); rebuildRows()
    }

    func setGroup(_ sid: String, _ group: String?) {
        meta.update(currentTarget, sid) { $0.group = group }
        saveMeta(); rebuildRows()
    }

    func newGroup(_ name: String) {
        meta.addGroup(currentTarget, name)
        saveMeta(); rebuildRows()
    }

    func deleteGroup(_ name: String) {
        meta.removeGroup(currentTarget, name)
        saveMeta(); rebuildRows()
    }

    // MARK: 回退与旁支

    func loadCheckpoints() async {
        guard let sid = sessionId else { checkpoints = []; return }
        checkpoints = await Agentctl.checkpoints(currentTarget, sid)
    }

    /// 回退到第 n 个用户输入之前，切到复制出来的新会话。
    func rewind(to index: Int) async -> String {
        guard let sid = sessionId else { return "没有可回退的会话" }
        guard let r = await Agentctl.rewind(currentTarget, sid, to: index) else {
            return "回退失败"
        }
        guard r.ok, let newSid = r.sid else { return "回退失败：\(r.error ?? "")" }
        // 不改标题：让它在列表里和普通会话一样显示
        sessions = await Agentctl.sessions(currentTarget)
        rebuildRows()
        await loadTranscript(newSid)
        return "已回退：丢掉 \(r.dropped_turns ?? 0) 轮，新会话 \(String(newSid.prefix(8)))"
    }

    static func norm(_ s: String) -> String {
        s.trimmingCharacters(in: .whitespacesAndNewlines).replacingOccurrences(of: "\n", with: " ")
    }

    /// 回退点存的是用户输入的前 120 字（换行变空格）。短消息要求完全相同，长消息比前 40 字。
    static func cpMatches(_ cp: Checkpoint, _ n: String) -> Bool {
        if cp.text == String(n.prefix(120)) { return true }
        return n.count >= 20 && cp.text.hasPrefix(String(n.prefix(40)))
    }

    /// 这条用户消息在「文字相同的用户消息」里是倒数第几个；历史可能截掉了开头，所以从后往前数。
    func occurrenceFromEnd(text: String, id: UUID) -> Int {
        let n = Self.norm(text)
        let first: ([Block]) -> String = { Self.norm($0.first(where: { $0.kind == "text" })?.text ?? "") }
        let ids = history.filter { $0.role == "user" && first($0.blocks) == n }.map(\.id)
            + messages.filter { $0.role == "user" && first($0.blocks) == n }.map(\.id)
        guard let pos = ids.lastIndex(of: id) else { return 0 }
        return ids.count - 1 - pos
    }

    /// 界面上的一条用户消息对应第几个回退点。
    func checkpointIndex(for text: String, occ: Int = 0) -> Int? {
        let n = Self.norm(text)
        guard !n.isEmpty else { return nil }
        let hits = checkpoints.filter { Self.cpMatches($0, n) }
        guard !hits.isEmpty else { return nil }
        return hits[max(0, hits.count - 1 - occ)].index
    }

    /// 从这条消息处回退。回退点每次现拿：这一轮刚发的消息不在之前载入的列表里。
    func rewindToMessage(_ text: String, occ: Int = 0) async -> (Bool, String) {
        guard let sid = sessionId else { return (false, "还没有会话，没法回退") }
        statusLine = "正在回退…"
        checkpoints = await Agentctl.checkpoints(currentTarget, sid)
        guard let i = checkpointIndex(for: text, occ: occ) else {
            return (false, "没找到这条消息对应的回退点（这段会话共 \(checkpoints.count) 个回退点）。")
        }
        let msg = await rewind(to: i)
        return (msg.hasPrefix("已回退"), msg)
    }

    /// 从这条消息处分叉：保留到这一条为止，接下去是独立的新会话。
    func forkFromMessage(_ text: String, occ: Int = 0) async -> (Bool, String) {
        guard let sid = sessionId else { return (false, "还没有会话") }
        statusLine = "正在分叉…"
        checkpoints = await Agentctl.checkpoints(currentTarget, sid)
        guard let i = checkpointIndex(for: text, occ: occ) else {
            return (false, "没找到这条消息对应的位置（这段会话共 \(checkpoints.count) 个回退点）。")
        }
        let r = await Agentctl.forkAt(currentTarget, sid, at: i)
        guard let r, r.ok, let newSid = r.sid else {
            return (false, "分叉失败：\(r?.error ?? "远端没有返回")")
        }
        meta.update(currentTarget, newSid) { n in
            n.forkOf = sid
        }
        saveMeta()
        sessions = await Agentctl.sessions(currentTarget)
        rebuildRows()
        await loadTranscript(newSid)
        return (true, "已分叉出新会话 \(String(newSid.prefix(8)))")
    }

    /// 旁支提问：btw 不保留副本，subtask 保留。
    func askSide(_ question: String, keep: Bool) {
        guard let sid = sessionId, !question.isEmpty else { return }
        sideBusy = true
        let label = keep ? "子任务" : "旁支"
        messages.append(ChatMessage(
            role: "assistant",
            blocks: [Block(kind: "text", text: "**\(label)**：\(question)")],
            finished: false))
        let pid = messages.last?.id

        var sawError = ""
        running = Agentctl.side(
            target: currentTarget, sid: sid, question: question, keep: keep,
            onLine: { [weak self] line in
                guard let self, let pid,
                      let d = line.data(using: .utf8),
                      let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return }
                let type = o["type"] as? String
                if type == "stream_event",
                   let ev = o["event"] as? [String: Any],
                   ev["type"] as? String == "content_block_delta",
                   let delta = ev["delta"] as? [String: Any],
                   delta["type"] as? String == "text_delta",
                   let t = delta["text"] as? String {
                    if let i = self.messages.firstIndex(where: { $0.id == pid }) {
                        if let j = self.messages[i].blocks.indices.last {
                            self.messages[i].blocks[j].text += t
                        }
                    }
                } else if type == "result", let r = o["result"] as? String, !r.isEmpty {
                    if let i = self.messages.firstIndex(where: { $0.id == pid }),
                       self.messages[i].blocks.count == 1 {
                        self.messages[i].blocks[0].text += "\n\n" + r
                    }
                }
            },
            onExit: { [weak self] code, err in
                guard let self else { return }
                sawError = err
                if let pid, let i = self.messages.firstIndex(where: { $0.id == pid }) {
                    self.messages[i].finished = true
                    if code != 0 {
                        self.messages[i].blocks.append(
                            Block(kind: "text", text: "失败：" + String(err.prefix(300))))
                    }
                }
                self.sideBusy = false
                self.running = nil
                _ = sawError
                if keep {
                    Task {
                        self.sessions = await Agentctl.sessions(self.currentTarget)
                        self.rebuildRows()
                    }
                }
            })
    }

    /// 远端删会话，本地元数据一起清。
    func deleteSession(_ sid: String) async {
        if await Agentctl.deleteSession(currentTarget, sid) {
            meta.remove(currentTarget, sid)
            saveMeta()
            sessions.removeAll { $0.id == sid }
            if currentSid == sid {
                currentSid = nil
                history = []
                messages = []
            }
            rebuildRows()
        }
    }

    /// 分叉：接一段新对话，第一次发消息时用 --resume 原会话 + --fork-session。
    func fork(_ sid: String) {
        let n = meta.note(currentTarget, sid)
        let srcTitle = n.title ?? sessions.first { $0.id == sid }?.title ?? sid
        currentSid = sid
        sessionId = sid
        forkMode = true
        forkFromTitle = srcTitle
        history = []
        messages = []
        percent = 0
        tokens = 0
        statusLine = "分叉自：\(srcTitle.prefix(20))（发第一条消息后才落地）"
    }

    var forkMode = false
    var forkFromTitle = ""

    /// 心跳表里查某个 worker 的状态
    func beat(_ name: String) -> Beat? {
        beats.first { $0.name == name }
    }

    // MARK: worker 管理

    func createWorker(_ name: String, kind: String) async -> (Bool, String) {
        let r = await Agentctl.newWorker(name, kind: kind)
        await refreshAll()
        return r
    }

    func deleteWorker(_ name: String, force: Bool = false) async -> (Bool, String) {
        let r = await Agentctl.deleteWorker(name, force: force)
        if r.0 && currentTarget == name {
            currentTarget = "router"
        }
        await refreshAll()
        return r
    }

    func loadConfig() async {
        configLoading = true
        workerConfig = await Agentctl.workerConfig(currentTarget)
        configLoading = false
    }

    func addSkill(_ name: String, _ desc: String) async {
        _ = await Agentctl.addSkill(currentTarget, name, desc)
        await loadConfig()
    }

    func removeSkill(_ dir: String) async {
        _ = await Agentctl.deleteSkill(currentTarget, dir)
        await loadConfig()
    }

    func addMCP(_ name: String, _ spec: String) async {
        _ = await Agentctl.addMCP(currentTarget, name: name, spec: spec)
        await loadConfig()
    }

    func removeMCP(_ name: String) async {
        _ = await Agentctl.deleteMCP(currentTarget, name)
        await loadConfig()
    }

    func setWorkerModel(_ m: String) async {
        _ = await Agentctl.setModel(currentTarget, m)
        await loadConfig()
    }

    func setWorkerSchedule(_ name: String, enabled: Bool) async {
        guard !togglingSched.contains(name) else { return }
        togglingSched.insert(name)
        let wantPause = !enabled
        let prevPaused = targets.first { $0.name == name }?.paused
        let prevNote = targets.first { $0.name == name }?.pauseNote
        if let idx = targets.firstIndex(where: { $0.name == name }) {
            targets[idx].paused = wantPause
            targets[idx].pauseNote = wantPause ? "正在暂停…" : ""
        }
        let (ok, err) = await Agentctl.setSchedule(
            name,
            paused: wantPause,
            reason: wantPause ? "从 Router 客户端暂停" : nil
        )
        togglingSched.remove(name)
        if !ok {
            if let idx = targets.firstIndex(where: { $0.name == name }) {
                targets[idx].paused = prevPaused
                targets[idx].pauseNote = prevNote
            }
            notice = "切换 \(name) 自动调度失败：\(err)"
            return
        }
        statusLine = enabled ? "已恢复 \(name) 自动调度" : "已暂停 \(name) 自动调度（仍可手动对话）"
        await refreshAll()
    }

    func setAllSchedules(enabled: Bool) async {
        let names = targets.filter(\.hasSched).map(\.name)
        guard !names.isEmpty else { return }
        for n in names { togglingSched.insert(n) }
        let wantPause = !enabled
        for idx in targets.indices where targets[idx].hasSched {
            targets[idx].paused = wantPause
            targets[idx].pauseNote = wantPause ? "正在暂停…" : ""
        }
        let (ok, err) = await Agentctl.setSchedule(
            "all",
            paused: wantPause,
            reason: wantPause ? "从 Router 客户端一键全部暂停" : nil
        )
        for n in names { togglingSched.remove(n) }
        if !ok {
            notice = "批量切换自动调度失败：\(err)"
        } else {
            statusLine = enabled ? "已恢复全部 worker 自动调度" : "已暂停全部 worker 自动调度"
        }
        await refreshAll()
    }

    func select(_ name: String) {
        guard name != currentTarget else { return }
        detach()
        currentTarget = name
        sessions = []
        history = []
        messages = []
        currentSid = nil
        sessionId = nil
        percent = 0
        tokens = 0
        workerConfig = nil
        runningSids = []
        // 一次 ssh 拿齐会话、命令、todo、配置、后台任务；不要拆成好几个 Task 各发一条
        Task { await loadOverview() }
    }

    /// 切换目标和启动时用：overview 一次拿齐，避免七八条 ssh 串起来卡一两秒。
    func loadOverview() async {
        let t = currentTarget
        guard let result = await OverviewSnapshot.fetch(t) else { return }
        notifyUnread(result)
        guard t == currentTarget else { return }   // 期间又切走了，丢掉这次结果
        apply(result.overview)
    }

    private func apply(_ ov: Overview) {
        if let list = ov.sessions {
            sessions = list
            rebuildRows()
        }
        if let c = ov.commands { commands = c }
        if let td = ov.todos { applyTodos(td) }
        if let cfg = ov.config { workerConfig = cfg }
        // 记下哪些会话在跑；真正接管在 loadTranscript 里按会话对上再做
        if let js = ov.jobs { updateRunning(js) }
        // 默认接最近一段（没在分叉/新会话状态时）
        if let first = rows.first(where: { !$0.archived }), currentSid == nil, !forkMode {
            Task { await loadTranscript(first.sid) }
        }
    }

    func loadSessions() async {
        await loadOverview()
    }

    func loadTranscript(_ sid: String) async {
        // 只拦「重载正在流式输出的这一段」：那会清空 messages，输出就没地方写。
        // 用户主动点别的会话或切目标必须能切过去，否则 busy 一旦卡住就再也切不动。
        if busy && sid == currentSid && !messages.isEmpty {
            FileHandle.standardError.write(Data("[loadTranscript] 正在输出，忽略对同一段的重载 \(sid.prefix(8))\n".utf8))
            return
        }
        detach()
        currentSid = sid
        messages = []
        history = []
        let target = currentTarget
        guard let tr = await Agentctl.transcript(target, sid), tr.id == sid,
              currentTarget == target, currentSid == sid, !busy else { return }
        applyHistory(tr)
        if let m = sessions.first(where: { $0.id == sid }) {
            percent = m.percent
            tokens = m.tokens
            if !m.model.isEmpty { model = m.model }
        }
        // 回退点随会话一起载入，消息右键才能直接用
        let points = await Agentctl.checkpoints(target, sid)
        guard currentTarget == target, currentSid == sid, !busy else { return }
        checkpoints = points
        await adoptRunningJob()
    }

    private func applyHistory(_ tr: Transcript) {
        sessionId = tr.id
        history = tr.messages.filter { !($0.role == "user" && $0.blocks.first?.text.hasPrefix("This session is being continued") == true) }
        tokens = tr.tokens
        percent = tr.percent
    }

    func newSession() {
        detach()
        forkMode = false
        currentSid = nil
        sessionId = nil
        history = []
        messages = []
        percent = 0
        tokens = 0
        statusLine = "新会话"
    }

    func refreshTodos() async {
        let t = currentTarget
        guard let p = await Agentctl.todos(t) else { return }
        guard t == currentTarget else { return }
        applyTodos(p)
    }

    private func applyTodos(_ p: TodosPayload) {
        if !p.todos.isEmpty { todos = p.todos }
        tasks = Self.parseBoard(p.board)
    }

    /// 从任务板 INDEX.md 的表格里抽任务行。
    static func parseBoard(_ md: String) -> [TaskRow] {
        var rows: [TaskRow] = []
        for line in md.split(separator: "\n") {
            let s = line.trimmingCharacters(in: .whitespaces)
            guard s.hasPrefix("|"), !s.hasPrefix("|---"), !s.hasPrefix("| 任务") else { continue }
            var cells = s.split(separator: "|").map {
                $0.trimmingCharacters(in: .whitespaces)
            }
            if cells.first?.isEmpty == true { cells.removeFirst() }
            if cells.last?.isEmpty == true { cells.removeLast() }
            guard cells.count >= 3 else { continue }
            let detail = cells.count > 3 ? cells[3] : ""
            rows.append(TaskRow(task: cells[0], worker: cells[1], state: cells[2], detail: detail))
        }
        return rows
    }

    // MARK: 发送

    func send(_ text: String, attachments: [String] = []) {
        let t = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !t.isEmpty || !attachments.isEmpty else { return }

        // 任务还在跑：不打搅它，直接把这句话送进它正在用的那个进程（steering）
        if busy, let job = currentJob {
            var shown = t
            if !attachments.isEmpty {
                shown += (shown.isEmpty ? "" : "\n") + attachments.map { "📎 " + ($0 as NSString).lastPathComponent }.joined(separator: "\n")
            }
            messages.append(ChatMessage(role: "user", blocks: [Block(kind: "text", text: shown)]))
            // 这一轮的回答到此为止，后面的话另起一个气泡，别和上一轮的输出糊在一起
            closePending()
            statusLine = "已插话，等它回应…"
            let nonImagesInject = attachments.filter { !Self.isImage($0) }
            var prompt = t.isEmpty ? "看一下我上传的文件" : t
            if !nonImagesInject.isEmpty {
                prompt += "\n\n【附件】以下文件已上传到服务器，需要时用 Read 或 Bash 工具访问：\n"
                    + nonImagesInject.map { "- \($0)" }.joined(separator: "\n")
            }
            Task { [weak self] in
                let (ok, err) = await Agentctl.inject(job, text: prompt)
                guard let self else { return }
                if ok { return }
                // 任务刚好收尾了：那就当成一条新消息接着发（带会话续接）
                if err.contains("not running") {
                    self.busy = false
                    self.currentJob = nil
                    self.send(prompt, attachments: attachments)
                    return
                }
                if err.contains("不支持插话") {
                    self.messages.append(ChatMessage(role: "assistant", blocks: [
                        Block(kind: "error",
                              text: "这个任务是在插话功能之前启动的，没法中途塞话进去。等它跑完，或者点下面的方块取消再重发。")
                    ]))
                    self.statusLine = "老任务不支持插话"
                    return
                }
                self.messages.append(ChatMessage(role: "assistant", blocks: [
                    Block(kind: "error", text: "插话没送进去：\(err)")
                ]))
                self.statusLine = "插话失败"
            }
            return
        }

        guard !busy else { return }

        var blocks: [Block] = []
        var shown = t
        if !attachments.isEmpty {
            shown += (shown.isEmpty ? "" : "\n") + attachments.map { "📎 " + ($0 as NSString).lastPathComponent }.joined(separator: "\n")
        }
        blocks.append(Block(kind: "text", text: shown))
        messages.append(ChatMessage(role: "user", blocks: blocks))

        let placeholder = ChatMessage(role: "assistant", blocks: [], finished: false)
        messages.append(placeholder)
        pendingId = placeholder.id
        busy = true
        statusLine = "思考中…"

        let images = attachments.filter { Self.isImage($0) }
        let nonImages = attachments.filter { !Self.isImage($0) }
        var prompt = t.isEmpty ? "看一下我上传的文件" : t
        if !nonImages.isEmpty {
            prompt += "\n\n【附件】以下文件已上传到服务器，需要时用 Read 或 Bash 工具访问：\n"
                + nonImages.map { "- \($0)" }.joined(separator: "\n")
        }

        let wasFork = forkMode
        let target = currentTarget
        let mdl = model.isEmpty ? nil : model
        let resume = sessionId
        Task { [weak self] in
            let r = await Agentctl.startJob(target: target, prompt: prompt, model: mdl,
                                            resume: resume, fork: wasFork, images: images)
            guard let self, self.currentTarget == target, self.pendingId == placeholder.id else { return }
            guard r.ok, let job = r.job else {
                let msg = r.error == "busy" ? "这段会话已有任务在跑。要并行做别的事，点「新会话」另开一段。" : (r.error ?? "启动失败")
                self.finish(code: 1, err: msg)
                return
            }
            if r.injected == true {
                // 这段会话的任务还活着（比如在等后台命令），话已经插进去了：接着看它的输出，不重放旧的
                self.statusLine = "已插话，等它回应…"
                self.attach(job: job, target: target, from: r.offset ?? 0)
                return
            }
            self.attach(job: job, target: target)
        }
    }

    /// 接上一个远端任务：每秒取一次新增事件，直到它不再是 running。
    /// 任务在远端独立运行，这里断了不影响它；取不到只是这一轮没拿到，下一轮接着取。
    func attach(job: String, target: String, from start: Int = 0, cursor: TranscriptCursor? = nil) {
        pollTask?.cancel()
        currentJob = job
        answerInHistory = cursor?.answerInHistory ?? false
        jobTarget = target
        busy = true
        pollTask = Task { [weak self] in
            var offset = start
            var misses = 0
            var lastActivity = Date()
            let formatter = ISO8601DateFormatter()
            formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            while !Task.isCancelled {
                guard let self else { return }
                if let t = await Agentctl.tail(job, from: offset) {
                    if Task.isCancelled || self.currentJob != job { return }
                    misses = 0
                    // 拿到了新事件就更新活动时间
                    if !t.lines.isEmpty { lastActivity = Date() }
                    if let ts = t.lastTs,
                       let d = formatter.date(from: ts) ?? ISO8601DateFormatter().date(from: ts) {
                        lastActivity = d
                    }
                    offset = t.offset
                    for l in t.lines { self.handle(l, cursor: cursor) }
                    if t.more == true { continue }
                    if t.state != "running" {
                        self.finishJob(t)
                        return
                    }
                    if t.idle == true {
                        // 这一轮答完了，进程只是在等后台命令；收起气泡，别一直显示「思考中」
                        self.closePending()
                        self.statusLine = "这一轮已答完（后台还有命令在跑），发消息会接着这段对话"
                        try? await Task.sleep(for: .milliseconds(1500))
                        continue
                    }
                    // 更新状态行：显示上次有输出距现在多久
                    let idle = Int(-lastActivity.timeIntervalSinceNow)
                    if idle >= 60 {
                        let mins = idle / 60
                        let icon = idle >= 300 ? "⚠️ " : ""
                        self.statusLine = "\(icon)思考中…（\(mins) 分钟无新输出）"
                    } else {
                        self.statusLine = "思考中…"
                    }
                } else {
                    guard !Task.isCancelled, self.currentJob == job else { return }
                    misses += 1
                    if misses >= 3 { self.statusLine = "连不上服务器，重试中…（任务仍在远端运行）" }
                }
                try? await Task.sleep(for: .milliseconds(misses > 0 ? 3000 : 1000))
            }
        }
    }

    static func isImage(_ p: String) -> Bool {
        let e = (p as NSString).pathExtension.lowercased()
        return ["png", "jpg", "jpeg", "gif", "webp", "bmp", "heic", "tiff"].contains(e)
    }

    func stop() {
        running?.terminate()
        running = nil
        // 点取消就是在远端取消：杀掉那个任务的整个进程组，之后由轮询看到 cancelled 收尾
        if let job = currentJob {
            Task { _ = await Agentctl.cancel(job) }
        }
    }

    /// 只停止本地轮询，不动远端任务：切目标、切会话时用。
    func detach() {
        pollTask?.cancel()
        pollTask = nil
        currentJob = nil
        jobTarget = nil
        pendingId = nil
        busy = false
    }

    /// 远端这个目标上有正在跑的任务（比如关过应用、或者别处发起的），就接着看。
    func adoptRunningJob() async {
        let t = currentTarget
        guard !busy, let sid = currentSid else { return }
        let rows = await Agentctl.jobs(t)
        guard t == currentTarget, !busy, currentSid == sid else { return }
        updateRunning(rows)
        if let j = rows.first(where: {
            $0.state == "running" && ($0.sid == sid || ($0.sid ?? "").isEmpty && $0.resume == sid)
        }) {
            guard let snapshot = await Agentctl.transcript(t, sid, job: j.id),
                  snapshot.id == sid, let cursor = snapshot.cursor,
                  t == currentTarget, currentSid == sid, !busy else { return }
            applyHistory(snapshot)
            messages = []
            statusLine = "这段会话的任务还在跑，已接上"
            attach(job: j.id, target: t, from: cursor.offset, cursor: cursor)
        }
    }

    var perm: PermMode {
        PermMode(rawValue: workerConfig?.perm ?? "") ?? .bypassPermissions
    }

    func setPerm(_ m: PermMode) async {
        _ = await Agentctl.setPerm(currentTarget, m.rawValue)
        await loadConfig()
    }

    private func finishJob(_ t: TailResult) {
        let ok = t.state == "done"
        let msg = t.state == "cancelled" ? "已取消" : (t.err ?? "")
        if !ok, pendingId == nil { _ = ensurePending() }
        finish(code: ok ? 0 : 1, err: msg)
        if t.state == "cancelled" { statusLine = "已取消" }
    }

    /// 收掉这一轮的气泡：插话之后，新一轮输出要另起一条。
    private func closePending() {
        guard let pid = pendingId else { return }
        if let i = messages.firstIndex(where: { $0.id == pid }) {
            messages[i].finished = true
        }
        pendingId = nil
    }

    /// 需要往「当前这条回答」里写字时，没有就先建一条。
    private func ensurePending() -> UUID? {
        if let pid = pendingId { return pid }
        let ph = ChatMessage(role: "assistant", blocks: [], finished: false)
        messages.append(ph)
        pendingId = ph.id
        return ph.id
    }

    private func appendBlock(kind: String, text: String) {
        guard let pid = ensurePending() else { return }
        if let i = messages.firstIndex(where: { $0.id == pid }) {
            if let j = messages[i].blocks.indices.last, messages[i].blocks[j].kind == kind, kind != "tool" {
                messages[i].blocks[j].text += text
            } else {
                messages[i].blocks.append(Block(kind: kind, text: text))
            }
        }
    }

    private func addTool(name: String, detail: String) {
        guard let pid = ensurePending() else { return }
        if let i = messages.firstIndex(where: { $0.id == pid }) {
            messages[i].blocks.append(Block(kind: "tool", text: detail, name: name))
        }
    }

    private func handle(_ line: String, cursor: TranscriptCursor? = nil) {
        guard let d = line.data(using: .utf8),
              let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
              let type = o["type"] as? String else { return }

        switch type {
        case "system":
            if let sid = o["session_id"] as? String {
                sessionId = sid
                currentSid = sid
                runningSids.insert(sid)
                if forkMode {
                    meta.update(currentTarget, sid) { n in
                        n.forkOf = sid
                        n.forkFromTitle = forkFromTitle
                        n.title = "↳ " + String(forkFromTitle.prefix(24))
                    }
                    saveMeta()
                    forkMode = false
                }
            }

        case "stream_event":
            guard let ev = o["event"] as? [String: Any],
                  let et = ev["type"] as? String,
                  et == "content_block_delta",
                  let delta = ev["delta"] as? [String: Any],
                  let dt = delta["type"] as? String else { return }
            if let cursor, let mid = o["api_message_id"] as? String,
               let index = ev["index"] as? Int, cursor.blocks.contains("\(mid):\(index)") { return }
            if dt == "text_delta", let s = delta["text"] as? String {
                answerInHistory = false
                appendBlock(kind: "text", text: s)
            } else if dt == "thinking_delta", let s = delta["thinking"] as? String {
                appendBlock(kind: "thinking", text: s)
            }

        case "assistant":
            guard let msg = o["message"] as? [String: Any],
                  let content = msg["content"] as? [[String: Any]] else { return }
            let covered = (o["uuid"] as? String).map { cursor?.records.contains($0) == true } ?? false
            if content.contains(where: { $0["type"] as? String == "text" }) { answerInHistory = covered }
            if covered { return }
            if let u = msg["usage"] as? [String: Any] {
                let total = ["input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"]
                    .reduce(0) { $0 + (u[$1] as? Int ?? 0) }
                if total > 0 {
                    tokens = total
                    percent = Double(total) / 1_000_000 * 100
                }
            }
            for b in content where b["type"] as? String == "tool_use" {
                let name = b["name"] as? String ?? "?"
                var detail = ""
                if let inp = b["input"] as? [String: Any] {
                    for k in ["command", "file_path", "path", "pattern", "query", "prompt", "description"] {
                        if let v = inp[k] as? String { detail = v; break }
                    }
                }
                addTool(name: name, detail: String(detail.prefix(200)))
            }

        case "result":
            if let c = o["total_cost_usd"] as? Double, let pid = pendingId,
               let i = messages.firstIndex(where: { $0.id == pid }) {
                messages[i].cost = c
            }
            let failed = (o["is_error"] as? Bool ?? false) || (o["subtype"] as? String) == "error"
            if let r = o["result"] as? String, !r.isEmpty,
               (failed || !answerInHistory),
               let pid = ensurePending(), let i = messages.firstIndex(where: { $0.id == pid }),
               messages[i].text.isEmpty {
                // 出错时这一轮的 result 就是报错原因，别当成正常回答
                messages[i].blocks.append(Block(kind: failed ? "error" : "text", text: r))
            }

        default:
            break
        }
    }

    private func finish(code: Int32, err: String) {
        if let pid = pendingId, let i = messages.firstIndex(where: { $0.id == pid }) {
            messages[i].finished = true
            if messages[i].blocks.isEmpty {
                messages[i].blocks.append(Block(
                    kind: code == 0 ? "text" : "error",
                    text: code == 0 ? "（没有输出）" : String(err.prefix(2000))))
            } else if code != 0, !err.isEmpty,
                      !messages[i].blocks.contains(where: { $0.kind == "error" }) {
                // 已经有输出也不吞掉错误：stderr 单独摆一块
                messages[i].blocks.append(Block(kind: "error", text: String(err.prefix(2000))))
            }
        }
        pendingId = nil
        busy = false
        running = nil
        pollTask = nil
        currentJob = nil
        jobTarget = nil
        statusLine = code == 0 ? "就绪" : "出错（退出码 \(code)）"
        Task {
            await refreshAll()
            sessions = await Agentctl.sessions(currentTarget)
            rebuildRows()
        }
    }

}
