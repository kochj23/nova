//
//  Folding16SevenCatTests.swift
//  Nova Cluster 1.6.0: Folding@home in the house's 7 categories (Security, Performance, Retry, Unit,
//  Integration, Functional, Frame), as extensions of the category classes in NodeLinesTests.swift.
//  The hub's `folding` block on /cluster (decoded old, new and malformed), FoldingText, and the dashboard card +
//  map badge rendered at Mac, TV, iPad and iPhone widths.
//

import AppKit
import SwiftUI
import XCTest

enum Fixture16 {
    static func node(_ hub: String, _ name: String, _ state: String, _ code: String, _ reason: String,
                     progress: Any = NSNull(), ppd: Any = NSNull(), project: Any = NSNull()) -> [String: Any] {
        ["node": hub, "name": name, "state": state, "code": code, "reason": reason, "progress": progress, "ppd": ppd,
         "project": project, "eta": state == "folding" ? "3h 12m" : NSNull(), "cpus": 4, "gpu_util": 12.5,
         "mem_free_pct": 61.0, "method": "launchd user agent · /Volumes/Data", "blocker": NSNull(), "age_s": 42]
    }

    /// The hub's 1.6 folding block (identity configured or still pending).
    static func folding(configured: Bool = true) -> [String: Any] {
        let night = "Night window 21:30–04:00"
        let nodes: [[String: Any]] = [
            node("mac-studio", "nova-core8", "paused", "winrec", "GPU busy: winrec is recording"),
            node("nova-core3", "nova-core3", "folding", "", "folding", progress: 0.62, ppd: 41_200, project: 18213),
            node("nova-core2", "nova-core2", "paused", "night", night),
            node("nova-core7", "nova-core7", "paused", "night", night),
            node("nova-core9", "nova-core9", "offline", "offline", "SSH resets the connection"),
            node("office-2", "office-2", "paused", "user_active", "Little Mister is at the keyboard"),
            node("nova-core5", "nova-core5", "not_installed", "", "not installed"),
        ]
        return [
            "updated": "2026-12-01T16:00:00Z",
            "identity": configured ? ["configured": true, "user": "LittleMister", "team": 1066] as [String: Any]
                                   : ["configured": false, "user": NSNull(), "team": NSNull()],
            "totals": ["nodes": 11, "installed": 10, "folding": 1, "paused": 8, "offline": 1, "ppd": 41_200, "wus_today": 3],
            "team": configured ? ["name": "Nova", "id": 1066, "score": 1_234_567, "rank": 4211, "wus": 310,
                                  "day": "2026-12-01", "week_points": 280_000] as Any : NSNull(),
            "donor": configured ? ["name": "LittleMister", "score": 1_200_000, "rank": 99_000, "wus": 300,
                                   "week_points": 270_000] as Any : NSNull(),
            "why": [["code": "night", "reason": night, "nodes": ["nova-core2", "nova-core7"]],
                    ["code": "winrec", "reason": "GPU busy: winrec is recording", "nodes": ["mac-studio"]],
                    ["code": "user_active", "reason": "Little Mister is at the keyboard", "nodes": ["office-2"]]],
            "nodes": nodes,
        ]
    }

    /// Fixture11's 1.1-era /cluster plus the 1.6 block (and, optionally, per-node rows).
    static func clusterJSON(folding: Any? = nil, perNode: Bool = false) -> Data {
        var body = try! JSONSerialization.jsonObject(with: Fixture11.clusterJSON()) as! [String: Any]
        let f = folding ?? Self.folding()
        body["folding"] = f
        if perNode, var nodes = body["nodes"] as? [[String: Any]] {
            nodes[0]["folding"] = node("mac-studio", "nova-core8", "folding", "", "folding", progress: 0.3, ppd: 9000)
            body["nodes"] = nodes
        }
        return try! JSONSerialization.data(withJSONObject: body)
    }

    static func snapshot(folding: Any? = nil, perNode: Bool = false) -> ClusterSnapshot {
        try! JSONDecoder().decode(ClusterSnapshot.self, from: clusterJSON(folding: folding, perNode: perNode))
    }

    static func summary(configured: Bool = true) -> FoldingSummary { snapshot(folding: folding(configured: configured)).folding! }

    @MainActor
    static func cardSize(_ s: FoldingSummary, width: CGFloat, u: CGFloat) -> CGSize {
        let v = NSHostingView(rootView: FoldingCard(s: s, u: u).frame(width: width).environment(\.colorScheme, .dark))
        return v.fittingSize
    }

    @MainActor
    static func shot(_ name: String, _ s: FoldingSummary, width: CGFloat, u: CGFloat) {
        guard let dir = ProcessInfo.processInfo.environment["NOVA_SHOTS_DIR"] else { return }
        let content = ZStack { Palette.space; FoldingCard(s: s, u: u).padding(20) }.frame(width: width + 40)
            .environment(\.colorScheme, .dark)
        let r = ImageRenderer(content: content)
        r.scale = 2
        guard let img = r.nsImage, let tiff = img.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
              let png = rep.representation(using: .png, properties: [:]) else { return }
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        try? png.write(to: URL(fileURLWithPath: dir).appendingPathComponent("\(name).png"))
    }
}

