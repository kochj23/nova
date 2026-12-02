//
//  FoldingView.swift
//  Nova Cluster 1.7.0 (Mac + iPad + iPhone + Apple TV)
//
//  The fifth view (after Games): Folding@home full screen. A hero with the donor's (or, once a team is set, the
//  team's) points counting up, rank and work units; one animated ring per node (WU progress, PPD, ETA, project;
//  the pulsing atom while folding, the reason glyph while paused, grey when offline); and the cluster totals with
//  the biggest "why paused" groups. Data is the hub's /cluster `folding` block (Folding.swift's models and glyphs).
//  Display-only, and nothing here is focusable on tvOS. Every animation pauses with the view (`paused`).
//

import SwiftUI

// MARK: - View model (pure; tested)

/// What the hero shows.
struct FoldingHeroVM: Equatable {
    enum Kind: Equatable {
        /// No `folding` block from the hub (older hub, or not polled yet).
        case noData
        /// Donor name not configured yet.
        case identityPending
        /// Configured, but the stats API has no credit yet (the donor 404s until the first credited WU).
        case awaitingCredit
        case score
    }

    var kind: Kind
    /// "DONOR KOCHJ23" / "TEAM NOVA".
    var title: String
    var points: Double?
    var rank: Double?
    var wus: Double?
    var weekPoints: Double?

    /// The team once identity.team != 0 and the team has stats; otherwise the donor.
    static func make(_ s: FoldingSummary?) -> FoldingHeroVM {
        guard let s else { return FoldingHeroVM(kind: .noData, title: "FOLDING@HOME") }
        guard FoldingText.configured(s) else { return FoldingHeroVM(kind: .identityPending, title: "FOLDING@HOME") }
        let user = NodeLines.clean(s.identity?.user ?? s.donor?.name, max: 40)
        let teamID = Int(s.identity?.team ?? 0)
        if teamID != 0, let t = s.team, let score = t.score, score.isFinite {
            let name = NodeLines.clean(t.name, max: 40)
            return FoldingHeroVM(kind: .score, title: "TEAM \(name.isEmpty ? String(teamID) : name)".uppercased(),
                                 points: max(0, score), rank: t.rank, wus: t.wus, weekPoints: t.week_points)
        }
        let donorTitle = user.isEmpty ? "DONOR" : "DONOR \(user)".uppercased()
        if let d = s.donor, let score = d.score, score.isFinite {
            return FoldingHeroVM(kind: .score, title: donorTitle, points: max(0, score), rank: d.rank, wus: d.wus,
                                 weekPoints: d.week_points)
        }
        return FoldingHeroVM(kind: .awaitingCredit, title: teamID != 0 ? "TEAM \(teamID) · \(donorTitle)" : donorTitle)
    }

    /// The big line when there is no score to count.
    var message: String? {
        switch kind {
        case .noData: return "Waiting for Folding@home"
        case .identityPending: return "Identity pending"
        case .awaitingCredit: return "Awaiting first credit"
        case .score: return nil
        }
    }

    /// "rank #4,211 · 310 work units · +280k this week"
    var subline: String {
        switch kind {
        case .noData: return "the hub has not reported Folding@home yet"
        case .identityPending: return "donor name, team and passkey not set yet"
        case .awaitingCredit: return "points appear after the first work unit is credited"
        case .score:
            var parts: [String] = []
            if let r = rank, r > 0 { parts.append("rank #\(Fmt.int(r))") }
            if let w = wus { parts.append(Fmt.plural(Int(w.rounded()), "work unit", "work units")) }
            if let wp = weekPoints, wp > 0 { parts.append("+\(Fmt.compact(wp)) this week") }
            return parts.joined(separator: " · ")
        }
    }
}

