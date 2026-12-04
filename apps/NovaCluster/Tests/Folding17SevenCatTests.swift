//
//  Folding17SevenCatTests.swift
//  Nova Cluster 1.7.0: the full-screen Folding@home view in the house's 7 categories (Security, Performance, Retry,
//  Unit, Integration, Functional, Frame), as extensions of the category classes in NodeLinesTests.swift.
//  FoldingHeroVM (score / awaiting first credit / identity pending / no data), FoldingBoard, CountUp, the
//  novacluster://view?mode=folding deep link, and the screen's parts fitting a 1080p TV and a Mac window.
//

import AppKit
import SwiftUI
import XCTest

enum Fixture17 {
    /// The live shape on 2026-12-01: identity configured, team 0, and no stats yet (the donor 404s).
    static func awaiting() -> FoldingSummary {
        var body = Fixture16.folding()
        body["identity"] = ["configured": true, "user": "kochj23", "team": 0]
        body["team"] = NSNull()
        body["donor"] = NSNull()
        return Fixture16.snapshot(folding: body).folding!
    }

    static func donorOnly() -> FoldingSummary {
        var body = Fixture16.folding()
        body["identity"] = ["configured": true, "user": "kochj23", "team": 0]
        body["team"] = NSNull()
        body["donor"] = ["name": "kochj23", "score": 48_210, "rank": 1_234_567, "wus": 7, "week_points": 48_210]
        return Fixture16.snapshot(folding: body).folding!
    }

    static func eleven() -> FoldingSummary {
        var s = Fixture16.summary()
        s.nodes = (0..<11).map { i in
            switch i % 4 {
            case 0: return FoldingNode(node: "n\(i)", name: "nova-core\(i)", state: "folding", progress: 0.1 * Double(i % 9),
                                       ppd: 106_959, project: 15503, eta: "2h 37m")
            case 1: return FoldingNode(node: "n\(i)", name: "nova-core\(i)", state: "paused", code: "llm",
                                       reason: "Nova's LLM is generating", progress: 0.087, project: 15503)
            case 2: return FoldingNode(node: "n\(i)", name: "nova-core\(i)", state: "paused", code: "night", reason: "Night window")
            default: return FoldingNode(node: "n\(i)", name: "nova-core\(i)", state: "blocked", code: "offline", reason: "node unreachable")
            }
        }
        return s
    }

    @MainActor
    static func fit<V: View>(_ v: V, width: CGFloat) -> CGSize {
        NSHostingView(rootView: v.frame(width: width).environment(\.colorScheme, .dark)).fittingSize
    }

    @MainActor
    static func shot(_ name: String, _ s: FoldingSummary?, size: CGSize) {
        guard let dir = ProcessInfo.processInfo.environment["NOVA_SHOTS_DIR"] else { return }
        let content = ZStack {
            Palette.space
            FoldingScreen(summary: s, paused: true) { u in
                Text("NOVA").font(.system(size: 26 * u, weight: .ultraLight)).tracking(8 * u).foregroundStyle(Palette.text)
            }
        }
        .frame(width: size.width, height: size.height).environment(\.colorScheme, .dark)
        let r = ImageRenderer(content: content)
        r.scale = 1
        guard let img = r.nsImage, let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
              let png = rep.representation(using: .png, properties: [:]) else { return }
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        try? png.write(to: URL(fileURLWithPath: dir).appendingPathComponent("\(name).png"))
    }
}

// MARK: - Security

extension SecurityTests {
    func testFolding17HubTextIsCleanedOnTheBoard() {
        var s = Fixture17.donorOnly()
        s.identity?.user = "evil\u{202E}\nname"
        s.nodes = [FoldingNode(node: "x", name: "bad\u{0}\nname\u{2066}", state: "paused", code: "night",
                               reason: "r\u{202E}\n" + String(repeating: "y", count: 400), eta: "1h\n\u{202E}")]
        let hero = FoldingHeroVM.make(s)
        XCTAssertFalse(hero.title.contains("\n")); XCTAssertFalse(hero.title.contains("\u{202E}"))
        let f = s.nodes![0]
        for t in [FoldingBoard.name(f), FoldingBoard.caption(f), FoldingBoard.stats(f)] + FoldingBoard.why(s).map(\.text) {
            XCTAssertFalse(t.contains("\n"), t); XCTAssertFalse(t.contains("\u{202E}"), t); XCTAssertFalse(t.contains("\u{0}"), t)
            XCTAssertLessThan(t.count, 140)
        }
    }

