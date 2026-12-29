// nova_screen_tool — the few native calls nova_screen.py needs. Compiled on demand; nothing here runs at import.
//   nova_screen_tool preflight            -> "ok" (exit 0) or "denied" (exit 1): Screen Recording permission, no prompt
//   nova_screen_tool windows              -> id<TAB>app<TAB>title<TAB>x,y,w,h   normal on-screen windows, front to back;
//                                            frame in screen POINTS, origin top-left of the main display
//   nova_screen_tool shot <id> <out.png>  -> that window alone (ScreenCaptureKit, desktop-independent, no shadow) at
//                                            its native pixel size. Not `screencapture -l`.
//   nova_screen_tool click <id> <x> <y>   -> left click at screen point x,y, which must lie inside window <id>.
//                                            Refused unless NOVA_SCREEN_ALLOW_INPUT=1. Brings the owning app forward
//                                            first and refuses if another app's window still covers the point.
// Written by Jordan Koch (via Claude).
import Foundation
import AppKit
import ScreenCaptureKit

func die(_ m: String, _ code: Int32 = 2) -> Never { FileHandle.standardError.write((m + "\n").data(using: .utf8)!); exit(code) }

struct Win { let id: UInt32, pid: pid_t, app: String, title: String, frame: CGRect }

func onScreenWindows() -> [Win] {
    let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
    return info.compactMap { d in
        // ponytail: layer 0 only. Menus, sheets-as-panels and system overlays live on other layers and are not
        // listed, so the "covered" check in click cannot see a notification banner over the target.
        guard d[kCGWindowLayer as String] as? Int == 0, let id = d[kCGWindowNumber as String] as? UInt32,
              let pid = d[kCGWindowOwnerPID as String] as? pid_t, let b = d[kCGWindowBounds as String] as? NSDictionary,
              let r = CGRect(dictionaryRepresentation: b) else { return nil }
        return Win(id: id, pid: pid, app: d[kCGWindowOwnerName as String] as? String ?? "?",
                   title: d[kCGWindowName as String] as? String ?? "", frame: r)
    }
}

let args = Array(CommandLine.arguments.dropFirst())
switch args.first ?? "" {
case "preflight":
    let ok = CGPreflightScreenCaptureAccess()
    print(ok ? "ok" : "denied"); exit(ok ? 0 : 1)

case "windows":
    for w in onScreenWindows() {
        let f = w.frame
        print("\(w.id)\t\(w.app)\t\(w.title.replacingOccurrences(of: "\t", with: " "))\t\(Int(f.minX)),\(Int(f.minY)),\(Int(f.width)),\(Int(f.height))")
    }

case "shot":
    guard args.count == 3, let wid = UInt32(args[1]) else { die("usage: shot <windowID> <out.png>") }
    guard CGPreflightScreenCaptureAccess() else { die("no Screen Recording permission", 1) }
    _ = NSApplication.shared            // same window-server setup winrec.swift does before ScreenCaptureKit
    _ = CGMainDisplayID()
    let sema = DispatchSemaphore(value: 0)
    var image: CGImage?
    var failure = "capture timed out"
    SCShareableContent.getExcludingDesktopWindows(true, onScreenWindowsOnly: false) { c, e in
        guard let win = c?.windows.first(where: { $0.windowID == wid }) else {
            failure = e.map { "no shareable content: \($0.localizedDescription)" } ?? "window not found"; sema.signal(); return
        }
        let filter = SCContentFilter(desktopIndependentWindow: win)
        let cfg = SCStreamConfiguration()
        let scale = CGFloat(filter.pointPixelScale)     // 2 on Retina: OCR needs the native size
        cfg.width = Int(win.frame.width * scale); cfg.height = Int(win.frame.height * scale)
        cfg.showsCursor = false
        cfg.ignoreShadowsSingleWindow = true                // image maps 1:1 onto the window frame
        SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg) { img, e in
            image = img; if let e = e { failure = "capture failed: \(e.localizedDescription)" }
            sema.signal()
        }
    }
    _ = sema.wait(timeout: .now() + 20)
    guard let img = image else { die(failure) }
    let url = URL(fileURLWithPath: args[2]) as CFURL
    guard let dst = CGImageDestinationCreateWithURL(url, "public.png" as CFString, 1, nil) else { die("cannot write \(args[2])") }
    CGImageDestinationAddImage(dst, img, nil)
    guard CGImageDestinationFinalize(dst) else { die("cannot write \(args[2])") }
    print("\(img.width)x\(img.height)")

case "click":
    guard ProcessInfo.processInfo.environment["NOVA_SCREEN_ALLOW_INPUT"] == "1" else { die("refused: NOVA_SCREEN_ALLOW_INPUT is not 1", 3) }
    guard args.count == 4, let wid = UInt32(args[1]), let x = Double(args[2]), let y = Double(args[3]) else { die("usage: click <windowID> <x> <y>") }
    let p = CGPoint(x: x, y: y)
    guard let target = onScreenWindows().first(where: { $0.id == wid }) else { die("window not on screen") }
    guard target.frame.contains(p) else { die("refused: point is outside the window", 3) }
    NSRunningApplication(processIdentifier: target.pid)?.activate()
    Thread.sleep(forTimeInterval: 1.2)   // Space switch animation (same wait nova_app_demo.Tour.activate uses)
    guard let top = onScreenWindows().first(where: { $0.frame.contains(p) }), top.pid == target.pid else { die("refused: another app covers the point", 3) }
    let src = CGEventSource(stateID: .hidSystemState)
    for (type, pause) in [(CGEventType.mouseMoved, 0.15), (.leftMouseDown, 0.05), (.leftMouseUp, 0.0)] {
        CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: p, mouseButton: .left)?.post(tap: .cghidEventTap)
        Thread.sleep(forTimeInterval: pause)
    }
    print("clicked \(Int(x)),\(Int(y))")

default:
    die("usage: nova_screen_tool preflight | windows | shot <id> <out.png> | click <id> <x> <y>")
}
