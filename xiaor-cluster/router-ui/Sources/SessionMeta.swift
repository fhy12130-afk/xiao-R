import Foundation

/// 本机保存的会话附加信息：分组、置顶、归档、自定义标题、分叉来源。
/// 远端只管会话内容，这些是纯 UI 的东西，不必污染服务器。
struct SessionNote: Codable, Hashable {
    var title: String? = nil
    var group: String? = nil
    var pinned: Bool = false
    var archived: Bool = false
    var forkOf: String? = nil
    var forkFromTitle: String? = nil
    /// 回退出来的会话：是否已经接替了原会话（原会话归档、标题分组置顶搬过来）。可选，旧数据里没有这个键。
    var rewindHandled: Bool? = nil
}

struct MetaStore: Codable {
    var notes: [String: SessionNote] = [:]      // key = "<target>/<sid>"
    var groups: [String: [String]] = [:]        // target -> 组名顺序

    static func key(_ target: String, _ sid: String) -> String {
        "\(target)/\(sid)"
    }

    func note(_ target: String, _ sid: String) -> SessionNote {
        notes[Self.key(target, sid)] ?? SessionNote()
    }

    mutating func update(_ target: String, _ sid: String, _ body: (inout SessionNote) -> Void) {
        let k = Self.key(target, sid)
        var n = notes[k] ?? SessionNote()
        body(&n)
        notes[k] = n
    }

    mutating func remove(_ target: String, _ sid: String) {
        notes.removeValue(forKey: Self.key(target, sid))
    }

    mutating func addGroup(_ target: String, _ name: String) {
        var g = groups[target] ?? []
        if !g.contains(name) { g.append(name) }
        groups[target] = g
    }

    mutating func removeGroup(_ target: String, _ name: String) {
        groups[target]?.removeAll { $0 == name }
        for (k, v) in notes where k.hasPrefix(target + "/") && v.group == name {
            notes[k]?.group = nil
        }
    }
}

/// 侧栏里的一项：可能是远端真实会话，也可能是一个还没落地的分叉。
struct SideRow: Identifiable, Hashable {
    var sid: String            // 真实 sid 或 fork-<uuid>
    var title: String
    var subtitle: String
    var percent: Double
    var pinned: Bool
    var archived: Bool
    var group: String?
    var isFork: Bool
    var id: String { sid }
}
