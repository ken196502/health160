import Cocoa
import CoreGraphics
import Vision

// 健康160 iOS 包装应用的窗口控制 / 截图 / OCR / 点击 小工具
// 用法：h160ui info | shot <path> | ocr <path> | tap <x> <y> | paste <text>

func matchWindow(_ list: [[String: Any]]) -> [String: Any]? {
    for w in list {
        let owner = w[kCGWindowOwnerName as String] as? String ?? ""
        let name = w[kCGWindowName as String] as? String ?? ""
        guard owner.localizedCaseInsensitiveContains("seekdoctor") || name == "Health 160" else { continue }
        guard (w[kCGWindowLayer as String] as? Int ?? 1) == 0 else { continue }
        let b = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
        guard (b["Width"] as? Double ?? 0) > 1, (b["Height"] as? Double ?? 0) > 1 else { continue }
        return w
    }
    return nil
}

// 先找屏幕上的窗口；熄屏 / 窗口在别的桌面时退回全量枚举，由调用方负责激活
func findWindowEx() -> (window: [String: Any], onscreen: Bool)? {
    let onScreen = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] ?? []
    if let w = matchWindow(onScreen) { return (w, true) }
    let all = CGWindowListCopyWindowInfo([.optionAll], kCGNullWindowID) as? [[String: Any]] ?? []
    if let w = matchWindow(all) { return (w, false) }
    return nil
}

func findWindow() -> [String: Any]? {
    return findWindowEx()?.window
}

func printInfo() {
    guard let found = findWindowEx() else {
        print("{\"error\":\"window not found\"}")
        exit(1)
    }
    let w = found.window
    let id = w[kCGWindowNumber as String] as? Int ?? 0
    let b = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
    let x = b["X"] as? Double ?? 0
    let y = b["Y"] as? Double ?? 0
    let width = b["Width"] as? Double ?? 0
    let height = b["Height"] as? Double ?? 0
    print("{\"id\":\(id),\"x\":\(x),\"y\":\(y),\"w\":\(width),\"h\":\(height),\"onscreen\":\(found.onscreen)}")
}

func capture(to path: String) -> CGImage? {
    guard let w = findWindow(), let id = w[kCGWindowNumber as String] as? Int else { return nil }
    guard let image = CGWindowListCreateImage(.null, .optionIncludingWindow, CGWindowID(id), [.boundsIgnoreFraming]) else {
        return nil
    }
    let rep = NSBitmapImageRep(cgImage: image)
    guard let data = rep.representation(using: .png, properties: [:]) else { return nil }
    try? data.write(to: URL(fileURLWithPath: path))
    return image
}

func runOCR(_ path: String) {
    guard let image = NSImage(contentsOfFile: path),
          let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        print("{\"error\":\"image load failed\"}")
        exit(1)
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    let handler = VNImageRequestHandler(cgImage: cg, options: [:])
    do {
        try handler.perform([request])
    } catch {
        print("{\"error\":\"ocr failed\"}")
        exit(1)
    }
    let width = Double(cg.width)
    let height = Double(cg.height)
    var lines: [String] = []
    for observation in request.results ?? [] {
        guard let candidate = observation.topCandidates(1).first else { continue }
        let bb = observation.boundingBox
        let x = bb.minX * width
        let y = (1 - bb.maxY) * height
        let w = bb.width * width
        let h = bb.height * height
        let text = candidate.string.replacingOccurrences(of: "\"", with: "'")
        lines.append(String(format: "{\"text\":\"%@\",\"x\":%.1f,\"y\":%.1f,\"w\":%.1f,\"h\":%.1f,\"conf\":%.2f}",
                            text, x, y, w, h, candidate.confidence))
    }
    print("[" + lines.joined(separator: ",") + "]")
}

func tap(x: Double, y: Double) {
    let point = CGPoint(x: x, y: y)
    let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left)
    move?.post(tap: .cghidEventTap)
    usleep(120_000)
    CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left)?.post(tap: .cghidEventTap)
    usleep(90_000)
    CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left)?.post(tap: .cghidEventTap)
}

func paste(_ text: String) {
    let pasteboard = NSPasteboard.general
    pasteboard.clearContents()
    pasteboard.setString(text, forType: .string)
    usleep(300_000)
    let source = CGEventSource(stateID: .hidSystemState)
    let down = CGEvent(keyboardEventSource: source, virtualKey: 0x09, keyDown: true) // V
    down?.flags = .maskCommand
    let up = CGEvent(keyboardEventSource: source, virtualKey: 0x09, keyDown: false)
    up?.flags = .maskCommand
    down?.post(tap: .cghidEventTap)
    usleep(80_000)
    up?.post(tap: .cghidEventTap)
    usleep(150_000)
}

