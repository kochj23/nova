//
//  Orders18SevenCatTests.swift
//  Nova Cluster 1.8.0: the Orders view (what the Claude hub tells the fleet) in the house's 7 categories, as
//  extensions of the category classes in NodeLinesTests.swift. Lenient decoding of the hub's /cluster `orders`
//  block, OrdersBoard's pure helpers, the ⌘6 / novacluster://view?mode=orders view, and the screen fitting a 1080p
//  TV and a 1440×900 Mac window with every list full.
//

import AppKit
import SwiftUI
import XCTest

enum Fixture18 {
    static let long = String(repeating: "Hub connectivity test. Do not use any tools. ", count: 12)

    static func order(_ i: Int, state: String = "answered", signed: Bool = true, text: String = long) -> [String: Any] {
        ["id": 600 - i, "ts": "2026-12-03T18:\(String(format: "%02d", 10 + i)):00-08:00", "kind": ["ask", "note", "nova"][i % 3],
         "from": i == 0 ? "Jordan · Slack" : "office-2", "to": "nova-core\(i)", "text": text, "signed": signed,
         "state": state, "by": "nova-core\(i)", "reply": state == "answered" ? long : NSNull(),
         "reply_from": state == "answered" ? "nova-core\(i)" : NSNull(), "reply_s": state == "answered" ? 75 : NSNull()]
    }

    static func block(orders: Int = 20, lanes: Int = 12, delegations: Int = 15) -> [String: Any] {
        ["updated": "2026-12-03T18:30:00-08:00", "window_h": 24,
         "today": ["orders": orders, "answered": 8, "lanes_working": 1, "lanes_done": 3, "backlog": 309,
                   "delegations": delegations, "escalated": 3, "tokens": 12_753],
         "orders": (0..<orders).map { order($0, state: ["answered", "working", "waiting", "delivered"][$0 % 4]) },
         "lanes": (0..<lanes).map { ["id": 5100 - $0, "status": ["in_progress", "queued", "done"][$0 % 3], "who": "office-2",
                                     "text": long, "progress": "note: halfway", "age_s": 82 * $0] as [String: Any] },
         "delegations": (0..<delegations).map { ["ts": "2026-12-03T15:02:08-08:00", "tier": ["jr", "sr", "code"][$0 % 3],
                                                 "model": "qwen3.5-9b", "node": "nova-core10", "text": long,
                                                 "state": ["ok", "escalated", "failed"][$0 % 3], "tokens": 4654,
                                                 "tok_s": 51.2, "secs": 414.0] as [String: Any] }]
    }

    static func snapshot(_ orders: Any?) -> ClusterSnapshot {
        var body = try! JSONSerialization.jsonObject(with: Fixture11.clusterJSON()) as! [String: Any]
        body["orders"] = orders
        return try! JSONDecoder().decode(ClusterSnapshot.self, from: JSONSerialization.data(withJSONObject: body))
    }

    static func summary(_ b: [String: Any] = block()) -> OrdersSummary { snapshot(b).orders! }

    @MainActor
    static func fit<V: View>(_ v: V, width: CGFloat) -> CGFloat {
        NSHostingView(rootView: v.frame(width: width).environment(\.colorScheme, .dark)).fittingSize.height
    }