    func testFolding17DeepLinkOnlyAcceptsKnownModes() {
        let d = UserDefaults.standard, before = d.string(forKey: ViewMode.key)
        defer { d.set(before, forKey: ViewMode.key) }
        d.set("map", forKey: ViewMode.key)
        for bad in ["novacluster://view?mode=Folding%0A", "novacluster://view?mode=folding;rm", "https://view?mode=folding",
                    "novacluster://kiosk?mode=folding"] {
            XCTAssertFalse(ClusterConfig.applyView(url: URL(string: bad)!), bad)
        }
        XCTAssertEqual(d.string(forKey: ViewMode.key), "map")
    }
}

// MARK: - Performance

extension PerformanceTests {
    func testFolding17BoardHelpersStayFast() {
        let s = Fixture17.eleven()
        let start = Date()
        var n = 0
        for _ in 0..<2000 {
            n += FoldingBoard.nodes(s).count + FoldingBoard.why(s).count + FoldingHeroVM.make(s).subline.count
            n += FoldingBoard.columns(count: 11, widthInU: 1458)
        }
        XCTAssertGreaterThan(n, 0)
        XCTAssertLessThan(Date().timeIntervalSince(start), 3.0)
    }
}

// MARK: - Retry (older / partial / malformed hubs)

extension RetryTests {
    func testFolding17NoBlockAndMalformedStats() {
        XCTAssertEqual(FoldingHeroVM.make(nil).kind, .noData)
        XCTAssertEqual(FoldingHeroVM.make(nil).message, "Waiting for Folding@home")
        XCTAssertTrue(FoldingBoard.nodes(nil).isEmpty)
        XCTAssertTrue(FoldingBoard.why(nil).isEmpty)
        // A non-numeric score is dropped by the lenient decoder: still "awaiting", never a bogus 0.
        var body = Fixture16.folding()
        body["identity"] = ["configured": true, "user": "kochj23", "team": 0]
        body["team"] = NSNull()
        body["donor"] = ["name": "kochj23", "score": "lots"]
        let s = Fixture16.snapshot(folding: body).folding
        XCTAssertEqual(FoldingHeroVM.make(s).kind, .awaitingCredit)
    }

    func testFolding17TeamSetButNoTeamStatsFallsBackToDonor() {
        var s = Fixture17.donorOnly()
        s.identity?.team = 1066
        let hero = FoldingHeroVM.make(s)
        XCTAssertEqual(hero.kind, .score)
        XCTAssertEqual(hero.title, "DONOR KOCHJ23")
        XCTAssertEqual(hero.points, 48_210)
    }
}

// MARK: - Unit

extension UnitTests {
    func testFolding17HeroViewModel() {
        let team = FoldingHeroVM.make(Fixture16.summary())
        XCTAssertEqual(team.kind, .score)
        XCTAssertEqual(team.title, "TEAM NOVA", "team != 0 with stats: the team's score")
        XCTAssertEqual(team.points, 1_234_567)
        XCTAssertEqual(team.subline, "rank #4,211 · 310 work units · +280.0k this week")
        XCTAssertNil(team.message)

        let donor = FoldingHeroVM.make(Fixture17.donorOnly())
        XCTAssertEqual(donor.title, "DONOR KOCHJ23", "team 0: the donor")
        XCTAssertEqual(donor.wus, 7)

        XCTAssertEqual(FoldingHeroVM.make(Fixture16.summary(configured: false)).kind, .identityPending)
    }

