import AppKit
import ObjectiveC.runtime
import WebKit

private struct Fixture: Decodable {
    let url: URL
    let tickets: [String]
    let cwd: String
    let firstID: String
    let secondID: String
    let output: String
    let script: String
    let cases: [String]
    let phase: Int
    let profile: String?
    let home: String
    let nativeIDs: [String: String]?
    let prelude: String?
}

// 无边框验收窗口默认不能接收键盘焦点，WebKit 会跳过 :focus-within 和悬停态。
private final class ChatTestWindow: NSWindow {
    override var canBecomeKey: Bool { true }
    // 只向本进程的 WebKit 提供可聚焦的测试窗口，不激活用户桌面。
    override var isKeyWindow: Bool { true }
}

@MainActor
private final class ChatUXAcceptance: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKScriptMessageHandlerWithReply {
    private let fixture: Fixture
    private let profile: WKWebsiteDataStore
    private var windows: [(NSWindow, WKWebView)] = []
    private var phase: Int
    private var failures = 0
    private var started = Set<ObjectIdentifier>()

    init(_ fixture: Fixture) {
        self.fixture = fixture
        phase = fixture.phase
        guard ProcessInfo.processInfo.environment["HOME"] == fixture.home,
              ProcessInfo.processInfo.environment["CFFIXED_USER_HOME"] == fixture.home else {
            fatalError("持久 WKWebView 未取得临时 HOME")
        }
        profile = fixture.profile.map { Self.persistentProfile(at: $0) } ?? .nonPersistent()
    }

    private static func persistentProfile(at path: String) -> WKWebsiteDataStore {
        // 系统公开 API 只能选择 UUID，不能指定数据仓目录。测试固定到本次临时目录，禁止使用系统默认仓。
        // 非持久数据仓先令 WebKit 加载 Objective-C 配置类。
        _ = WKWebsiteDataStore.nonPersistent()
        let root = URL(fileURLWithPath: path, isDirectory: true).resolvingSymlinksInPath()
        let initConfig = NSSelectorFromString("initWithDirectory:")
        let initStore = NSSelectorFromString("_initWithConfiguration:")
        let storage = NSSelectorFromString("generalStorageDirectory")
        guard let configurationClass = NSClassFromString("_WKWebsiteDataStoreConfiguration"),
              let rawConfig = class_createInstance(configurationClass, 0) as? NSObject,
              rawConfig.responds(to: initConfig),
              let config = rawConfig.perform(initConfig, with: root as NSURL)?.takeUnretainedValue() as? NSObject else {
            fatalError("无法配置 WKWebView 临时目录")
        }
        guard config.responds(to: storage), let general = config.perform(storage)?.takeUnretainedValue() as? URL,
              general.resolvingSymlinksInPath().path.hasPrefix(root.path + "/") else {
            fatalError("WKWebView 持久卷未指向本次测试目录")
        }
        guard let rawStore = class_createInstance(WKWebsiteDataStore.self, 0) as? NSObject,
              rawStore.responds(to: initStore),
              let store = rawStore.perform(initStore, with: config)?.takeUnretainedValue() as? WKWebsiteDataStore,
              store.isPersistent else { fatalError("当前 WebKit 不支持在显式临时目录创建验收数据仓") }
        return store
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        openWindow()
    }

