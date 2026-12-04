//
//  OrdersView.swift
//  Nova Cluster 1.8.0 (Mac + iPad + iPhone + Apple TV)
//
//  The sixth view, Orders (`NOVA · ORDERS`, 2026-12-03). Jordan wanted "a dashboard that just shows what you are
//  telling them to do": the office-2 Claude is the hub that hands work to the other Claude Code instances and to
//  Nova's LLMs. Three columns of the last 24 hours, from the hub's /cluster `orders` block:
//    · Orders — every ask to a headless responder, note to a live session, note to Nova; who sent it, where it went,
//      whether it was signed, and its state (waiting → working → answered, or delivered) with the reply's first line.
//    · Lanes — claude_queue work Claude sessions opened (in progress, or touched today), plus the queued backlog.
//    · Delegations — nova_delegate.py handing jr/sr/code work to Nova's LLMs: model@node, ok/escalated, tok/s.
//  Display-only and nothing is focusable on tvOS. Every field is optional and decoding NEVER throws: a malformed
//  block hides the view's data instead of breaking /cluster. Hub text is data (NodeLines.clean).
//

import SwiftUI

private extension KeyedDecodingContainer {
    func lenient<T: Decodable>(_ t: T.Type, _ k: Key) -> T? { (try? decodeIfPresent(t, forKey: k)) ?? nil }
}

// MARK: - Payload

struct OrdersSummary: Codable, Equatable {
    struct Today: Codable, Equatable {
        var orders, answered, lanes_working, lanes_done, backlog, delegations, escalated, tokens: Double?
    }
    struct Order: Codable, Equatable {
        var id: Double?
        var ts: String?
        /// ask | note | nova
        var kind: String?
        var from: String?
        var to: String?
        var text: String?
        var signed: Bool?
        /// waiting | working | delivered | answered
        var state: String?
        var by: String?
        var reply: String?
        var reply_from: String?
        var reply_s: Double?
    }
    struct Lane: Codable, Equatable {
        var id: Double?
        /// queued | in_progress | done | failed | …
        var status: String?
        var who: String?
        var text: String?
        var progress: String?
        var age_s: Double?
    }
    struct Delegation: Codable, Equatable {
        var ts: String?
        var tier: String?
        var model: String?
        var node: String?
        var text: String?
        /// ok | escalated | failed | unknown
        var state: String?
        var tokens: Double?
        var tok_s: Double?
        var secs: Double?
    }

    var updated: String?
    var today: Today?
    var orders: [Order]?
    var lanes: [Lane]?
    var delegations: [Delegation]?

    enum CodingKeys: String, CodingKey { case updated, today, orders, lanes, delegations }

    init(updated: String? = nil, today: Today? = nil, orders: [Order]? = nil, lanes: [Lane]? = nil,
         delegations: [Delegation]? = nil) {
        self.updated = updated; self.today = today; self.orders = orders; self.lanes = lanes; self.delegations = delegations
    }

    /// Never throws: a bad row drops that row, a bad list drops that list.
    init(from decoder: Decoder) throws {
        guard let c = try? decoder.container(keyedBy: CodingKeys.self) else { return }
        updated = c.lenient(String.self, .updated)
        today = c.lenient(Today.self, .today)
        orders = c.lenient([Lossy<Order>].self, .orders)?.compactMap(\.value)
        lanes = c.lenient([Lossy<Lane>].self, .lanes)?.compactMap(\.value)
        delegations = c.lenient([Lossy<Delegation>].self, .delegations)?.compactMap(\.value)
    }
}

/// One array element that decodes to nil instead of failing the whole array.
private struct Lossy<T: Decodable>: Decodable {
    let value: T?
    init(from decoder: Decoder) throws { value = try? T(from: decoder) }
}

// MARK: - Pure helpers (tested)

enum OrdersBoard {
    /// Rows that fit a 1080p TV / 1440×900 Mac without scrolling (phones scroll).
    static let maxOrders = 10, maxLanes = 6, maxDelegations = 6

    static func ago(_ ts: String?, now: Date) -> String {
        guard let d = Fmt.date(ts) else { return "" }
        return Fmt.ago(now.timeIntervalSince(d))
    }

    static func kindSymbol(_ k: String?) -> String {
        switch k {
        case "ask": return "terminal"
        case "note": return "envelope.fill"
        case "nova": return "sparkles"
        default: return "questionmark.circle"
        }
    }

