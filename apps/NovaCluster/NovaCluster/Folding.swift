//
//  Folding.swift
//  Nova Cluster 1.6.0 (Mac + iPad + iPhone + Apple TV)
//
//  Folding@home on every node of Nova's cluster (2026-12-01). The hub's /cluster carries a top-level `folding`
//  block (totals, team/donor stats, grouped pause reasons, one row per node) and each node may carry its own
//  `folding` row. This file holds the payload, the pure helpers the views and tests share, and the three views:
//  the map/card badge, the dashboard card and the drill-down section. Display-only: the app never pauses,
//  unpauses or configures a client — nova_folding.py on each node does that.
//
//  Every field is optional and decoding NEVER throws for this block: a malformed `folding` from the hub
//  hides the feature instead of breaking the whole /cluster snapshot. Hub text is data: NodeLines.clean.
//

import SwiftUI

/// Decodes a field if it is present and the right type; anything else is nil (never throws).
private extension KeyedDecodingContainer {
    func lenient<T: Decodable>(_ t: T.Type, _ k: Key) -> T? { (try? decodeIfPresent(t, forKey: k)) ?? nil }
}

/// One node's Folding@home row from the hub.
struct FoldingNode: Codable, Equatable {
    var node: String?
    var name: String?
    /// folding | ready | paused | offline | not_installed | blocked
    var state: String?
    /// "" | identity | night | gpu_busy | winrec | build | llm | memory | load | user_active | hold | offline | blocker
    var code: String?
    var reason: String?
    var progress: Double?
    var ppd: Double?
    var project: Double?
    var eta: String?
    var cpus: Double?
    var gpu_util: Double?
    var mem_free_pct: Double?
    var method: String?
    var blocker: String?
    var age_s: Double?

    enum CodingKeys: String, CodingKey {
        case node, name, state, code, reason, progress, ppd, project, eta, cpus, gpu_util, mem_free_pct, method, blocker, age_s
    }

    init(node: String? = nil, name: String? = nil, state: String? = nil, code: String? = nil, reason: String? = nil,
         progress: Double? = nil, ppd: Double? = nil, project: Double? = nil, eta: String? = nil, cpus: Double? = nil,
         gpu_util: Double? = nil, mem_free_pct: Double? = nil, method: String? = nil, blocker: String? = nil,
         age_s: Double? = nil) {
        self.node = node; self.name = name; self.state = state; self.code = code; self.reason = reason
        self.progress = progress; self.ppd = ppd; self.project = project; self.eta = eta; self.cpus = cpus
        self.gpu_util = gpu_util; self.mem_free_pct = mem_free_pct; self.method = method; self.blocker = blocker
        self.age_s = age_s
    }

    init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        node = c.lenient(String.self, .node); name = c.lenient(String.self, .name)
        state = c.lenient(String.self, .state); code = c.lenient(String.self, .code)
        reason = c.lenient(String.self, .reason); progress = c.lenient(Double.self, .progress)
        ppd = c.lenient(Double.self, .ppd); project = c.lenient(Double.self, .project)
        eta = c.lenient(String.self, .eta); cpus = c.lenient(Double.self, .cpus)
        gpu_util = c.lenient(Double.self, .gpu_util); mem_free_pct = c.lenient(Double.self, .mem_free_pct)
        method = c.lenient(String.self, .method); blocker = c.lenient(String.self, .blocker)
        age_s = c.lenient(Double.self, .age_s)
    }
}

/// The hub's top-level `folding` block.
struct FoldingSummary: Codable, Equatable {
    struct Identity: Codable, Equatable {
        var configured: Bool?
        var user: String?
        var team: Double?
    }
    struct Totals: Codable, Equatable {
        var nodes: Double?
        var installed: Double?
        var folding: Double?
        var paused: Double?
        var offline: Double?
        var ppd: Double?
        var wus_today: Double?
    }
    struct Team: Codable, Equatable {
        var name: String?
        var id: Double?
        var score: Double?
        var rank: Double?
        var wus: Double?
        var day: String?
        var week_points: Double?
    }
    struct Donor: Codable, Equatable {
        var name: String?
        var score: Double?
        var rank: Double?
        var wus: Double?
        var week_points: Double?
    }
    struct Why: Codable, Equatable {
        var code: String?
        var reason: String?
        var nodes: [String]?
    }

    var updated: String?
    var identity: Identity?
    var totals: Totals?
    var team: Team?
    var donor: Donor?
    var why: [Why]?
    var nodes: [FoldingNode]?

    enum CodingKeys: String, CodingKey { case updated, identity, totals, team, donor, why, nodes }