    @MainActor
    static func shot(_ name: String, _ s: OrdersSummary?, size: CGSize) {
        guard let dir = ProcessInfo.processInfo.environment["NOVA_SHOTS_DIR"] else { return }
        let content = ZStack {
            Palette.space
            OrdersScreen(summary: s, paused: true) { u in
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
    func testOrders18HubTextIsCleanedOfControlAndBidi() {
        var o = Fixture18.order(0)
        o["from"] = "evil\u{202E}gpj.exe"
        o["to"] = "x\u{0007}y"
        let s = Fixture18.summary(["orders": [o]])
        let route = OrdersBoard.route(s.orders![0])
        XCTAssertFalse(route.unicodeScalars.contains { $0.value == 0x202E || $0.value == 0x07 })
    }

    func testOrders18UnsignedRowIsFlagged() {
        let s = Fixture18.summary(["orders": [Fixture18.order(0, signed: false)]])
        XCTAssertEqual(s.orders?.first?.signed, false)
    }
}

// MARK: - Performance

extension PerformanceTests {
    func testOrders18DecodeIsFast() {
        let data = try! JSONSerialization.data(withJSONObject: Fixture18.block())
        measure { for _ in 0..<200 { _ = try? JSONDecoder().decode(OrdersSummary.self, from: data) } }
    }

    func testOrders18ListsAreCappedForTheWall() {
        XCTAssertEqual([OrdersBoard.maxOrders, OrdersBoard.maxLanes, OrdersBoard.maxDelegations], [10, 6, 6])
    }
}

// MARK: - Retry (degrades, never throws)

extension RetryTests {
    func testOrders18MalformedBlockNeverBreaksTheSnapshot() {
        for bad: Any in ["nope", 42, ["orders": "x", "today": [1, 2]], ["orders": [1, "x", Fixture18.order(1)]]] {
            let snap = Fixture18.snapshot(bad)
            XCTAssertFalse(snap.allNodes.isEmpty, "the cluster still decodes with orders = \(bad)")
        }
        XCTAssertEqual(Fixture18.snapshot(["orders": [1, "x", Fixture18.order(1)]]).orders?.orders?.count, 1,
                       "bad rows drop, good rows stay")
    }

    func testOrders18OlderHubHasNoBlock() {
        XCTAssertNil(Fixture18.snapshot(nil).orders)
        XCTAssertEqual(OrdersBoard.headline(nil), "Waiting for the hub")
    }
}

// MARK: - Unit

extension UnitTests {
    func testOrders18Headline() {
        XCTAssertEqual(OrdersBoard.headline(Fixture18.summary()), "20 orders · 8 answered")
        let quiet = Fixture18.summary(["today": ["orders": 0, "delegations": 0, "lanes_working": 0]])
        XCTAssertEqual(OrdersBoard.headline(quiet), "Quiet — no orders today")
    }

    func testOrders18Subline() {
        XCTAssertEqual(OrdersBoard.subline(Fixture18.summary()),
                       "1 lane working · 3 done · 309 backlog · 15 to Nova's LLMs (3 escalated, 12.8k tok)")
    }

    func testOrders18StatesAndSymbols() {
        XCTAssertEqual(OrdersBoard.stateTint("answered"), Palette.teal)
        XCTAssertEqual(OrdersBoard.stateTint("waiting"), Palette.amber)
        XCTAssertEqual(OrdersBoard.stateTint("failed"), Palette.rose)
        XCTAssertEqual(OrdersBoard.stateWord("in_progress"), "WORKING")
        XCTAssertEqual(OrdersBoard.kindSymbol("ask"), "terminal")
        XCTAssertEqual(OrdersBoard.delegationSymbol("escalated"), "arrow.up.forward.circle.fill")
    }

    func testOrders18ReplyAndStats() {
        let s = Fixture18.summary()
        XCTAssertTrue(OrdersBoard.replyLine(s.orders![0])!.hasPrefix("↳ nova-core0 · 75s: "))
        XCTAssertNil(OrdersBoard.replyLine(s.orders![1]))
        XCTAssertEqual(OrdersBoard.delegationStats(s.delegations![0]), "4.7k tok · 51 tok/s · 6m")
    }

    func testOrders18Ago() {
        let now = Fmt.date("2026-12-03T18:30:00-08:00")!
        XCTAssertEqual(OrdersBoard.ago("2026-12-03T18:28:00-08:00", now: now), "2m")
        XCTAssertEqual(OrdersBoard.ago(nil, now: now), "")
    }
}

// MARK: - Integration

extension IntegrationTests {
    func testOrders18LiveShapeDecodes() {
        let s = Fixture18.summary()
        XCTAssertEqual(s.orders?.count, 20)
        XCTAssertEqual(s.lanes?.count, 12)
        XCTAssertEqual(s.delegations?.count, 15)
        XCTAssertEqual(s.today?.backlog, 309)
    }

    func testOrders18DeepLink() {
        let d = UserDefaults.standard, before = d.string(forKey: ViewMode.key)
        defer { d.set(before, forKey: ViewMode.key) }
        XCTAssertTrue(ClusterConfig.applyView(url: URL(string: "novacluster://view?mode=orders")!))
        XCTAssertEqual(ViewMode(stored: d.string(forKey: ViewMode.key)), .orders)
    }
}

// MARK: - Functional

extension FunctionalTests {
    func testOrders18IsTheSixthViewAndCyclesBackToTheMap() {
        XCTAssertEqual(ViewMode.folding.next, .orders)
        XCTAssertEqual(ViewMode.orders.next, .map)
        XCTAssertEqual(ViewMode.map.previous, .orders)
        XCTAssertEqual(ViewMode.orders.subtitle, "· ORDERS")
    }
}

// MARK: - Frame

extension FrameTests {
    /// Hero + the full orders column, and hero + lanes + delegations, each fit a 1080p TV and a 1440×900 Mac.
    @MainActor
    func testOrders18ScreenFitsTVAndMac() {
        let s = Fixture18.summary()
        let now = Fmt.date("2026-12-03T18:30:00-08:00")!
        for (size, u) in [(CGSize(width: 1920, height: 1080), CGFloat(1080.0 / 820.0)),
                          (CGSize(width: 1440, height: 900), CGFloat(max(0.8, min(1440.0 / 1480, 1.0))))] {
            let inner = size.width - 52 * u
            let right = size.width * 0.40
            let left = inner - right - 16 * u
            let hero = Fixture18.fit(OrdersHero(summary: s, u: u, paused: true), width: inner * 0.7)
            let orders = Fixture18.fit(OrdersPanel(title: "ORDERS", tint: Palette.amber, u: u) {
                ForEach(0..<OrdersBoard.maxOrders, id: \.self) { OrderRow(o: s.orders![$0], u: u, now: now) }
            }, width: left)
            let lanes = Fixture18.fit(OrdersPanel(title: "LANES", tint: Palette.blue, u: u) {
                ForEach(0..<OrdersBoard.maxLanes, id: \.self) { LaneRow(l: s.lanes![$0], u: u) }
            }, width: right)
            let deleg = Fixture18.fit(OrdersPanel(title: "TO NOVA'S LLMS", tint: Palette.violet, u: u) {
                ForEach(0..<OrdersBoard.maxDelegations, id: \.self) { DelegationRow(d: s.delegations![$0], u: u, now: now) }
            }, width: right)
            let chrome = 14 * u + hero + 14 * u + 16 * u
            XCTAssertLessThanOrEqual(chrome + orders, size.height, "\(size) orders column: \(chrome + orders)")
            XCTAssertLessThanOrEqual(chrome + lanes + 14 * u + deleg, size.height,
                                     "\(size) right column: \(chrome + lanes + 14 * u + deleg)")
        }
    }

    @MainActor
    func testOrders18Screenshots() {
        Fixture18.shot("orders-view-tv", Fixture18.summary(), size: CGSize(width: 1920, height: 1080))
        Fixture18.shot("orders-view-mac", Fixture18.summary(), size: CGSize(width: 1440, height: 900))
        Fixture18.shot("orders-view-empty", nil, size: CGSize(width: 1440, height: 900))
    }
}