    static func stateTint(_ s: String?) -> Palette.RGB {
        switch s {
        case "answered", "done", "ok": return Palette.teal
        case "working", "in_progress", "delivered": return Palette.blue
        case "waiting", "queued", "escalated": return Palette.amber
        case "failed", "error": return Palette.rose
        default: return Palette.slate
        }
    }

    static func stateWord(_ s: String?) -> String {
        switch s {
        case "in_progress": return "WORKING"
        case nil, "": return "?"
        default: return NodeLines.clean(s, max: 12).uppercased()
        }
    }

    static func route(_ o: OrdersSummary.Order) -> String {
        "\(NodeLines.clean(o.from, max: 24).ifEmpty("?")) → \(NodeLines.clean(o.to, max: 24).ifEmpty("?"))"
    }

    static func replyLine(_ o: OrdersSummary.Order) -> String? {
        guard let r = o.reply else { return nil }
        let who = NodeLines.clean(o.reply_from, max: 24)
        let took = o.reply_s.map { " · " + Fmt.ago($0) } ?? ""
        return "↳ \(who.isEmpty ? "reply" : who)\(took): \(NodeLines.clean(r, max: 160))"
    }

    /// "4.7k tok · 51 tok/s · 6m"
    static func delegationStats(_ d: OrdersSummary.Delegation) -> String {
        var parts: [String] = []
        if let t = d.tokens { parts.append(t >= 1000 ? (t / 1000).formatted(.number.precision(.fractionLength(1))) + "k tok" : "\(Int(t)) tok") }
        if let r = d.tok_s { parts.append("\(Int(r.rounded())) tok/s") }
        if let s = d.secs { parts.append(Fmt.ago(s)) }
        return parts.joined(separator: " · ")
    }

    static func delegationSymbol(_ s: String?) -> String {
        switch s {
        case "ok": return "checkmark.circle.fill"
        case "escalated": return "arrow.up.forward.circle.fill"
        case "failed": return "xmark.circle.fill"
        default: return "circle.dotted"
        }
    }

    /// Hero: "13 orders · 8 answered"; nil when there's nothing to say.
    static func headline(_ s: OrdersSummary?) -> String {
        guard let t = s?.today else { return "Waiting for the hub" }
        let n = Int(t.orders ?? 0)
        if n == 0 && Int(t.delegations ?? 0) == 0 && Int(t.lanes_working ?? 0) == 0 { return "Quiet — no orders today" }
        return "\(Fmt.plural(n, "order", "orders")) · \(Fmt.int(t.answered)) answered"
    }

    static func subline(_ s: OrdersSummary?) -> String {
        guard let t = s?.today else { return "" }
        let tok = t.tokens.map { $0 >= 1000 ? (($0 / 1000).formatted(.number.precision(.fractionLength(1))) + "k") : Fmt.int($0) } ?? "0"
        return "\(Fmt.int(t.lanes_working)) lane working · \(Fmt.int(t.lanes_done)) done · \(Fmt.int(t.backlog)) backlog"
            + " · \(Fmt.int(t.delegations)) to Nova's LLMs (\(Fmt.int(t.escalated)) escalated, \(tok) tok)"
    }
}

private extension String {
    func ifEmpty(_ s: String) -> String { isEmpty ? s : self }
}

// MARK: - Screen

struct OrdersScreen<Mark: View>: View {
    let summary: OrdersSummary?
    let paused: Bool
    var stripPad: CGFloat = 0
    @ViewBuilder let mark: (CGFloat) -> Mark