    init(updated: String? = nil, identity: Identity? = nil, totals: Totals? = nil, team: Team? = nil,
         donor: Donor? = nil, why: [Why]? = nil, nodes: [FoldingNode]? = nil) {
        self.updated = updated; self.identity = identity; self.totals = totals; self.team = team
        self.donor = donor; self.why = why; self.nodes = nodes
    }

    init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        updated = c.lenient(String.self, .updated)
        identity = c.lenient(Identity.self, .identity)
        totals = c.lenient(Totals.self, .totals)
        team = c.lenient(Team.self, .team)
        donor = c.lenient(Donor.self, .donor)
        why = c.lenient([Why].self, .why)
        nodes = c.lenient([FoldingNode].self, .nodes)
    }
}

enum FoldState: String {
    case folding, ready, paused, offline, notInstalled = "not_installed", blocked

    init(_ raw: String?) { self = FoldState(rawValue: (raw ?? "").lowercased()) ?? .paused }

    var word: String {
        switch self {
        case .folding: return "Folding"
        case .ready: return "Ready"
        case .paused: return "Paused"
        case .offline: return "Offline"
        case .notInstalled: return "Not installed"
        case .blocked: return "Blocked"
        }
    }
}

/// Pure helpers shared by the views and the tests.
enum FoldingText {
    static let green = Palette.RGB(0.42, 0.95, 0.62)

    /// A node's row: its own `folding`, else the summary's row for that hub node (matched by node or fleet name).
    static func row(for node: ClusterSnapshot.Node, in snap: ClusterSnapshot?) -> FoldingNode? {
        if let f = node.folding { return f }
        return snap?.folding?.nodes?.first { $0.node == node.node || $0.name == node.node }
    }

    /// The badge is shown only for installed clients the hub reports.
    static func showBadge(_ f: FoldingNode?) -> Bool {
        guard let f else { return false }
        return FoldState(f.state) != .notInstalled
    }

    static func color(_ f: FoldingNode?) -> Palette.RGB {
        switch FoldState(f?.state) {
        case .folding: return green
        case .ready: return Palette.teal
        case .paused: return f?.code == "identity" ? Palette.slate : Palette.amber
        case .offline, .notInstalled: return Palette.slate
        case .blocked: return Palette.rose
        }
    }

    static func symbol(_ f: FoldingNode?) -> String {
        let st = FoldState(f?.state)
        switch st {
        case .folding, .ready: return "atom"
        case .offline: return "wifi.exclamationmark"
        case .blocked: return "exclamationmark.triangle.fill"
        case .notInstalled: return "circle.dashed"
        case .paused: break
        }
        switch f?.code ?? "" {
        case "night": return "moon.zzz.fill"
        case "gpu_busy", "winrec": return "video.fill"
        case "build": return "hammer.fill"
        case "llm": return "brain"
        case "memory": return "memorychip"
        case "load": return "speedometer"
        case "user_active": return "person.fill"
        case "identity": return "key.fill"
        case "hold": return "hand.raised.fill"
        default: return "pause.circle.fill"
        }
    }

    /// The hub's words, cleaned; the state word only when the hub sent none.
    static func reason(_ f: FoldingNode?, max: Int = 120) -> String {
        let r = NodeLines.clean(f?.reason, max: max)
        return r.isEmpty ? FoldState(f?.state).word : r
    }

    static func progress(_ f: FoldingNode?) -> Double? {
        guard let p = f?.progress, p.isFinite else { return nil }
        return min(1, max(0, p))
    }

    /// "Folding · project 18213 · 62% · 41,200 PPD"
    static func line(_ f: FoldingNode?) -> String {
        var parts = [FoldState(f?.state).word]
        if let pr = f?.project, pr > 0 { parts.append("project \(Int(pr))") }
        if let p = progress(f) { parts.append("\(Int((p * 100).rounded(.down)))%") }
        if let ppd = f?.ppd, ppd > 0 { parts.append("\(Fmt.int(ppd)) PPD") }
        return parts.joined(separator: " · ")
    }

    static func detail(_ f: FoldingNode?) -> String {
        var parts: [String] = []
        if let e = f?.eta, !NodeLines.clean(e, max: 40).isEmpty { parts.append("ETA \(NodeLines.clean(e, max: 40))") }
        if let c = f?.cpus { parts.append(Fmt.plural(Int(c), "CPU", "CPUs")) }
        if let g = f?.gpu_util { parts.append("GPU \(Int(g.rounded()))% busy") }
        if let m = f?.mem_free_pct { parts.append("\(Int(m.rounded()))% memory free") }
        return parts.joined(separator: " · ")
    }

    static func configured(_ s: FoldingSummary?) -> Bool { s?.identity?.configured == true }

