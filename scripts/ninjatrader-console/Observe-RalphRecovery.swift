// Read-only macOS evidence collector. No supplied image or success boolean is
// accepted. Private screencapture -> exact foreground-window crop -> Vision ->
// secret scrub precedes any public metadata. Raw OCR never reaches stdout.
import AppKit
import Foundation
import Vision
import CoreGraphics
import CryptoKit
import ImageIO

func fail(_ code: String) -> Never {
    FileHandle.standardError.write(Data((code + "\n").utf8))
    exit(1)
}
let root = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/RalphAttendedRecovery")
func privateText(_ name: String) -> String {
    let path = root.appendingPathComponent(name)
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: path.path),
          (attrs[.posixPermissions] as? NSNumber)?.intValue == 0o600,
          attrs[.type] as? FileAttributeType == .typeRegular,
          let value = try? String(contentsOf: path, encoding: .utf8) else { fail("private_observer_config_unavailable") }
    return value
}
let expectedTitle = privateText("windows-app-title.txt").trimmingCharacters(in: .newlines)
guard !expectedTitle.isEmpty else { fail("window_title_unconfigured") }
let detectorText = privateText("secret-patterns.json")
guard let detectors = try? JSONDecoder().decode([String].self, from: Data(detectorText.utf8)), !detectors.isEmpty else { fail("secret_detectors_unconfigured") }
var patterns: [NSRegularExpression] = []
for detector in detectors {
    guard !detector.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
          let pattern = try? NSRegularExpression(pattern: detector, options: [.caseInsensitive]) else { fail("secret_detector_invalid") }
    patterns.append(pattern)
}
struct Foreground {
    let pid: Int32
    let window: UInt32
    let bounds: CGRect
    let titleDigest: String
}
func digest(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
func front() -> Foreground {
    guard let app = NSWorkspace.shared.frontmostApplication,
          app.bundleIdentifier == "com.microsoft.rdc.macos",
          let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]],
          let top = windows.first(where: { ($0[kCGWindowLayer as String] as? Int) == 0 }),
          top[kCGWindowOwnerPID as String] as? Int32 == app.processIdentifier,
          top[kCGWindowName as String] as? String == expectedTitle,
          let id = top[kCGWindowNumber as String] as? UInt32,
          let dictionary = top[kCGWindowBounds as String] as? NSDictionary,
          let bounds = CGRect(dictionaryRepresentation: dictionary),
          bounds.width > 50, bounds.height > 50,
          CGDisplayBounds(CGMainDisplayID()).contains(bounds) else { fail("foreground_window_custody_mismatch") }
    return Foreground(pid: app.processIdentifier, window: id, bounds: bounds, titleDigest: digest(Data(expectedTitle.utf8)))
}
func inputCounters() -> [UInt32] {
    return [CGEventType.keyDown, .keyUp, .leftMouseDown, .rightMouseDown,
            .otherMouseDown, .mouseMoved, .leftMouseDragged, .rightMouseDragged,
            .scrollWheel].map { CGEventSource.counterForEventType(.combinedSessionState, eventType: $0) }
}
guard CommandLine.arguments.count == 3 else { fail("usage_output_png_nonce") }
let output = URL(fileURLWithPath: CommandLine.arguments[1])
let nonce = CommandLine.arguments[2]
guard nonce.count == 32, nonce.allSatisfy({ $0.isASCII && $0.isNumber }) else { fail("invalid_nonce") }
guard output.deletingLastPathComponent().deletingLastPathComponent().standardizedFileURL == root.standardizedFileURL,
      output.deletingLastPathComponent().lastPathComponent.hasPrefix("capture-"),
      !FileManager.default.fileExists(atPath: output.path) else { fail("unsafe_capture_target") }
let started = Date().timeIntervalSince1970
let before = front()
let inputs = inputCounters()
let task = Process()
task.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
task.arguments = ["-x", "-m", output.path]
task.standardOutput = FileHandle.nullDevice
task.standardError = FileHandle.nullDevice
do { try task.run() } catch { fail("capture_unavailable") }
// Python parent bounds and kills the complete read-only capture process group.
task.waitUntilExit()
guard task.terminationStatus == 0 else { fail("capture_failed") }
guard let source = CGImageSourceCreateWithURL(output as CFURL, nil),
      let full = CGImageSourceCreateImageAtIndex(source, 0, nil) else { fail("capture_unreadable") }
let display = CGDisplayBounds(CGMainDisplayID())
let xScale = Double(full.width) / display.width
let yScale = Double(full.height) / display.height
let cropRect = CGRect(x: (before.bounds.minX - display.minX) * xScale,
                      y: (before.bounds.minY - display.minY) * yScale,
                      width: before.bounds.width * xScale, height: before.bounds.height * yScale).integral
guard let crop = full.cropping(to: cropRect),
      let png = NSBitmapImageRep(cgImage: crop).representation(using: .png, properties: [:]) else { fail("window_crop_failed") }
do { try png.write(to: output, options: [.atomic]) } catch { fail("private_crop_write_failed") }
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = false
request.recognitionLanguages = ["en-US"]
do { try VNImageRequestHandler(cgImage: crop).perform([request]) }
catch { fail("ocr_failed") }
let recognized = (request.results ?? []).compactMap { $0.topCandidates(1).first }
let text = recognized.map { $0.string }.joined(separator: "\n")
let textRange = NSRange(text.startIndex..<text.endIndex, in: text)
guard !text.isEmpty, !patterns.contains(where: { $0.firstMatch(in: text, range: textRange) != nil }) else { fail("capture_not_clean") }
let expected = "RALPHRECOVERY" + nonce
let found = recognized.contains { $0.confidence >= 0.9 && $0.string.replacingOccurrences(of: " ", with: "") == expected }
let after = front()
guard before.pid == after.pid, before.window == after.window, before.bounds == after.bounds,
      inputs == inputCounters() else { fail("custody_changed_during_capture") }
guard found else { fail("worker_challenge_not_visible") }
// Only scrubbed coverage is retained as text. No OCR contents are output.
let ocrData = Data(text.utf8)
do { try ocrData.write(to: output.deletingPathExtension().appendingPathExtension("ocr.txt"), options: [.atomic]) }
catch { fail("coverage_write_failed") }
let result: [String: Any] = ["started_at": started, "finished_at": Date().timeIntervalSince1970,
    "foreground_pid": before.pid, "foreground_window_id": before.window,
    "window_title_sha256": before.titleDigest, "foreground_bundle": "com.microsoft.rdc.macos",
    "input_counters": inputs, "ocr_sha256": digest(ocrData)]
do {
    let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
} catch { fail("evidence_encoding_failed") }
