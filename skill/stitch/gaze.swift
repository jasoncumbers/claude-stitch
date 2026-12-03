// Where the speaker looks, frame by frame: macOS Vision's face pose and eye landmarks over a stretch of a video, no
// packages. macOS only. The close of stitch (stitch.py) reads it through gaze.py, which compiles it once.
//
//   gaze <video> <from s> <to s>     -> one JSON line per decoded frame in [from, to) of the file's own clock:
//   {"pts": s, "w": px, "h": px, "luma": 0-255 mean brightness, "faces": [{"box": [x, y, w, h], "conf": 0-1, "yaw": deg, "pitch": deg, "roll": deg,
//                                           "eyes": open ratio, "pupil": 0-1, "pupil_x": 0-1}]}
//
// Pixels, top-left origin; faces largest first. yaw/pitch/roll are VNDetectFaceRectanglesRequest's (revision 3), in
// degrees: pitch grows as the head tips down. "eyes" is the mean of both eyes' contour height over width (open about
// 0.3, a blink or a look down under it). "pupil" is where the pupils sit between the lowest and highest eye-contour
// point, averaged over both eyes (0 bottom, 1 top); "pupil_x" where they sit between the eye contour's leftmost and
// rightmost point in the picture (0 left, 1 right; a sideways-look measurement, not yet used by the rule). Frames are decoded by AVFoundation at their own timestamps (pts),
// every frame of the stretch, none skipped or repeated.
import AVFoundation
import Foundation
import Vision

let a = CommandLine.arguments
guard a.count == 4, let t0 = Double(a[2]), let t1 = Double(a[3]), t1 > t0 else {
    FileHandle.standardError.write("usage: gaze <video> <from s> <to s>\n".data(using: .utf8)!); exit(2)
}
let asset = AVURLAsset(url: URL(fileURLWithPath: a[1]))
let sem = DispatchSemaphore(value: 0)
var track: AVAssetTrack?
Task { track = try? await asset.loadTracks(withMediaType: .video).first; sem.signal() }
sem.wait()
guard let vt = track, let reader = try? AVAssetReader(asset: asset) else {
    FileHandle.standardError.write("cannot read \(a[1])\n".data(using: .utf8)!); exit(1)
}
reader.timeRange = CMTimeRange(start: CMTime(seconds: t0, preferredTimescale: 600000),
                               end: CMTime(seconds: t1, preferredTimescale: 600000))
let out = AVAssetReaderTrackOutput(track: vt, outputSettings: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
out.alwaysCopiesSampleData = false
reader.add(out)
guard reader.startReading() else { FileHandle.standardError.write("cannot decode \(a[1])\n".data(using: .utf8)!); exit(1) }

func eye(_ e: VNFaceLandmarkRegion2D?, _ p: VNFaceLandmarkRegion2D?) -> (Double, Double, Double)? {
    guard let pts = e?.normalizedPoints, pts.count >= 4 else { return nil }
    let xs = pts.map { Double($0.x) }, ys = pts.map { Double($0.y) }
    let w = xs.max()! - xs.min()!, h = ys.max()! - ys.min()!
    guard w > 0 else { return nil }
    var pu = 0.5, px = 0.5
    if let q = p?.normalizedPoints.first {
        if h > 0 { pu = (Double(q.y) - ys.min()!) / h }
        px = (Double(q.x) - xs.min()!) / w
    }
    return (h / w, pu, px)
}

while let sample = out.copyNextSampleBuffer() {
    guard let px = CMSampleBufferGetImageBuffer(sample) else { continue }
    let pts = CMSampleBufferGetPresentationTimeStamp(sample).seconds
    if pts < t0 - 1e-6 || pts >= t1 - 1e-6 { continue }
    let W = Double(CVPixelBufferGetWidth(px)), H = Double(CVPixelBufferGetHeight(px))
    // the frame's mean brightness (Rec. 709 luma of the decoded RGB, 0-255, every 8th pixel each way): where a fade is
    CVPixelBufferLockBaseAddress(px, .readOnly)
    let row = CVPixelBufferGetBytesPerRow(px), base = CVPixelBufferGetBaseAddress(px)!.assumingMemoryBound(to: UInt8.self)
    var sum = 0.0, n = 0.0
    for y in stride(from: 0, to: Int(H), by: 8) {
        for x in stride(from: 0, to: Int(W), by: 8) {
            let p = base + y * row + x * 4
            sum += 0.0722 * Double(p[0]) + 0.7152 * Double(p[1]) + 0.2126 * Double(p[2]); n += 1
        }
    }
    CVPixelBufferUnlockBaseAddress(px, .readOnly)
    let luma = n > 0 ? (sum / n * 10).rounded() / 10 : 0
    let rect = VNDetectFaceRectanglesRequest()
    rect.revision = VNDetectFaceRectanglesRequestRevision3
    let handler = VNImageRequestHandler(cvPixelBuffer: px, options: [:])
    try? handler.perform([rect])
    let found = (rect.results ?? []).sorted { $0.boundingBox.width > $1.boundingBox.width }
    let marks = VNDetectFaceLandmarksRequest()
    marks.inputFaceObservations = found
    if !found.isEmpty { try? handler.perform([marks]) }
    var faces: [[String: Any]] = []
    for (i, obs) in found.enumerated() {
        let b = obs.boundingBox
        let deg = { (n: NSNumber?) -> Double in (n?.doubleValue ?? .nan) * 180 / .pi }
        var f: [String: Any] = ["box": [Int(Double(b.minX) * W), Int((1 - Double(b.maxY)) * H), Int(Double(b.width) * W), Int(Double(b.height) * H)],
                                "conf": Double(obs.confidence)]
        for (k, v) in [("yaw", deg(obs.yaw)), ("pitch", deg(obs.pitch)), ("roll", deg(obs.roll))] where !v.isNaN {
            f[k] = (v * 10).rounded() / 10
        }
        if let lm = (marks.results ?? []).count > i ? marks.results![i].landmarks : nil {
            let es = [eye(lm.leftEye, lm.leftPupil), eye(lm.rightEye, lm.rightPupil)].compactMap { $0 }
            if !es.isEmpty {
                f["eyes"] = (es.map { $0.0 }.reduce(0, +) / Double(es.count) * 1000).rounded() / 1000
                f["pupil"] = (es.map { $0.1 }.reduce(0, +) / Double(es.count) * 1000).rounded() / 1000
                f["pupil_x"] = (es.map { $0.2 }.reduce(0, +) / Double(es.count) * 1000).rounded() / 1000
            }
        }
        faces.append(f)
    }
    let line: [String: Any] = ["pts": (pts * 1e6).rounded() / 1e6, "w": Int(W), "h": Int(H), "luma": luma, "faces": faces]
    print(String(data: try! JSONSerialization.data(withJSONObject: line), encoding: .utf8)!)
}
if reader.status == .failed {
    FileHandle.standardError.write("decode failed: \(reader.error?.localizedDescription ?? "?")\n".data(using: .utf8)!); exit(1)
}