// MARK: - Security

extension SecurityTests {
    func testFolding16HubTextIsCleanedEverywhere() {
        var f = Fixture16.summary()
        f.why = [.init(code: "night", reason: "Night\u{202E}\nwindow" + String(repeating: "x", count: 500), nodes: ["a\nb"])]
        for l in FoldingText.whyLines(f) {
            XCTAssertFalse(l.contains("\n")); XCTAssertFalse(l.contains("\u{202E}"))
            XCTAssertLessThan(l.count, 140)
        }
        let n = FoldingNode(state: "paused", reason: "evil\u{0}\u{202E}\nline", blocker: "b\u{2066}")
        XCTAssertFalse(FoldingText.reason(n).contains("\u{202E}"))
        XCTAssertFalse(FoldingText.reason(n).contains("\n"))
        f.team?.name = "Nova\u{202E}\n"
        XCTAssertFalse(FoldingText.headline(f).contains("\n"))
    }

    func testFolding16NoPasskeyFieldIsEverDecoded() throws {
        // The hub never sends a passkey; even if one appeared, the app has nowhere to keep or show it.
        var body = Fixture16.folding()
        body["identity"] = ["configured": true, "user": "u", "team": 1, "passkey": "0123456789abcdef0123456789abcdef"]
        let s = Fixture16.snapshot(folding: body)
        let again = String(data: try JSONEncoder().encode(s), encoding: .utf8)!
        XCTAssertFalse(again.contains("0123456789abcdef"))
    }
}

// MARK: - Performance

extension PerformanceTests {
    func testFolding16DecodeAndHelpersStayFast() throws {
        let data = Fixture16.clusterJSON(perNode: true)
        let start = Date()
        var n = 0
        for _ in 0..<300 {
            let s = try JSONDecoder().decode(ClusterSnapshot.self, from: data)
            n += FoldingText.whyLines(s.folding!).count + FoldingText.tiles(s.folding!).count
            for node in s.allNodes { n += FoldingText.line(FoldingText.row(for: node, in: s)).count }
        }
        XCTAssertGreaterThan(n, 0)
        XCTAssertLessThan(Date().timeIntervalSince(start), 3.0)
    }
}

// MARK: - Retry (older / partial / malformed hubs)

extension RetryTests {
    func testFolding16OlderHubHasNoFolding() {
        let s = Fixture11.snapshot()
        XCTAssertNil(s.folding)
        XCTAssertTrue(s.allNodes.allSatisfy { $0.folding == nil })
        XCTAssertNil(FoldingText.row(for: s.allNodes[0], in: s))
        XCTAssertFalse(FoldingText.showBadge(nil))
    }

    func testFolding16MalformedBlockNeverBreaksTheSnapshot() {
        for bad: Any in ["nope", 42, [1, 2], ["totals": "x", "nodes": "y", "why": [["nodes": 5]], "identity": 3],
                         ["nodes": [["state": 7, "progress": "half"]]]] {
            let data = Fixture16.clusterJSON(folding: bad)
            let s = try? JSONDecoder().decode(ClusterSnapshot.self, from: data)
            XCTAssertNotNil(s, "\(bad)")
            XCTAssertEqual(s?.allNodes.count, 3, "the cluster still shows: \(bad)")
        }
    }
}

// MARK: - Unit

extension UnitTests {
    func testFolding16StatesSymbolsAndLines() {
        XCTAssertEqual(FoldState("folding"), .folding)
        XCTAssertEqual(FoldState("weird"), .paused, "unknown = paused-grey")
        XCTAssertEqual(FoldState(nil), .paused)
        XCTAssertEqual(FoldingText.symbol(FoldingNode(state: "paused", code: "night")), "moon.zzz.fill")
        XCTAssertEqual(FoldingText.symbol(FoldingNode(state: "paused", code: "winrec")), "video.fill")
        XCTAssertEqual(FoldingText.symbol(FoldingNode(state: "paused", code: "brand-new")), "pause.circle.fill")
        XCTAssertEqual(FoldingText.symbol(FoldingNode(state: "folding")), "atom")
        XCTAssertFalse(FoldingText.showBadge(FoldingNode(state: "not_installed")))
        XCTAssertTrue(FoldingText.showBadge(FoldingNode(state: "offline")))
        let f = FoldingNode(state: "folding", progress: 0.629, ppd: 41_200, project: 18213)
        XCTAssertEqual(FoldingText.line(f), "Folding · project 18213 · 62% · 41,200 PPD")
        XCTAssertEqual(FoldingText.progress(FoldingNode(progress: 3)), 1)
        XCTAssertEqual(FoldingText.progress(FoldingNode(progress: -1)), 0)
        XCTAssertEqual(FoldingText.reason(FoldingNode(state: "paused")), "Paused", "no hub reason = the state word")
    }

