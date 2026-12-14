// facebox: largest face box per image via Apple Vision (local, no network).
// usage: facebox <img1.jpg> [img2.jpg ...]
// prints: path \t x0 \t y0 \t x1 \t y1   (fractions, top-left origin) or "path \t none"
import Foundation
import Vision
import AppKit
for p in CommandLine.arguments.dropFirst() {
    guard let img = NSImage(contentsOfFile: p),
          let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { print("\(p)\tnone"); continue }
    let req = VNDetectFaceRectanglesRequest()
    try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([req])
    guard let f = (req.results ?? []).max(by: { $0.boundingBox.width * $0.boundingBox.height < $1.boundingBox.width * $1.boundingBox.height }) else { print("\(p)\tnone"); continue }
    let b = f.boundingBox  // bottom-left origin
    print(String(format: "%@\t%.4f\t%.4f\t%.4f\t%.4f", p, b.minX, 1 - b.maxY, b.maxX, 1 - b.minY))
}