/// Grid, ordering and totals for the board.
enum FoldingBoard {
    /// Folding first (most progress first), then paused, ready, blocked, offline, not installed; then by name.
    static func nodes(_ s: FoldingSummary?) -> [FoldingNode] {
        func rank(_ f: FoldingNode) -> Int {
            if grey(f) { return FoldState(f.state) == .notInstalled ? 5 : 4 }
            switch FoldState(f.state) {
            case .folding: return 0
            case .paused: return 1
            case .ready: return 2
            case .blocked: return 3
            case .offline: return 4
            case .notInstalled: return 5
            }
        }
        return (s?.nodes ?? []).sorted { a, b in
            let ra = rank(a), rb = rank(b)
            if ra != rb { return ra < rb }
            return name(a).localizedStandardCompare(name(b)) == .orderedAscending
        }
    }

    static func name(_ f: FoldingNode) -> String {
        let n = NodeLines.clean(f.name ?? f.node, max: 32)
        return n.isEmpty ? "node" : n
    }

    /// Offline, unreachable or not installed: drawn grey.
    static func grey(_ f: FoldingNode) -> Bool {
        let st = FoldState(f.state)
        return st == .offline || st == .notInstalled || (f.code ?? "") == "offline"
    }

    static func tint(_ f: FoldingNode) -> Palette.RGB { grey(f) ? Palette.slate : FoldingText.color(f) }

    /// "62%" while there is a WU, else the state word.
    static func percent(_ f: FoldingNode) -> String {
        guard !grey(f), let p = FoldingText.progress(f) else { return FoldState(f.state).word }
        return "\(Int((p * 100).rounded(.down)))%"
    }

    /// "106,959 PPD · ETA 2h 37m"
    static func stats(_ f: FoldingNode) -> String {
        var parts: [String] = []
        if let ppd = f.ppd, ppd > 0 { parts.append("\(Fmt.int(ppd)) PPD") }
        let eta = NodeLines.clean(f.eta, max: 24)
        if !eta.isEmpty, !grey(f) { parts.append("ETA \(eta)") }
        return parts.isEmpty ? "—" : parts.joined(separator: " · ")
    }

    /// "project 15503" while folding; the hub's reason otherwise.
    static func caption(_ f: FoldingNode) -> String {
        if FoldState(f.state) == .folding, let p = f.project, p > 0 { return "project \(Int(p))" }
        let r = FoldingText.reason(f, max: 80)
        if let p = f.project, p > 0, FoldState(f.state) == .paused { return "\(r) · p\(Int(p))" }
        return r
    }

    /// Balanced columns: as many as fit at `minCard` layout units each, then spread so rows are even.
    static func columns(count: Int, widthInU: CGFloat, minCard: CGFloat = 180) -> Int {
        guard count > 0 else { return 1 }
        let fit = max(1, min(count, Int(widthInU / minCard)))
        let rows = Int((Double(count) / Double(fit)).rounded(.up))
        return max(1, Int((Double(count) / Double(rows)).rounded(.up)))
    }

    /// The biggest "why paused" groups with their glyph (same order and text as FoldingText.whyLines).
    static func why(_ s: FoldingSummary?, max: Int = 3) -> [(symbol: String, text: String)] {
        guard let s else { return [] }
        let groups = (s.why ?? []).filter { !NodeLines.clean($0.reason).isEmpty }
            .sorted { ($0.nodes?.count ?? 0) > ($1.nodes?.count ?? 0) }
        return zip(groups, FoldingText.whyLines(s, max: max)).map { g, line in
            let code = g.code ?? ""
            return (FoldingText.symbol(FoldingNode(state: code == "offline" ? "offline" : "paused", code: code)), line)
        }
    }

    /// Ring diameter (layout units) for a card this wide: big on a TV or a Mac window, never cramped.
    static func ring(cardWidthInU w: CGFloat) -> CGFloat { min(124, max(72, w * 0.56)) }

    /// Mac: the window's own unit (1480×900 is 1.0); elsewhere DeviceLayout's.
    static func unit(_ size: CGSize) -> CGFloat {
        #if os(macOS)
        return max(0.8, min(size.width / 1480, size.height / 900))
        #else
        return DeviceLayout.unit(size)
        #endif
    }
}