    var body: some View {
        GeometryReader { geo in
            let u = FoldingBoard.unit(geo.size)
            let wide = geo.size.width / u >= 1000 && geo.size.width > geo.size.height
            let now = Date()
            VStack(alignment: .leading, spacing: 14 * u) {
                HStack(alignment: .top) {
                    OrdersHero(summary: summary, u: u, paused: paused)
                    Spacer(minLength: 12 * u)
                    mark(u)
                }
                if wide {
                    HStack(alignment: .top, spacing: 16 * u) {
                        ordersPanel(u: u, now: now).fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                        VStack(spacing: 14 * u) {
                            lanesPanel(u: u, now: now)
                            delegationsPanel(u: u, now: now)
                        }
                        .fixedSize(horizontal: false, vertical: true)
                        .frame(width: geo.size.width * 0.40, alignment: .top)
                        .frame(maxHeight: .infinity, alignment: .top)
                    }
                } else {
                    VStack(spacing: 14 * u) {
                        ordersPanel(u: u, now: now)
                        lanesPanel(u: u, now: now)
                        delegationsPanel(u: u, now: now)
                    }
                    .phoneScroll(maxHeight: geo.size.height * 0.8)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 26 * u)
            .padding(.top, 14 * u + stripPad)
            .padding(.bottom, 16 * u)
        }
    }

    private func ordersPanel(u: CGFloat, now: Date) -> some View {
        let rows = Array((summary?.orders ?? []).prefix(OrdersBoard.maxOrders))
        return OrdersPanel(title: "ORDERS", tint: Palette.amber, u: u, empty: rows.isEmpty ? "No orders in the last 24 hours" : nil) {
            ForEach(rows.indices, id: \.self) { i in OrderRow(o: rows[i], u: u, now: now) }
        }
    }

    private func lanesPanel(u: CGFloat, now: Date) -> some View {
        let rows = Array((summary?.lanes ?? []).prefix(OrdersBoard.maxLanes))
        return OrdersPanel(title: "LANES", tint: Palette.blue, u: u, empty: rows.isEmpty ? "No lanes today" : nil) {
            ForEach(rows.indices, id: \.self) { i in LaneRow(l: rows[i], u: u) }
        }
    }

    private func delegationsPanel(u: CGFloat, now: Date) -> some View {
        let rows = Array((summary?.delegations ?? []).prefix(OrdersBoard.maxDelegations))
        return OrdersPanel(title: "TO NOVA'S LLMS", tint: Palette.violet, u: u,
                           empty: rows.isEmpty ? "Nothing delegated today" : nil) {
            ForEach(rows.indices, id: \.self) { i in DelegationRow(d: rows[i], u: u, now: now) }
        }
    }
}

struct OrdersHero: View {
    let summary: OrdersSummary?
    let u: CGFloat
    let paused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 4 * u) {
            HStack(spacing: 7 * u) {
                Image(systemName: "point.3.connected.trianglepath.dotted").font(.system(size: 13 * u, weight: .semibold))
                    .foregroundStyle(Palette.amber.color())
                    .symbolEffect(.pulse, options: .repeating, isActive: !paused && (summary?.today?.lanes_working ?? 0) > 0)
                Text("CLAUDE HUB · ORDERS · LAST 24 H").font(.system(size: 10 * u, weight: .semibold)).tracking(2.2 * u)
                    .foregroundStyle(Palette.amber.color(0.85)).lineLimit(1)
            }
            Text(OrdersBoard.headline(summary))
                .font(.system(size: 34 * u, weight: .light, design: .serif)).italic()
                .foregroundStyle(Palette.text).lineLimit(1).minimumScaleFactor(0.6)
            Text(OrdersBoard.subline(summary)).font(.system(size: 12 * u, design: .monospaced))
                .foregroundStyle(.white.opacity(0.5)).lineLimit(1).minimumScaleFactor(0.7)
        }
        .accessibilityElement(children: .combine)
    }
}

struct OrdersPanel<Content: View>: View {
    let title: String
    let tint: Palette.RGB
    let u: CGFloat
    var empty: String?
    @ViewBuilder let content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: 9 * u) {
            Text(title).font(.system(size: 9.5 * u, weight: .semibold)).tracking(2 * u).foregroundStyle(tint.color(0.8))
            if let empty {
                Text(empty).font(.system(size: 12 * u, design: .monospaced)).foregroundStyle(.white.opacity(0.4))
            }
            content()
        }
        .padding(.horizontal, 14 * u)
        .padding(.vertical, 11 * u)
        .frame(maxWidth: .infinity, alignment: .topLeading)
        .background(
            RoundedRectangle(cornerRadius: 12 * u, style: .continuous).fill(Color.black.opacity(0.62))
                .overlay(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 2, style: .continuous).fill(tint.color(0.75))
                        .frame(width: 3 * u).padding(.vertical, 8 * u)
                }
                .overlay(RoundedRectangle(cornerRadius: 12 * u, style: .continuous)
                    .strokeBorder(Color.white.opacity(0.08), lineWidth: 1))
        )
    }
}

struct StateChip: View {
    let state: String?
    let u: CGFloat

    var body: some View {
        let tint = OrdersBoard.stateTint(state)
        Text(OrdersBoard.stateWord(state)).font(.system(size: 8.5 * u, weight: .bold)).tracking(1.2 * u)
            .foregroundStyle(tint.color())
            .padding(.horizontal, 6 * u).padding(.vertical, 2 * u)
            .background(Capsule().fill(tint.color(0.14)))
            .overlay(Capsule().strokeBorder(tint.color(0.35), lineWidth: 1))
            .fixedSize()
    }
}