    private func openWindow() {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = profile
        configuration.applicationNameForUserAgent = "SteepNative"
        configuration.preferences.tabFocusesLinks = true
        if let path = fixture.prelude {
            guard let source = try? String(contentsOfFile: path, encoding: .utf8) else { fail("无法读取性能测量前置脚本") }
            configuration.userContentController.addUserScript(WKUserScript(source: source, injectionTime: .atDocumentStart,
                                                                           forMainFrameOnly: true))
        }
        configuration.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "chatUXSnapshot")
        let web = WKWebView(frame: .zero, configuration: configuration)
        let window = ChatTestWindow(contentRect: CGRect(x: 0, y: 0, width: 1280, height: 840),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.title = "隔离直接对话交互验收"
        window.contentView = web
        windows.append((window, web))
        window.acceptsMouseMovedEvents = true
        window.orderBack(nil)
        window.makeFirstResponder(web)
        web.navigationDelegate = self
        var page = URLComponents(url: fixture.url, resolvingAgainstBaseURL: false)!
        page.path = "/"
        page.fragment = "ticket=" + fixture.tickets[phase]
        web.load(URLRequest(url: page.url!))
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let target = action.request.url
        decisionHandler(target?.scheme == fixture.url.scheme && target?.host == fixture.url.host &&
                        target?.port == fixture.url.port ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard started.insert(ObjectIdentifier(webView)).inserted else { return }
        Task {
            do {
                let script = try String(contentsOfFile: fixture.script, encoding: .utf8)
                let result = try await webView.callAsyncJavaScript(script, arguments: [
                    "qaPhase": ["main", "second", "reopen", "drag-reopen"][phase], "qaCases": fixture.cases,
                    "qaPaths": ["cwd": fixture.cwd, "firstID": fixture.firstID, "secondID": fixture.secondID]
                        .merging(fixture.nativeIDs ?? [:], uniquingKeysWith: { original, _ in original }),
                ], in: nil, contentWorld: .page)
                let summary = result as? [[String: String]] ?? []
                if summary.isEmpty { fail("直接对话验收未返回断言结果") }
                for row in summary {
                    let identifier = row["case"] ?? "?"
                    let status = row["status"] ?? "失效"
                    if status != "通过" { failures += 1 }
                    print("\(identifier) \(status) · \(row["evidence"] ?? "")")
                    fflush(stdout)
                }
                if fixture.cases.contains("03"), phase == 0 {
                    phase += 1
                    openWindow()
                    return
                }
                for (window, _) in windows { window.close() }
                exit(failures == 0 ? 0 : 1)
            } catch {
                let error = error as NSError
                fail(error.userInfo["WKJavaScriptExceptionMessage"] as? String ?? error.localizedDescription)
            }
        }
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard message.name == "chatUXSnapshot", message.frameInfo.isMainFrame,
              message.frameInfo.securityOrigin.host == fixture.url.host,
              message.frameInfo.securityOrigin.port == fixture.url.port,
              let web = message.webView, let window = windows.first(where: { $0.1 === web })?.0,
              let entry = message.body as? [String: Any] else {
            replyHandler(nil, "非法验收请求")
            return
        }
        if let appearance = entry["appearance"] as? String, ["light", "dark"].contains(appearance) {
            web.appearance = NSAppearance(named: appearance == "dark" ? .darkAqua : .aqua)
            replyHandler(true, nil)
            return
        }
        let keys: [String: (String, UInt16)] = ["tab": ("\t", 48), "enter": ("\r", 36), "escape": ("\u{1B}", 53)]
        if let key = entry["key"] as? String, let (character, code) = keys[key] {
            guard let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
                characters: character, charactersIgnoringModifiers: character, isARepeat: false, keyCode: code) else {
                replyHandler(nil, "无法创建验收按键")
                return
            }
            web.keyDown(with: event)
            replyHandler(true, nil)
            return
        }
        if let action = entry["mouse"] as? String, ["move", "click", "drag"].contains(action), let x = entry["x"] as? Double, let y = entry["y"] as? Double,
           (0..<web.bounds.width).contains(x), (0..<web.bounds.height).contains(y) {
            let events: [(NSEvent.EventType, Double, Double)]
            if action == "drag" {
                guard let endX = entry["toX"] as? Double, let endY = entry["toY"] as? Double,
                      (0..<web.bounds.width).contains(endX), (0..<web.bounds.height).contains(endY) else {
                    replyHandler(nil, "非法拖动终点")
                    return
                }
                events = [(.leftMouseDown, x, y), (.leftMouseDragged, endX, endY), (.leftMouseUp, endX, endY)]
            } else {
                // 后台窗口过滤普通 mouseMoved。无按下事件的位移能由 WebKit 正常命中并更新 :hover。
                events = action == "move" ? [(.leftMouseDragged, x, y)] : [(.leftMouseDown, x, y), (.leftMouseUp, x, y)]
            }
            for (type, pointerX, pointerY) in events {
                let point = web.convert(NSPoint(x: pointerX, y: web.isFlipped ? pointerY : web.bounds.height - pointerY), to: nil)
                guard let event = NSEvent.mouseEvent(with: type, location: point, modifierFlags: [],
                    timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                    context: nil, eventNumber: 0, clickCount: action == "move" ? 0 : 1,
                    pressure: type == .leftMouseDown ? 1 : 0) else { continue }
                switch type {
                case .leftMouseDown: web.mouseDown(with: event)
                case .leftMouseDragged: web.mouseDragged(with: event)
                default: web.mouseUp(with: event)
                }
            }
            replyHandler(true, nil)
            return
        }
        guard let name = entry["name"] as? String,
              name.range(of: #"^[a-zA-Z0-9-]+\.png$"#, options: .regularExpression) != nil else {
            replyHandler(nil, "非法验收截图请求")
            return
        }
        Task {
            do {
                if let width = entry["width"] as? Int, let height = entry["height"] as? Int,
                   (520...1600).contains(width), (600...1000).contains(height) {
                    window.setContentSize(NSSize(width: width, height: height))
                }
                try await Task.sleep(for: .milliseconds(240))
                _ = try await web.evaluateJavaScript("""
                document.getAnimations().filter(animation => animation.animationName === 'popover-enter')
                  .forEach(animation => animation.finish());
                true;
                """)
                let image = try await web.takeSnapshot(configuration: nil)
                guard let source = image.tiffRepresentation,
                      let png = NSBitmapImageRep(data: source)?.representation(using: .png, properties: [:]) else {
                    throw CocoaError(.fileWriteUnknown)
                }
                try png.write(to: URL(fileURLWithPath: fixture.output, isDirectory: true).appendingPathComponent(name))
                replyHandler(true, nil)
            } catch {
                replyHandler(nil, error.localizedDescription)
            }
        }
    }

    private func fail(_ description: String) -> Never {
        FileHandle.standardError.write(Data("\(description)\n".utf8))
        exit(1)
    }
}

try MainActor.assumeIsolated {
    let input = FileHandle.standardInput.readDataToEndOfFile()
    let fixture = try JSONDecoder().decode(Fixture.self, from: input)
    let delegate = ChatUXAcceptance(fixture)
    let application = NSApplication.shared
    application.setActivationPolicy(.accessory)
    application.delegate = delegate
    DispatchQueue.global().asyncAfter(deadline: .now() + 135) {
        FileHandle.standardError.write(Data("直接对话 WKWebView 验收超时\n".utf8))
        exit(1)
    }
    withExtendedLifetime(delegate) { application.run() }
}
