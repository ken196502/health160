import Cocoa
import ApplicationServices
import CoreGraphics
import Vision

// 健康160 iOS 包装应用的窗口控制 / 截图 / OCR / 点击 / 控件树 小工具
// 用法：h160ui info | shot <path> | ocr <path> | tap <x> <y> | paste <text> | axtree | axpress <needle> [extra]

// 主窗口的标题精确等于 "Health 160"；启动过程中标题可能还没设上，此时退而求其次选手机竖屏大小的窗口，
// 避开 App 自带的 1920x24 辅助条和 0x0 的占位窗口
func matchWindow(_ list: [[String: Any]]) -> [String: Any]? {
    var best: (score: Int, window: [String: Any])? = nil
    for w in list {
        let owner = w[kCGWindowOwnerName as String] as? String ?? ""
        let name = w[kCGWindowName as String] as? String ?? ""
        let isApp = owner.localizedCaseInsensitiveContains("seekdoctor")
            || owner == "Health 160"
            || name == "Health 160"
        guard isApp else { continue }
        guard (w[kCGWindowLayer as String] as? Int ?? 1) == 0 else { continue }
        let b = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
        let width = b["Width"] as? Double ?? 0
        let height = b["Height"] as? Double ?? 0
        guard width > 1, height > 1 else { continue }
        let named = name == "Health 160"
        let appSized = height >= 100
        guard named || appSized else { continue }
        let score = (named ? 100 : 0) + (appSized ? 50 : 0)
        if best == nil || score > best!.score {
            best = (score, w)
        }
    }
    return best?.window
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
    var items: [[String: Any]] = []
    for observation in request.results ?? [] {
        guard let candidate = observation.topCandidates(1).first else { continue }
        let bb = observation.boundingBox
        items.append([
            "text": candidate.string,
            "x": bb.minX * width,
            "y": (1 - bb.maxY) * height,
            "w": bb.width * width,
            "h": bb.height * height,
            "conf": Double(candidate.confidence),
        ])
    }
    // 用 JSONSerialization 输出，OCR 文本里的引号/反斜杠/换行才不会破坏 JSON
    let data = (try? JSONSerialization.data(withJSONObject: items, options: [])) ?? Data("[]".utf8)
    print(String(data: data, encoding: .utf8) ?? "[]")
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

// 锁屏状态：CGSSessionScreenIsLocked 是系统权威标记；displayAsleep 用于区分「熄屏但未锁」
func printLockState() {
    var locked = false
    if let dict = CGSessionCopyCurrentDictionary() as NSDictionary? {
        locked = (dict["CGSSessionScreenIsLocked"] as? Bool) ?? false
    }
    let asleep = CGDisplayIsAsleep(CGMainDisplayID()) != 0
    print("{\"locked\":\(locked),\"displayAsleep\":\(asleep)}")
}

// ---------------------------------------------------------------- 控件树（AX）
// 关注列表、医生页的 WebView 内容会作为 AXStaticText/AXButton 暴露，可读文字且可 AXPress；
// 排班页的内容不进控件树，那边仍然只能靠截图 OCR。AX 只需要「辅助功能」权限，不需要屏幕录制。

func axValue(_ el: AXUIElement, _ name: String) -> CFTypeRef? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success else { return nil }
    return v
}

func axText(_ el: AXUIElement) -> String {
    for key in [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute] {
        if let s = axValue(el, key) as? String, !s.isEmpty { return s }
    }
    return ""
}

func axRect(_ el: AXUIElement) -> (x: Double, y: Double, w: Double, h: Double) {
    var p = CGPoint.zero
    var s = CGSize.zero
    if let v = axValue(el, kAXPositionAttribute), CFGetTypeID(v) == AXValueGetTypeID() {
        AXValueGetValue(v as! AXValue, .cgPoint, &p)
    }
    if let v = axValue(el, kAXSizeAttribute), CFGetTypeID(v) == AXValueGetTypeID() {
        AXValueGetValue(v as! AXValue, .cgSize, &s)
    }
    return (Double(p.x), Double(p.y), Double(s.width), Double(s.height))
}

func axActions(_ el: AXUIElement) -> [String] {
    var names: CFArray?
    guard AXUIElementCopyActionNames(el, &names) == .success, let arr = names as? [String] else { return [] }
    return arr
}

// 从窗口根节点开始遍历，避开菜单栏里的噪音节点
func axWindowRoot() -> AXUIElement? {
    guard let w = findWindow(), let pid = w[kCGWindowOwnerPID as String] as? Int32 else { return nil }
    let app = AXUIElementCreateApplication(pid)
    if let wins = axValue(app, kAXWindowsAttribute) as? [AXUIElement], let first = wins.first {
        return first
    }
    if let main = axValue(app, kAXMainWindowAttribute), CFGetTypeID(main) == AXUIElementGetTypeID() {
        return (main as! AXUIElement)
    }
    return nil
}