/// An eased count from `from` to `to` (ease-out cubic). `value(at:)` is exact at both ends.
struct CountUp: Equatable {
    var from: Double
    var to: Double
    var start: Date
    static let duration: TimeInterval = 1.8

    func fraction(at now: Date) -> Double {
        // Date arithmetic is not exact: anything within a microsecond of the end counts as the end.
        let e = now.timeIntervalSince(start)
        let t = e >= Self.duration - 1e-6 ? 1 : min(1, max(0, e / Self.duration))
        return 1 - pow(1 - t, 3)
    }

    func value(at now: Date) -> Double {
        let f = fraction(at: now)
        return f >= 1 ? to : from + (to - from) * f
    }

    func done(at now: Date) -> Bool { fraction(at: now) >= 1 }

    /// A new count starting from wherever this one is now (a change mid-roll never jumps).
    func retarget(_ new: Double, at now: Date) -> CountUp { CountUp(from: value(at: now), to: new, start: now) }
}

// MARK: - Screen

struct FoldingScreen<Mark: View>: View {
    let summary: FoldingSummary?
    let paused: Bool
    /// iPhone: the alert strip / published ticker span the width; start below them (DeviceLayout.stripPad).
    var stripPad: CGFloat = 0
    var select: (String) -> Void = { _ in }
    @ViewBuilder let mark: (CGFloat) -> Mark

    var body: some View {
        GeometryReader { geo in
            let u = FoldingBoard.unit(geo.size)
            let nodes = FoldingBoard.nodes(summary)
            let inner = (geo.size.width - 52 * u) / u
            let cols = FoldingBoard.columns(count: nodes.count, widthInU: inner)
            let ring = FoldingBoard.ring(cardWidthInU: (inner - CGFloat(cols - 1) * 12) / CGFloat(cols))
            VStack(alignment: .leading, spacing: 16 * u) {
                HStack(alignment: .top) {
                    FoldingHero(vm: FoldingHeroVM.make(summary), u: u, paused: paused)
                    Spacer(minLength: 12 * u)
                    mark(u)
                }
                if nodes.isEmpty {
                    Spacer()
                    Text(summary == nil ? "Nova's hub has not reported Folding@home yet." : "No Folding@home nodes reported.")
                        .font(.system(size: 22 * u, weight: .light, design: .serif)).italic()
                        .foregroundStyle(Palette.text.opacity(0.6))
                        .frame(maxWidth: .infinity)
                } else {
                    Spacer(minLength: 0)
                    grid(nodes, cols: cols, ring: ring, u: u)
                        .phoneScroll(maxHeight: geo.size.height * 0.55)
                }
                Spacer(minLength: 8 * u)
                if let s = summary {
                    FoldingTotals(s: s, u: u, paused: paused, wide: geo.size.width / u >= 1000)
                }
            }
            .padding(.horizontal, 26 * u)
            .padding(.top, 14 * u + stripPad)
            .padding(.bottom, 16 * u)
        }
    }