    /// "Team Nova · 1.2M points · rank #4,211" or the identity-pending line.
    static func headline(_ s: FoldingSummary) -> String {
        guard configured(s) else { return "Identity pending — donor name, team and passkey not set yet" }
        let teamName = NodeLines.clean(s.team?.name, max: 40)
        let user = NodeLines.clean(s.identity?.user ?? s.donor?.name, max: 40)
        var parts: [String] = []
        if !teamName.isEmpty { parts.append("Team \(teamName)") }
        else if let t = s.identity?.team { parts.append("Team \(Int(t))") }
        if !user.isEmpty { parts.append(user) }
        return parts.isEmpty ? "Folding@home" : parts.joined(separator: " · ")
    }

    /// The four stat tiles: (label, value).
    static func tiles(_ s: FoldingSummary) -> [(String, String)] {
        let t = s.totals
        let points = s.team?.score ?? s.donor?.score
        let rank = s.team?.rank ?? s.donor?.rank
        return [
            ("POINTS", points.map { Fmt.compact($0) } ?? "—"),
            ("RANK", rank.map { "#\(Fmt.int($0))" } ?? "—"),
            ("WUS TODAY", Fmt.int(t?.wus_today)),
            ("PPD", t?.ppd.map { Fmt.compact($0) } ?? "—"),
        ]
    }

    /// "4 folding · 6 paused · 1 offline"
    static func counts(_ s: FoldingSummary) -> String {
        let t = s.totals
        var parts = ["\(Fmt.int(t?.folding)) folding", "\(Fmt.int(t?.paused)) paused"]
        if let o = t?.offline, o > 0 { parts.append("\(Fmt.int(o)) offline") }
        return parts.joined(separator: " · ")
    }

    /// "Night window 21:30–04:00 · 9 nodes" / "GPU busy (winrec) · mac-studio". Biggest group first, capped.
    static func whyLines(_ s: FoldingSummary, max: Int = 3) -> [String] {
        let groups = (s.why ?? []).filter { !NodeLines.clean($0.reason).isEmpty }
            .sorted { ($0.nodes?.count ?? 0) > ($1.nodes?.count ?? 0) }
        var out = groups.prefix(max).map { g -> String in
            let nodes = (g.nodes ?? []).map { NodeLines.clean($0, max: 32) }.filter { !$0.isEmpty }
            let who = nodes.count == 1 ? nodes[0] : Fmt.plural(nodes.count, "node", "nodes")
            return "\(NodeLines.clean(g.reason, max: 70)) · \(who)"
        }
        if groups.count > max { out[out.count - 1] += "  (+\(groups.count - max) more)" }
        return out
    }
}

// MARK: - Badge (map station label + dashboard machine card)

/// A small inline glyph: green atom with a progress ring while folding, a reason glyph while paused.
/// Fixed size, so the station label never changes height.
struct FoldingBadge: View {
    let f: FoldingNode?
    let u: CGFloat

    var body: some View {
        if FoldingText.showBadge(f) {
            let tint = FoldingText.color(f).color()
            let st = FoldState(f?.state)
            ZStack {
                if st == .folding {
                    Circle().stroke(tint.opacity(0.22), lineWidth: 1.4 * u)
                    Circle().trim(from: 0, to: FoldingText.progress(f) ?? 0)
                        .stroke(tint, style: StrokeStyle(lineWidth: 1.4 * u, lineCap: .round))
                        .rotationEffect(.degrees(-90))
                }
                Image(systemName: FoldingText.symbol(f))
                    .font(.system(size: (st == .folding ? 7.5 : 9.5) * u, weight: .semibold))
                    .foregroundStyle(tint.opacity(st == .folding ? 1 : 0.85))
                    .symbolEffect(.pulse, options: .repeating, isActive: st == .folding)
            }
            .frame(width: 13 * u, height: 13 * u)
            .accessibilityLabel("Folding@home: \(FoldingText.reason(f))")
            #if os(macOS)
            .help("Folding@home — \(FoldingText.line(f)): \(FoldingText.reason(f))")
            #endif
        }
    }
}

// MARK: - Dashboard card

