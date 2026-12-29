import AppKit
// render <out.png> <scale>: white 400x200pt canvas, known labels at known point rects
let out = CommandLine.arguments[1], scale = Int(CommandLine.arguments[2])!
let W = 400, H = 200
let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: W*scale, pixelsHigh: H*scale, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
rep.size = NSSize(width: W, height: H)
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
NSColor.white.setFill(); NSRect(x: 0, y: 0, width: W, height: H).fill()
let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 22), .foregroundColor: NSColor.black]
for (text, x, yTop) in [("Options", 40, 30), ("NEW GAME", 220, 30), ("Score: 16", 40, 120), ("Options", 220, 120)] {
    let s = NSAttributedString(string: text, attributes: attrs)
    let sz = s.size()
    s.draw(at: NSPoint(x: CGFloat(x), y: CGFloat(H - yTop) - sz.height))
    print("\(text)\t\(x * scale)\t\(yTop * scale)\t\(Int(sz.width) * scale)\t\(Int(sz.height) * scale)")
}
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: out))