    private func grid(_ nodes: [FoldingNode], cols: Int, ring: CGFloat, u: CGFloat) -> some View {
        let rows = stride(from: 0, to: nodes.count, by: cols).map { Array(nodes[$0..<min($0 + cols, nodes.count)]) }
        return Grid(alignment: .top, horizontalSpacing: 12 * u, verticalSpacing: 12 * u) {
            ForEach(rows.indices, id: \.self) { r in
                GridRow {
                    ForEach(rows[r], id: \.node) { f in
                        FoldingRingCard(f: f, u: u, paused: paused, ring: ring)
                            #if !os(tvOS)
                            .contentShape(Rectangle())
                            .onTapGesture { if let n = f.node { select(n) } }
                            #endif
                    }
                    ForEach(0..<(cols - rows[r].count), id: \.self) { _ in
                        Color.clear.frame(maxWidth: .infinity, maxHeight: 0)
                    }
                }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
    }
}

// MARK: - Hero

struct FoldingHero: View {
    let vm: FoldingHeroVM
    let u: CGFloat
    let paused: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 4 * u) {
            HStack(spacing: 7 * u) {
                Image(systemName: "atom").font(.system(size: 13 * u, weight: .semibold))
                    .foregroundStyle(FoldingText.green.color())
                    .symbolEffect(.pulse, options: .repeating, isActive: !paused && vm.kind == .score)
                Text("FOLDING@HOME · \(vm.title)").font(.system(size: 10 * u, weight: .semibold)).tracking(2.2 * u)
                    .foregroundStyle(FoldingText.green.color(0.85)).lineLimit(1)
            }
            if let message = vm.message {
                Text(message)
                    .font(.system(size: 34 * u, weight: .light, design: .serif)).italic()
                    .foregroundStyle(vm.kind == .awaitingCredit ? Palette.warm : Palette.text.opacity(0.75))
                    .lineLimit(1).minimumScaleFactor(0.6)
            } else {
                HStack(alignment: .lastTextBaseline, spacing: 8 * u) {
                    CountUpText(value: vm.points ?? 0, paused: paused,
                                font: .system(size: 44 * u, weight: .ultraLight), color: Palette.text)
                    Text("points").font(.system(size: 13 * u)).foregroundStyle(.white.opacity(0.45))
                }
            }
            Text(vm.subline).font(.system(size: 12 * u, design: .monospaced))
                .foregroundStyle(.white.opacity(0.5)).lineLimit(1)
        }
        .padding(.vertical, 2 * u)
        .background(
            RoundedRectangle(cornerRadius: 30 * u).fill(Palette.space.opacity(0.7))
                .padding(-14 * u).blur(radius: 14 * u)
        )
        .accessibilityElement(children: .combine)
    }
}

/// A number that counts up (eased) to its value on appear and whenever the value changes.
struct CountUpText: View {
    let value: Double
    let paused: Bool
    let font: Font
    var color: Color = Palette.text
    @State private var count: CountUp?
    @State private var rolling = false

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: paused || !rolling)) { tl in
            // Paused (hidden, or an ImageRenderer snapshot): show the settled number, never a frozen mid-roll.
            let v = (count ?? CountUp(from: value, to: value, start: .distantPast))
                .value(at: rolling && !paused ? tl.date : .distantFuture)
            Text(Fmt.int(v)).font(font.monospacedDigit()).foregroundStyle(color).lineLimit(1)
        }
        .onAppear { count = CountUp(from: 0, to: value, start: Date()); rolling = true }
        .onChange(of: value) { _, v in
            let now = Date()
            count = (count ?? CountUp(from: 0, to: v, start: now)).retarget(v, at: now); rolling = true
        }
        .task(id: count?.start) {
            guard rolling else { return }
            try? await Task.sleep(for: .seconds(CountUp.duration + 0.05))
            if !Task.isCancelled { rolling = false }
        }
        .accessibilityLabel(Fmt.int(value))
    }
}

// MARK: - Node ring

struct FoldingRingCard: View {
    let f: FoldingNode
    let u: CGFloat
    let paused: Bool
    /// Ring diameter in layout units (FoldingBoard.ring).
    var ring: CGFloat = 92
    @State private var shown = false

    private var tint: Palette.RGB { FoldingBoard.tint(f) }
    private var folding: Bool { FoldState(f.state) == .folding }
    private var grey: Bool { FoldingBoard.grey(f) }
    private var progress: Double { grey ? 0 : (FoldingText.progress(f) ?? 0) }