struct OrderRow: View {
    let o: OrdersSummary.Order
    let u: CGFloat
    let now: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 3 * u) {
            HStack(spacing: 7 * u) {
                Image(systemName: OrdersBoard.kindSymbol(o.kind)).font(.system(size: 11 * u, weight: .semibold))
                    .foregroundStyle(OrdersBoard.stateTint(o.state).color()).frame(width: 15 * u)
                Text(OrdersBoard.route(o)).font(.system(size: 12 * u, weight: .medium, design: .monospaced))
                    .foregroundStyle(Palette.text.opacity(0.9)).lineLimit(1)
                Image(systemName: o.signed == true ? "lock.fill" : "lock.open.fill").font(.system(size: 9 * u))
                    .foregroundStyle(o.signed == true ? Palette.teal.color(0.7) : Palette.rose.color(0.9))
                    .accessibilityLabel(o.signed == true ? "signed" : "unsigned")
                Spacer(minLength: 4 * u)
                StateChip(state: o.state, u: u)
                Text(OrdersBoard.ago(o.ts, now: now)).font(.system(size: 10 * u, design: .monospaced))
                    .foregroundStyle(.white.opacity(0.4)).frame(minWidth: 26 * u, alignment: .trailing)
            }
            Text(NodeLines.clean(o.text, max: 200)).font(.system(size: 12.5 * u))
                .foregroundStyle(Palette.text.opacity(0.78)).lineLimit(2).padding(.leading, 22 * u)
            if let r = OrdersBoard.replyLine(o) {
                Text(r).font(.system(size: 11 * u, design: .monospaced)).foregroundStyle(Palette.terminal.opacity(0.7))
                    .lineLimit(1).truncationMode(.tail).padding(.leading, 22 * u)
            }
        }
        .accessibilityElement(children: .combine)
    }
}

struct LaneRow: View {
    let l: OrdersSummary.Lane
    let u: CGFloat

    var body: some View {
        VStack(alignment: .leading, spacing: 2 * u) {
            HStack(spacing: 7 * u) {
                Circle().fill(OrdersBoard.stateTint(l.status).color()).frame(width: 7 * u, height: 7 * u)
                Text(verbatim: "#\(Int(l.id ?? 0))\(l.who.map { " · " + NodeLines.clean($0, max: 20) } ?? "")")
                    .font(.system(size: 11 * u, weight: .medium, design: .monospaced)).foregroundStyle(Palette.text.opacity(0.85))
                Spacer(minLength: 4 * u)
                StateChip(state: l.status, u: u)
                Text(Fmt.ago(l.age_s ?? 0)).font(.system(size: 10 * u, design: .monospaced)).foregroundStyle(.white.opacity(0.4))
            }
            Text(NodeLines.clean(l.text, max: 160)).font(.system(size: 11.5 * u)).foregroundStyle(Palette.text.opacity(0.72))
                .lineLimit(1).padding(.leading, 14 * u)
        }
        .accessibilityElement(children: .combine)
    }
}

struct DelegationRow: View {
    let d: OrdersSummary.Delegation
    let u: CGFloat
    let now: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 2 * u) {
            HStack(spacing: 7 * u) {
                Image(systemName: OrdersBoard.delegationSymbol(d.state)).font(.system(size: 11 * u))
                    .foregroundStyle(OrdersBoard.stateTint(d.state).color())
                Text((d.tier ?? "?").uppercased()).font(.system(size: 8.5 * u, weight: .bold)).tracking(1 * u)
                    .foregroundStyle(Palette.violet.color())
                Text("\(NodeLines.clean(d.model, max: 24))@\(NodeLines.clean(d.node, max: 20))")
                    .font(.system(size: 11 * u, design: .monospaced)).foregroundStyle(Palette.text.opacity(0.85)).lineLimit(1)
                Spacer(minLength: 4 * u)
                Text(OrdersBoard.ago(d.ts, now: now)).font(.system(size: 10 * u, design: .monospaced))
                    .foregroundStyle(.white.opacity(0.4))
            }
            Text(NodeLines.clean(d.text, max: 140)).font(.system(size: 11.5 * u)).foregroundStyle(Palette.text.opacity(0.72))
                .lineLimit(1).padding(.leading, 18 * u)
            Text(OrdersBoard.delegationStats(d)).font(.system(size: 10 * u, design: .monospaced))
                .foregroundStyle(.white.opacity(0.45)).padding(.leading, 18 * u)
        }
        .accessibilityElement(children: .combine)
    }
}