// 在图片里找一个“浅色圆形按钮、四周更暗”的关闭按钮（广告弹窗右上角那种 X）
func findCloseButton(_ path: String) {
    guard let image = NSImage(contentsOfFile: path),
          let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        print("{\"found\":false,\"error\":\"image load failed\"}")
        return
    }
    let width = cg.width
    let height = cg.height
    var pixels = [UInt8](repeating: 0, count: width * height * 4)
    let space = CGColorSpaceCreateDeviceRGB()
    let info = CGImageAlphaInfo.premultipliedLast.rawValue
    guard let ctx = CGContext(data: &pixels, width: width, height: height, bitsPerComponent: 8,
                              bytesPerRow: width * 4, space: space, bitmapInfo: info) else {
        print("{\"found\":false,\"error\":\"context failed\"}")
        return
    }
    ctx.draw(cg, in: CGRect(x: 0, y: 0, width: width, height: height))

    func bright(_ i: Int) -> Double {
        (Double(pixels[i * 4]) + Double(pixels[i * 4 + 1]) + Double(pixels[i * 4 + 2])) / 3.0
    }
    func isLight(_ i: Int) -> Bool {
        let r = Double(pixels[i * 4]), g = Double(pixels[i * 4 + 1]), b = Double(pixels[i * 4 + 2])
        return (r + g + b) / 3 >= 198 && (max(r, max(g, b)) - min(r, min(g, b))) <= 42
    }

    var seen = [Bool](repeating: false, count: width * height)
    var stack: [Int] = []
    var best: (score: Double, cx: Double, cy: Double)? = nil

    for y in 0..<height {
        for x in 0..<width {
            let begin = y * width + x
            if seen[begin] || !isLight(begin) { continue }
            var minX = x, maxX = x, minY = y, maxY = y
            var count = 0
            stack.removeAll(keepingCapacity: true)
            stack.append(begin)
            seen[begin] = true
            while let cur = stack.popLast() {
                let py = cur / width
                let px = cur % width
                count += 1
                if px < minX { minX = px }
                if px > maxX { maxX = px }
                if py < minY { minY = py }
                if py > maxY { maxY = py }
                if px > 0 { let n = cur - 1; if !seen[n] && isLight(n) { seen[n] = true; stack.append(n) } }
                if px < width - 1 { let n = cur + 1; if !seen[n] && isLight(n) { seen[n] = true; stack.append(n) } }
                if py > 0 { let n = cur - width; if !seen[n] && isLight(n) { seen[n] = true; stack.append(n) } }
                if py < height - 1 { let n = cur + width; if !seen[n] && isLight(n) { seen[n] = true; stack.append(n) } }
            }

            let bw = Double(maxX - minX + 1)
            let bh = Double(maxY - minY + 1)
            let fill = Double(count) / (bw * bh)
            guard bw >= 24, bw <= 78, bh >= 24, bh <= 78 else { continue }
            guard bw / bh >= 0.6, bw / bh <= 1.7 else { continue }
            guard fill >= 0.45, fill <= 0.95 else { continue }
            let ccx = Double(minX) + bw / 2
            let ccy = Double(minY) + bh / 2
            guard ccy > 0.05 * Double(height), ccy < 0.85 * Double(height) else { continue }

            var insideSum = 0.0
            var insideDark = 0.0
            for yy in minY...maxY {
                for xx in minX...maxX {
                    let b = bright(yy * width + xx)
                    insideSum += b
                    if b < 130 { insideDark += 1 }
                }
            }
            let insideAvg = insideSum / (bw * bh)
            let darkRatio = insideDark / (bw * bh)
            guard darkRatio >= 0.02, darkRatio <= 0.5 else { continue }

            var ringSum = 0.0
            var ringCount = 0.0
            let pad = 6
            for yy in (minY - pad)...(maxY + pad) {
                for xx in (minX - pad)...(maxX + pad) {
                    if yy < 0 || xx < 0 || yy >= height || xx >= width { continue }
                    if xx >= minX && xx <= maxX && yy >= minY && yy <= maxY { continue }
                    ringSum += bright(yy * width + xx)
                    ringCount += 1
                }
            }
            guard ringCount > 0, insideAvg - ringSum / ringCount >= 32 else { continue }

            let score = ccy + 0.55 * (Double(width) - ccx)
            if best == nil || score < best!.score {
                best = (score, ccx, ccy)
            }
        }
    }

    if let hit = best {
        print(String(format: "{\"found\":true,\"x\":%.1f,\"y\":%.1f}", hit.cx, hit.cy))
    } else {
        print("{\"found\":false}")
    }
}

func scroll(by dy: Int32, times: Int) {
    if let w = findWindow(), let b = w[kCGWindowBounds as String] as? [String: Any] {
        let cx = (b["X"] as? Double ?? 0) + (b["Width"] as? Double ?? 0) / 2
        let cy = (b["Y"] as? Double ?? 0) + (b["Height"] as? Double ?? 0) / 2
        CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: CGPoint(x: cx, y: cy), mouseButton: .left)?.post(tap: .cghidEventTap)
        usleep(80_000)
    }
    for _ in 0..<max(1, times) {
        CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 1, wheel1: dy, wheel2: 0, wheel3: 0)?
            .post(tap: .cghidEventTap)
        usleep(120_000)
    }
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    print("usage: h160ui info|shot|ocr|tap|paste")
    exit(2)
}
switch args[1] {
case "info":
    printInfo()
case "shot":
    let path = args.count > 2 ? args[2] : "/tmp/h160_win.png"
    if let image = capture(to: path) {
        print("{\"w\":\(image.width),\"h\":\(image.height)}")
    } else {
        print("{\"error\":\"capture failed\"}")
        exit(1)
    }
case "ocr":
    runOCR(args.count > 2 ? args[2] : "/tmp/h160_win.png")
case "tap":
    tap(x: Double(args[2]) ?? 0, y: Double(args[3]) ?? 0)
case "paste":
    paste(args.count > 2 ? args[2] : "")
case "scroll":
    scroll(by: Int32(args[2]) ?? -800, times: args.count > 3 ? (Int(args[3]) ?? 3) : 3)
case "findclose":
    findCloseButton(args.count > 2 ? args[2] : "/tmp/h160_win.png")
default:
    print("unknown command")
    exit(2)
}