    var body: some View {
        let d = ring * u, lw = ring / 14 * u
        VStack(spacing: 6 * u) {
            ZStack {
                Circle().stroke(tint.color(grey ? 0.10 : 0.14), lineWidth: lw)
                Circle().trim(from: 0, to: shown ? progress : 0)
                    .stroke(AngularGradient(colors: [tint.color(0.35), tint.color()], center: .center,
                                            startAngle: .degrees(0), endAngle: .degrees(360 * max(0.01, progress))),
                            style: StrokeStyle(lineWidth: lw, lineCap: .round))
                    .rotationEffect(.degrees(-90))
                    .shadow(color: tint.color(folding ? 0.55 : 0.2), radius: 6 * u)
                    .animation(.easeOut(duration: 1.4), value: shown)
                    .animation(.easeOut(duration: 1.2), value: progress)
                if folding { FoldingElectron(tint: tint, paused: paused, radius: d / 2) }
                Image(systemName: FoldingText.symbol(f))
                    .font(.system(size: ring * (folding ? 0.32 : 0.28) * u, weight: .regular))
                    .foregroundStyle(tint.color(grey ? 0.6 : 0.95))
                    .symbolEffect(.pulse, options: .repeating, isActive: folding && !paused)
            }
            .frame(width: d, height: d)
            .padding(.top, 4 * u)
            Text(FoldingBoard.name(f)).font(.system(size: 14 * u, weight: .semibold))
                .foregroundStyle(grey ? .white.opacity(0.5) : Palette.text).lineLimit(1)
            Text(FoldingBoard.percent(f))
                .font(.system(size: 20 * u, weight: .light, design: .monospaced))
                .foregroundStyle(tint.color(grey ? 0.6 : 1)).lineLimit(1)
                .contentTransition(.numericText())
                .animation(.easeOut(duration: 0.6), value: FoldingBoard.percent(f))
            Text(FoldingBoard.stats(f)).font(.system(size: 11.5 * u, design: .monospaced))
                .foregroundStyle(.white.opacity(0.62)).lineLimit(1).minimumScaleFactor(0.8)
            Text(FoldingBoard.caption(f)).font(.system(size: 11 * u, design: .monospaced))
                .foregroundStyle(.white.opacity(0.42)).lineLimit(1).truncationMode(.tail)
        }
        .padding(.horizontal, 10 * u)
        .padding(.vertical, 10 * u)
        .frame(maxWidth: .infinity)
        .background(
            RoundedRectangle(cornerRadius: 14 * u, style: .continuous).fill(Color.black.opacity(0.5))
                .overlay(RoundedRectangle(cornerRadius: 14 * u, style: .continuous)
                    .strokeBorder(tint.color(folding ? 0.28 : 0.08), lineWidth: 1))
        )
        .opacity(grey ? 0.6 : 1)
        .onAppear { shown = true }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(FoldingBoard.name(f)): \(FoldingText.line(f)). \(FoldingText.reason(f))")
        #if os(macOS)
        .help("\(FoldingBoard.name(f)) — \(FoldingText.line(f)): \(FoldingText.reason(f))")
        #endif
    }
}

/// The folding node's "electron": a soft dot orbiting the ring, with a short fading tail.
struct FoldingElectron: View {
    let tint: Palette.RGB
    let paused: Bool
    let radius: CGFloat

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: paused)) { tl in
            Canvas { ctx, size in
                let c = CGPoint(x: size.width / 2, y: size.height / 2)
                let t = tl.date.timeIntervalSinceReferenceDate
                let head = (t / 3.2).truncatingRemainder(dividingBy: 1) * 2 * .pi - .pi / 2
                for k in 0..<8 {
                    let a = head - Double(k) * 0.07
                    let p = CGPoint(x: c.x + radius * CGFloat(cos(a)), y: c.y + radius * CGFloat(sin(a)))
                    let r = radius * (k == 0 ? 0.075 : 0.05 * (1 - Double(k) / 9))
                    ctx.fill(Path(ellipseIn: CGRect(x: p.x - r, y: p.y - r, width: r * 2, height: r * 2)),
                             with: .color(tint.mixed(toWhite: 0.45).color(k == 0 ? 0.95 : 0.45 * (1 - Double(k) / 8))))
                }
            }
        }
        .allowsHitTesting(false)
    }
}

// MARK: - Totals