/// The Dashboard's Folding@home strip: team points, rank, work units today, PPD, active/paused nodes, and why the
/// paused ones are paused. One line when it fits, else two — it sits between the lesson and the totals, so it must
/// stay short on a 1080p TV with three rows of machine cards. Not focusable (Apple TV focus stays on the wordmark).
struct FoldingCard: View {
    let s: FoldingSummary
    let u: CGFloat

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 14 * u) {
                title.fixedSize()
                headline.fixedSize()
                counts.fixedSize()
                stats.fixedSize()
                why.frame(minWidth: 150 * u, idealWidth: 150 * u, maxWidth: .infinity, alignment: .leading)
            }
            VStack(alignment: .leading, spacing: 5 * u) {
                HStack(spacing: 12 * u) { title.fixedSize(); headline; counts.fixedSize() }
                HStack(spacing: 12 * u) { stats.fixedSize(); why }
            }
            VStack(alignment: .leading, spacing: 4 * u) {
                HStack(spacing: 10 * u) { title.fixedSize(); counts }
                headline
                stats
                why
            }
        }
        .lineLimit(1)
        .padding(.horizontal, 14 * u)
        .padding(.vertical, 7 * u)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 11 * u, style: .continuous)
                .fill(Color.black.opacity(0.62))
                .overlay(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 2, style: .continuous)
                        .fill(FoldingText.green.color(0.75)).frame(width: 3 * u).padding(.vertical, 6 * u)
                }
                .overlay(RoundedRectangle(cornerRadius: 11 * u, style: .continuous)
                    .strokeBorder(Color.white.opacity(0.08), lineWidth: 1))
        )
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Folding@home. \(FoldingText.headline(s)). \(FoldingText.counts(s)).")
    }

    private var title: some View {
        HStack(spacing: 6 * u) {
            Image(systemName: "atom").font(.system(size: 13 * u, weight: .semibold))
                .foregroundStyle(FoldingText.green.color())
            Text("FOLDING@HOME").font(.system(size: 11 * u, weight: .semibold)).tracking(1.8 * u)
                .foregroundStyle(FoldingText.green.color(0.9))
        }
    }

    private var headline: some View {
        let configured = FoldingText.configured(s)
        return Text(FoldingText.headline(s))
            .font(.system(size: 13 * u, weight: configured ? .semibold : .regular))
            .foregroundStyle(configured ? Palette.text : Palette.warm.opacity(0.9))
            .truncationMode(.tail)
    }

    private var counts: some View {
        Text(FoldingText.counts(s)).font(.system(size: 12.5 * u, design: .monospaced)).foregroundStyle(.white.opacity(0.6))
    }

    /// "1,235k points · rank #4,211 · 3 WUs today · 41,200 PPD" — values bright, labels dim.
    private var stats: some View {
        let t = FoldingText.tiles(s)
        let labels = ["points", "rank", "WUs today", "PPD"]
        var line = Text("")
        for (i, tile) in t.enumerated() {
            if i > 0 { line = line + Text("  ·  ").foregroundStyle(.white.opacity(0.25)) }
            line = line + (labels[i] == "rank"
                ? Text("rank ").foregroundStyle(.white.opacity(0.45)) + Text(tile.1).foregroundStyle(Palette.text)
                : Text(tile.1).foregroundStyle(Palette.text) + Text(" \(labels[i])").foregroundStyle(.white.opacity(0.45)))
        }
        return line.font(.system(size: 13 * u, design: .monospaced))
    }

    private var why: some View {
        let lines = FoldingText.whyLines(s, max: 2)
        let text = lines.isEmpty ? ((s.totals?.folding ?? 0) > 0 ? "nothing paused" : "no pause reasons reported")
                                 : lines.joined(separator: "   ")
        return HStack(spacing: 6 * u) {
            if !lines.isEmpty {
                Image(systemName: "pause.fill").font(.system(size: 8 * u)).foregroundStyle(Palette.warm.opacity(0.7))
            }
            Text(text).font(.system(size: 12 * u, design: .monospaced))
                .foregroundStyle(.white.opacity(lines.isEmpty ? 0.4 : 0.7)).truncationMode(.tail)
        }
    }
}

// MARK: - Drill-down section content

/// The Folding@home rows inside NodeDetailView's section.
struct FoldingDetailRows: View {
    let f: FoldingNode

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Image(systemName: FoldingText.symbol(f)).foregroundStyle(FoldingText.color(f).color())
                Text(FoldingText.line(f)).font(.system(size: 14, weight: .semibold, design: .monospaced))
                    .foregroundStyle(FoldingText.color(f).color())
            }
            Text(FoldingText.reason(f, max: 240)).font(.system(size: 14, design: .monospaced))
                .foregroundStyle(.white.opacity(0.85)).fixedSize(horizontal: false, vertical: true)
            if let p = FoldingText.progress(f) {
                ProgressView(value: p).tint(FoldingText.green.color())
            }
            let d = FoldingText.detail(f)
            if !d.isEmpty {
                Text(d).font(.system(size: 13, design: .monospaced)).foregroundStyle(.white.opacity(0.6))
            }
            if let m = f.method, !NodeLines.clean(m).isEmpty {
                Text("install: \(NodeLines.clean(m))").font(.system(size: 12, design: .monospaced))
                    .foregroundStyle(.white.opacity(0.45))
            }
            if let b = f.blocker, !NodeLines.clean(b).isEmpty {
                Text("blocker: \(NodeLines.clean(b))").font(.system(size: 13, design: .monospaced))
                    .foregroundStyle(Palette.alert).fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}