    func testFolding17CountUpEasesAndRetargets() {
        let t0 = Date(timeIntervalSince1970: 1000)
        let c = CountUp(from: 0, to: 1000, start: t0)
        XCTAssertEqual(c.value(at: t0), 0)
        XCTAssertEqual(c.value(at: t0.addingTimeInterval(-5)), 0, "before start = from")
        XCTAssertEqual(c.value(at: t0.addingTimeInterval(CountUp.duration)), 1000, "exact at the end")
        XCTAssertEqual(c.value(at: .distantFuture), 1000)
        let mid = c.value(at: t0.addingTimeInterval(CountUp.duration / 2))
        XCTAssertGreaterThan(mid, 500, "ease-out: more than half way at half time")
        XCTAssertLessThan(mid, 1000)
        var last = -1.0
        for i in 0...20 {
            let v = c.value(at: t0.addingTimeInterval(CountUp.duration * Double(i) / 20))
            XCTAssertGreaterThanOrEqual(v, last); last = v
        }
        let r = c.retarget(2000, at: t0.addingTimeInterval(CountUp.duration / 2))
        XCTAssertEqual(r.from, mid, accuracy: 0.001, "a change mid-roll starts where the number is")
        XCTAssertEqual(r.to, 2000)
        XCTAssertFalse(r.done(at: r.start)); XCTAssertTrue(r.done(at: r.start.addingTimeInterval(CountUp.duration)))
    }

    func testFolding17BoardOrderingGlyphsAndColumns() {
        let s = Fixture16.summary()
        let order = FoldingBoard.nodes(s).map { $0.name ?? "" }
        XCTAssertEqual(order.first, "nova-core3", "folding first")
        XCTAssertEqual(order.suffix(2), ["nova-core9", "nova-core5"], "offline, then not installed, last")
        let off = FoldingNode(state: "blocked", code: "offline", reason: "node unreachable")
        XCTAssertTrue(FoldingBoard.grey(off))
        XCTAssertEqual(FoldingBoard.tint(off), Palette.slate, "offline = grey")
        XCTAssertEqual(FoldingBoard.tint(FoldingNode(state: "folding")), FoldingText.green)
        XCTAssertEqual(FoldingBoard.percent(FoldingNode(state: "folding", progress: 0.629)), "62%")
        XCTAssertEqual(FoldingBoard.percent(FoldingNode(state: "offline", progress: 0.5)), "Offline")
        XCTAssertEqual(FoldingBoard.stats(FoldingNode(state: "folding", ppd: 106_959, eta: "2h 37m")), "106,959 PPD · ETA 2h 37m")
        XCTAssertEqual(FoldingBoard.caption(FoldingNode(state: "folding", project: 15503)), "project 15503")
        XCTAssertEqual(FoldingBoard.why(s).map(\.symbol), ["moon.zzz.fill", "video.fill", "person.fill"])
        XCTAssertEqual(FoldingBoard.columns(count: 11, widthInU: 1458), 6, "TV: two even rows")
        XCTAssertEqual(FoldingBoard.columns(count: 11, widthInU: 600), 3)
        XCTAssertEqual(FoldingBoard.columns(count: 2, widthInU: 1458), 2)
        XCTAssertEqual(FoldingBoard.columns(count: 0, widthInU: 1458), 1)
        XCTAssertEqual(FoldingBoard.ring(cardWidthInU: 225), 124, "TV / Mac: the big ring")
        XCTAssertEqual(FoldingBoard.ring(cardWidthInU: 100), 72, "never smaller than 72")
    }
}

// MARK: - Integration

extension IntegrationTests {
    @MainActor
    func testFolding17PolledSnapshotFeedsTheBoard() async {
        StubProtocol.requests = []
        StubProtocol.responses = [(200, Fixture16.clusterJSON())]
        let (m, _, suite) = makeModel(token: "t")
        defer { UserDefaults().removePersistentDomain(forName: suite) }
        await m.pollOnce()
        let s = m.snapshot?.folding
        XCTAssertEqual(FoldingHeroVM.make(s).kind, .score)
        XCTAssertEqual(FoldingBoard.nodes(s).count, 7)
        XCTAssertEqual(FoldingBoard.why(s).count, 3)
    }

    func testFolding17DeepLinkSelectsTheView() {
        let d = UserDefaults.standard, before = d.string(forKey: ViewMode.key)
        defer { d.set(before, forKey: ViewMode.key) }
        XCTAssertTrue(ClusterConfig.applyView(url: URL(string: "novacluster://view?mode=folding")!))
        XCTAssertEqual(ViewMode(stored: d.string(forKey: ViewMode.key)), .folding)
        XCTAssertEqual(ViewMode.folding.subtitle, "· FOLDING")
        XCTAssertEqual(ViewMode.games.next, .folding, "after Games in the wordmark cycle")
        XCTAssertEqual(ViewMode.folding.next, .orders, "1.8.0: Orders follows Folding@home")
        XCTAssertEqual(ViewMode.orders.previous, .folding, "Siri Remote left steps back")
        XCTAssertEqual(ViewMode.allCases.map(\.previous.next), ViewMode.allCases)
    }
}