struct FoldingTotals: View {
    let s: FoldingSummary
    let u: CGFloat
    let paused: Bool
    let wide: Bool

    var body: some View {
        Group {
            if wide {
                HStack(alignment: .top, spacing: 28 * u) { ppd; counts; wus; why.frame(maxWidth: .infinity, alignment: .leading) }
            } else {
                VStack(alignment: .leading, spacing: 10 * u) {
                    HStack(alignment: .top, spacing: 22 * u) { ppd; wus }
                    counts
                    why
                }
            }
        }
        .padding(.horizontal, 16 * u)
        .padding(.vertical, 12 * u)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 12 * u, style: .continuous).fill(Color.black.opacity(0.62))
                .overlay(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 2, style: .continuous)
                        .fill(FoldingText.green.color(0.75)).frame(width: 3 * u).padding(.vertical, 8 * u)
                }
                .overlay(RoundedRectangle(cornerRadius: 12 * u, style: .continuous)
                    .strokeBorder(Color.white.opacity(0.08), lineWidth: 1))
        )
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Folding@home totals. \(FoldingText.counts(s)).")
    }

    private func label(_ t: String) -> some View {
        Text(t).font(.system(size: 9.5 * u, weight: .semibold)).tracking(2 * u).foregroundStyle(Palette.warm.opacity(0.7))
    }

    private var ppd: some View {
        VStack(alignment: .leading, spacing: 2 * u) {
            label("CLUSTER PPD")
            CountUpText(value: s.totals?.ppd ?? 0, paused: paused,
                        font: .system(size: 30 * u, weight: .ultraLight), color: FoldingText.green.color())
        }
        .fixedSize()
    }

    private var wus: some View {
        VStack(alignment: .leading, spacing: 2 * u) {
            label("WUS TODAY")
            Text(Fmt.int(s.totals?.wus_today)).font(.system(size: 30 * u, weight: .ultraLight).monospacedDigit())
                .foregroundStyle(Palette.text).contentTransition(.numericText())
        }
        .fixedSize()
    }

    private var counts: some View {
        let t = s.totals
        return VStack(alignment: .leading, spacing: 5 * u) {
            label("NODES")
            HStack(spacing: 14 * u) {
                chip("atom", FoldingText.green, t?.folding, "folding")
                chip("pause.circle.fill", Palette.amber, t?.paused, "paused")
                chip("wifi.exclamationmark", Palette.slate, t?.offline, "offline")
            }
        }
        .fixedSize()
    }

    private func chip(_ symbol: String, _ tint: Palette.RGB, _ n: Double?, _ word: String) -> some View {
        HStack(spacing: 5 * u) {
            Image(systemName: symbol).font(.system(size: 13 * u, weight: .semibold)).foregroundStyle(tint.color())
            Text(Fmt.int(n)).font(.system(size: 20 * u, weight: .light, design: .monospaced))
                .foregroundStyle(Palette.text).contentTransition(.numericText())
            Text(word).font(.system(size: 11 * u)).foregroundStyle(.white.opacity(0.5))
        }
    }

    private var why: some View {
        let groups = FoldingBoard.why(s, max: 3)
        return VStack(alignment: .leading, spacing: 4 * u) {
            label("WHY PAUSED")
            if groups.isEmpty {
                Text((s.totals?.folding ?? 0) > 0 ? "nothing paused" : "no pause reasons reported")
                    .font(.system(size: 12 * u, design: .monospaced)).foregroundStyle(.white.opacity(0.4))
            }
            ForEach(groups.indices, id: \.self) { i in
                HStack(spacing: 7 * u) {
                    Image(systemName: groups[i].symbol).font(.system(size: 11 * u))
                        .foregroundStyle(Palette.warm.opacity(0.8)).frame(width: 16 * u)
                    Text(groups[i].text).font(.system(size: 12 * u, design: .monospaced))
                        .foregroundStyle(.white.opacity(0.72)).lineLimit(1).truncationMode(.tail)
                }
            }
        }
    }
}
