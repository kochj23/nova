import Foundation
import Vision
import AppKit
// nova_vision_ocr.swift — Apple Vision (VNRecognizeTextRequest, accurate) OCR for nova_screenplay_ingest.py.
// Far cleaner than tesseract on 1-bit 144-dpi screenplay scans (no margin junk). Compiled on demand.
// usage: nova_vision_ocr <image>...  -> prints recognized text per image, pages separated by blank lines
//        nova_vision_ocr --json <image>...  -> one JSON object per image, one per line (for nova_screen.py):
//          {"file", "width", "height" (image pixels), "lines": [[text, x, y, w, h], ...], "conf": [per line],
//           "words": [[line index, text, x, y, w, h], ...]}
//        Boxes are FRACTIONS of the image, origin TOP-left, in reading order. "lines" has the same shape the gamevids
//        tools/ocr tool prints. No language correction here: UI labels are not prose. The image is read at its full
//        pixel size (never the point size): at half size Vision misreads digits.
func jsonLine(_ path: String) -> String {
    var out: [String: Any] = ["file": path, "width": 0, "height": 0, "lines": [], "conf": [], "words": []]
    func done() -> String { String(data: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), encoding: .utf8)! }
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
          let cg = CGImageSourceCreateImageAtIndex(src, 0, nil) else { return done() }
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false
    req.recognitionLanguages = ["en-US"]
    try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
    func box(_ b: CGRect) -> [Double] { [Double(b.minX), Double(1 - b.maxY), Double(b.width), Double(b.height)] }
    var lines: [[Any]] = [], conf: [Double] = [], words: [[Any]] = []
    let obs = (req.results ?? []).sorted {
        abs($0.boundingBox.midY - $1.boundingBox.midY) > min($0.boundingBox.height, $1.boundingBox.height) / 2
            ? $0.boundingBox.midY > $1.boundingBox.midY : $0.boundingBox.minX < $1.boundingBox.minX }
    for o in obs {
        guard let c = o.topCandidates(1).first else { continue }
        let s = c.string
        var i = s.startIndex
        while i < s.endIndex {
            if s[i].isWhitespace { i = s.index(after: i); continue }
            let j = s[i...].firstIndex(where: { $0.isWhitespace }) ?? s.endIndex
            if let r = try? c.boundingBox(for: i..<j) { words.append([lines.count, String(s[i..<j])] + box(r.boundingBox)) }
            i = j
        }
        lines.append([s] + box(o.boundingBox)); conf.append(Double(c.confidence))
    }
    out["width"] = cg.width; out["height"] = cg.height; out["lines"] = lines; out["conf"] = conf; out["words"] = words
    return done()
}
if CommandLine.arguments.dropFirst().first == "--json" {
    for path in CommandLine.arguments.dropFirst(2) { print(jsonLine(path)) }
    exit(0)
}
for path in CommandLine.arguments.dropFirst() {
    guard let img = NSImage(contentsOfFile: path),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { continue }
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = true
    req.recognitionLanguages = ["en-US"]
    try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
    let obs = (req.results ?? []).sorted { $0.boundingBox.minY > $1.boundingBox.minY }
    var lines: [String] = []
    var lastY: CGFloat? = nil
    for o in obs {
        guard let s = o.topCandidates(1).first?.string else { continue }
        if let y = lastY, y - o.boundingBox.maxY > 0.02 { lines.append("") }  // vertical gap -> paragraph
        lines.append(s); lastY = o.boundingBox.minY
    }
    print(lines.joined(separator: "\n")); print("\n")
}