// MARK: - Functional

extension FunctionalTests {
    func testFolding17AwaitingFirstCreditIsNotZero() {
        let hero = FoldingHeroVM.make(Fixture17.awaiting())
        XCTAssertEqual(hero.kind, .awaitingCredit)
        XCTAssertEqual(hero.message, "Awaiting first credit")
        XCTAssertNil(hero.points, "never a 0 before the first credit")
        XCTAssertEqual(hero.title, "DONOR KOCHJ23")
        XCTAssertFalse(hero.subline.contains("0"))
        // The rest of the board still works while awaiting.
        XCTAssertEqual(FoldingBoard.nodes(Fixture17.awaiting()).count, 7)
    }

    func testFolding17KioskReachesFolding() {
        let k = KioskPolicy(enabled: true, interval: 10)
        var mode = ViewMode.map, last = Date(timeIntervalSince1970: 0)
        for s in stride(from: 1.0, through: 40.0, by: 1.0) {
            let now = Date(timeIntervalSince1970: s)
            if k.shouldAdvance(now: now, lastSwitch: last, lastTouch: nil) { mode = mode.next; last = now }
        }
        XCTAssertEqual(mode, .folding)
    }
}

// MARK: - Frame

extension FrameTests {
    /// Hero + two rows of rings + totals fit a 1080p TV (u = 1080/820) and a 1440×900 Mac window.
    @MainActor
    func testFolding17ScreenFitsTVAndMac() {
        let s = Fixture17.eleven()
        for (size, u) in [(CGSize(width: 1920, height: 1080), CGFloat(1080.0 / 820.0)),
                          (CGSize(width: 1440, height: 900), CGFloat(max(0.8, min(1440.0 / 1480, 1.0))))] {
            let inner = size.width - 52 * u
            let cols = FoldingBoard.columns(count: 11, widthInU: inner / u)
            let rows = CGFloat((11 + cols - 1) / cols)
            let cardW = (inner - CGFloat(cols - 1) * 12 * u) / CGFloat(cols)
            var cardH: CGFloat = 0
            for f in s.nodes! {
                let c = Fixture17.fit(FoldingRingCard(f: f, u: u, paused: true, ring: FoldingBoard.ring(cardWidthInU: cardW / u)),
                                      width: cardW)
                XCTAssertLessThanOrEqual(c.width, cardW.rounded(.up) + 0.5)
                cardH = max(cardH, c.height)
            }
            let hero = Fixture17.fit(FoldingHero(vm: FoldingHeroVM.make(s), u: u, paused: true), width: inner * 0.5).height
            let totals = Fixture17.fit(FoldingTotals(s: s, u: u, paused: true, wide: true), width: inner).height
            let total = 14 * u + hero + 16 * u + rows * cardH + (rows - 1) * 12 * u + 16 * u + 8 * u + totals + 16 * u
            XCTAssertLessThanOrEqual(total, size.height, "\(size): \(total) pt tall")
        }
    }

    @MainActor
    func testFolding17RingCardHeightIsStateIndependent() {
        var heights = Set<CGFloat>()
        for f in Fixture17.eleven().nodes! + [FoldingNode(name: String(repeating: "long", count: 40), state: "paused",
                                                           reason: String(repeating: "why ", count: 80))] {
            heights.insert(Fixture17.fit(FoldingRingCard(f: f, u: 1, paused: true), width: 220).height.rounded())
        }
        XCTAssertEqual(heights.count, 1, "rings line up across a row: \(heights)")
    }

    @MainActor
    func testFolding17Screenshots() {
        Fixture17.shot("folding-view-tv", Fixture17.eleven(), size: CGSize(width: 1920, height: 1080))
        Fixture17.shot("folding-view-awaiting", Fixture17.awaiting(), size: CGSize(width: 1440, height: 900))
    }
}