    func testFolding16SummaryLines() {
        let s = Fixture16.summary()
        XCTAssertEqual(FoldingText.headline(s), "Team Nova · LittleMister")
        XCTAssertEqual(FoldingText.counts(s), "1 folding · 8 paused · 1 offline")
        let tiles = Dictionary(uniqueKeysWithValues: FoldingText.tiles(s))
        XCTAssertEqual(tiles["RANK"], "#4,211")
        XCTAssertEqual(tiles["WUS TODAY"], "3")
        XCTAssertEqual(FoldingText.whyLines(s).first, "Night window 21:30–04:00 · 2 nodes", "biggest group first")
        XCTAssertEqual(FoldingText.whyLines(s)[1], "GPU busy: winrec is recording · mac-studio", "one node is named")
        XCTAssertEqual(FoldingText.whyLines(s, max: 2).last?.hasSuffix("(+1 more)"), true)
    }
}

// MARK: - Integration

extension IntegrationTests {
    func testFolding16FullPayloadDecodes() {
        let s = Fixture16.snapshot(perNode: true)
        let f = s.folding!
        XCTAssertEqual(f.nodes?.count, 7)
        XCTAssertEqual(f.totals?.ppd, 41_200)
        XCTAssertEqual(f.team?.rank, 4211)
        XCTAssertEqual(s.allNodes[0].folding?.state, "folding", "a node's own row wins")
        let core7 = s.allNodes.first { $0.node == "nova-core7" }!
        XCTAssertNil(core7.folding)
        XCTAssertEqual(FoldingText.row(for: core7, in: s)?.code, "night", "the summary's row fills in")
    }

    @MainActor
    func testFolding16ModelPollsTheFoldingBlock() async {
        StubProtocol.requests = []
        StubProtocol.responses = [(200, Fixture16.clusterJSON())]
        let (m, _, suite) = makeModel(token: "t")
        defer { UserDefaults().removePersistentDomain(forName: suite) }
        await m.pollOnce()
        XCTAssertEqual(m.snapshot?.folding?.totals?.folding, 1)
    }
}

// MARK: - Functional

extension FunctionalTests {
    func testFolding16IdentityPendingStillShowsNodeStatus() {
        let s = Fixture16.summary(configured: false)
        XCTAssertFalse(FoldingText.configured(s))
        XCTAssertTrue(FoldingText.headline(s).hasPrefix("Identity pending"))
        XCTAssertEqual(Dictionary(uniqueKeysWithValues: FoldingText.tiles(s))["POINTS"], "—")
        XCTAssertEqual(FoldingText.counts(s), "1 folding · 8 paused · 1 offline")
        XCTAssertFalse(FoldingText.whyLines(s).isEmpty)
    }
}

// MARK: - Frame

extension FrameTests {
    @MainActor
    func testFolding16CardFitsEveryWidth() {
        // Mac 1440 (u 1), TV 1920 (u ~1.2), iPad landscape 1180, iPad portrait 820, iPhone 393. Wide = one line.
        for (width, u) in [(CGFloat(1388), CGFloat(1.0)), (1868, 1.2), (1128, 0.9), (768, 0.85), (350, 0.7)] {
            for s in [Fixture16.summary(), Fixture16.summary(configured: false)] {
                let fit = Fixture16.cardSize(s, width: width, u: u)
                XCTAssertLessThanOrEqual(fit.width, width + 0.5, "\(width) overflows to \(fit.width)")
                XCTAssertLessThanOrEqual(fit.height, (width >= 1100 ? 40 : 110) * u, "\(width) strip is \(fit.height) pt tall")
            }
        }
    }

    @MainActor
    func testFolding16BadgeHasOneFixedSize() {
        let u: CGFloat = 1
        var sizes = Set<CGFloat>()
        for f in [FoldingNode(state: "folding", progress: 0.4), FoldingNode(state: "paused", code: "night"),
                  FoldingNode(state: "offline"), FoldingNode(state: "blocked", reason: String(repeating: "x", count: 300))] {
            let v = NSHostingView(rootView: FoldingBadge(f: f, u: u))
            sizes.insert(v.fittingSize.height)
            XCTAssertLessThanOrEqual(v.fittingSize.width, 13.5)
        }
        XCTAssertEqual(sizes, [13], "the station label never changes height")
        XCTAssertEqual(NSHostingView(rootView: FoldingBadge(f: FoldingNode(state: "not_installed"), u: u)).fittingSize.width, 0)
    }

    @MainActor
    func testFolding16Screenshots() {
        Fixture16.shot("folding-card-mac", Fixture16.summary(), width: 1388, u: 1)
        Fixture16.shot("folding-card-pending", Fixture16.summary(configured: false), width: 1388, u: 1)
        Fixture16.shot("folding-card-iphone", Fixture16.summary(), width: 350, u: 0.7)
    }
}