var axWalked = 0

// 返回 false 表示停止继续深入该节点；用逐个访问的方式限制总量，避免 WebView 树太大卡住
func axWalk(_ el: AXUIElement, _ depth: Int, _ visit: (AXUIElement) -> Bool) {
    axWalked += 1
    if depth > 22 || axWalked > 2500 { return }
    if !visit(el) { return }
    if let kids = axValue(el, kAXChildrenAttribute) as? [AXUIElement] {
        for k in kids { axWalk(k, depth + 1, visit) }
    }
}

func dumpAX() {
    guard let root = axWindowRoot() else {
        print("[]")
        return
    }
    var items: [[String: Any]] = []
    axWalked = 0
    axWalk(root, 0) { el in
        let text = axText(el)
        if !text.isEmpty {
            let r = axRect(el)
            items.append([
                "role": (axValue(el, kAXRoleAttribute) as? String) ?? "",
                "text": text,
                "x": r.x, "y": r.y, "w": r.w, "h": r.h,
                "actions": axActions(el),
            ])
        }
        return true
    }
    let data = (try? JSONSerialization.data(withJSONObject: items, options: [])) ?? Data("[]".utf8)
    print(String(data: data, encoding: .utf8) ?? "[]")
}

// 点包含 needle 的元素（exact=true 时要求去空白后精确相等；可选再限定 extra，例如医院名）；多个匹配时取面积最大的那个
func pressAX(_ needle: String, extra: String, exact: Bool = false) {
    guard !needle.isEmpty else {
        print("{\"pressed\":false}")
        return
    }
    guard let root = axWindowRoot() else {
        print("{\"pressed\":false,\"error\":\"window not found\"}")
        return
    }
    var best: (area: Double, el: AXUIElement, text: String)?
    axWalked = 0
    axWalk(root, 0) { el in
        let text = axText(el)
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let matched = exact ? (trimmed == needle) : text.contains(needle)
        if !text.isEmpty, matched, extra.isEmpty || text.contains(extra),
           axActions(el).contains("AXPress") {
            let r = axRect(el)
            let area = r.w * r.h
            if best == nil || area > best!.area {
                best = (area, el, text)
            }
        }
        return true
    }
    guard let hit = best else {
        print("{\"pressed\":false}")
        return
    }
    let done = AXUIElementPerformAction(hit.el, kAXPressAction as CFString) == .success
    let payload: [String: Any] = ["pressed": done, "target": hit.text]
    let data = (try? JSONSerialization.data(withJSONObject: payload, options: [])) ?? Data("{}".utf8)
    print(String(data: data, encoding: .utf8) ?? "{}")
}

// 按屏幕坐标找最小的可点击按钮控件（包括无文字的图标按钮）并触发 AXPress
func pressAXAt(x: Double, y: Double) {
    guard let root = axWindowRoot() else {
        print("{\"pressed\":false,\"error\":\"window not found\"}")
        return
    }
    var best: (area: Double, el: AXUIElement, text: String)?
    axWalked = 0
    axWalk(root, 0) { el in
        let r = axRect(el)
        guard r.w > 0, r.h > 0, r.w <= 80, r.h <= 80 else { return true }
        guard x >= r.x, x <= r.x + r.w, y >= r.y, y <= r.y + r.h else { return true }
        let role = (axValue(el, kAXRoleAttribute) as? String) ?? ""
        if role == "AXButton" || role == "AXImage", axActions(el).contains("AXPress") {
            let area = r.w * r.h
            if best == nil || area < best!.area {
                best = (area, el, axText(el))
            }
        }
        return true
    }
    guard let hit = best else {
        print("{\"pressed\":false}")
        return
    }
    let done = AXUIElementPerformAction(hit.el, kAXPressAction as CFString) == .success
    let payload: [String: Any] = ["pressed": done, "target": hit.text]
    let data = (try? JSONSerialization.data(withJSONObject: payload, options: [])) ?? Data("{}".utf8)
    print(String(data: data, encoding: .utf8) ?? "{}")
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    print("usage: h160ui info|shot|ocr|tap|paste|lockstate|axtree|axpress")
    exit(2)
}
switch args[1] {
case "info":
    printInfo()
case "lockstate":
    printLockState()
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
case "axtree":
    dumpAX()
case "axpress":
    var exact = false
    var positional: [String] = []
    for a in args.dropFirst(2) {
        if a == "--exact" {
            exact = true
        } else {
            positional.append(a)
        }
    }
    pressAX(positional.first ?? "", extra: positional.count > 1 ? positional[1] : "", exact: exact)
case "axpressat":
    pressAXAt(x: Double(args[2]) ?? 0, y: Double(args[3]) ?? 0)
default:
    print("unknown command")
    exit(2)
}
