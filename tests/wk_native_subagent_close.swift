// 由 wk_native_subagent_close.py 与生产 WindowDragRegions、RunnerWindow 拼接后编译。
private var nativeCloseDrags = 0
private var nativeCloseFronts = 0
private var nativeCloseForwards = 0

private struct NativeCloseFixture: Decodable {
    let url: URL
    let tickets: [String]
    let firstID: String
    let output: String
    let script: String
    let expectDrag: Bool
}

@MainActor
private final class NativeCloseProbe: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKScriptMessageHandlerWithReply {
    let fixture: NativeCloseFixture
    var window: RunnerWindow!
    var web: WKWebView!
    var started = false
    var eventNumber = 1

    init(_ fixture: NativeCloseFixture) {
        self.fixture = fixture
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        window = RunnerWindow(contentRect: NSRect(x: 25, y: 40, width: 1280, height: 840),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                              backing: .buffered, defer: false)
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.isReleasedWhenClosed = false
        window.title = "隔离原生子 Agent 点击验收"
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.applicationNameForUserAgent = "SteepNative"
        configuration.userContentController.add(window.dragRegions, contentWorld: WindowDragRegions.world, name: WindowDragRegions.name)
        configuration.userContentController.addUserScript(WindowDragRegions.script)
        // 即使后台进程被系统标为隐藏，也让测试网页继续读隔离 Runner。
        let prelude = "Object.defineProperty(document, 'hidden', {configurable:true, get: () => false});"
        configuration.userContentController.addUserScript(WKUserScript(source: prelude,
            injectionTime: .atDocumentStart, forMainFrameOnly: true))
        configuration.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "nativeCloseProbe")
        web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        window.contentView = web
        window.orderBack(nil)
        window.makeKey()
        window.makeFirstResponder(web)
        var page = URLComponents(url: fixture.url, resolvingAgainstBaseURL: false)!
        page.path = "/"
        page.fragment = "ticket=" + fixture.tickets[0]
        web.load(URLRequest(url: page.url!))
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let target = action.request.url
        decisionHandler(target?.scheme == fixture.url.scheme && target?.host == fixture.url.host &&
                        target?.port == fixture.url.port ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard !started else { return }
        started = true
        Task {
            do {
                let script = try String(contentsOfFile: fixture.script, encoding: .utf8)
                let result = try await webView.callAsyncJavaScript(script, arguments: [
                    "firstID": fixture.firstID, "expectDrag": fixture.expectDrag
                ], in: nil, contentWorld: .page)
                print(result ?? "无验收记录")
                fflush(stdout)
                finish(0)
            } catch {
                let failure = error as NSError
                FileHandle.standardError.write(Data("\(failure.userInfo)\n".utf8))
                finish(1)
            }
        }
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard message.name == "nativeCloseProbe", message.frameInfo.isMainFrame, message.webView === web,
              let body = message.body as? [String: Any], let action = body["action"] as? String else {
            replyHandler(nil, "不匹配的原生点击探针请求")
            return
        }
        if action == "resize", let width = body["width"] as? Double, let height = body["height"] as? Double {
            window.setContentSize(NSSize(width: width, height: height))
            replyHandler(true, nil)
        } else if action == "point", let x = body["x"] as? Double, let y = body["y"] as? Double {
            let point = CGPoint(x: x, y: y)
            let native = window.dragRegions.contains(point, in: web.bounds)
            let locationInWeb = NSPoint(x: x, y: web.isFlipped ? y : web.bounds.maxY - y)
            let location = web.convert(locationInWeb, to: nil)
            let before = nativeCloseDrags
            let forwardedBefore = nativeCloseForwards
            let delivery = body["delivery"] as? String ?? "direct"
            if body["click"] as? Bool == true {
                for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
                    let event = NSEvent.mouseEvent(with: type, location: location, modifierFlags: [],
                        timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                        context: nil, eventNumber: eventNumber, clickCount: 1, pressure: type == .leftMouseDown ? 1 : 0)!
                    eventNumber += 1
                    switch delivery {
                    case "queue": NSApp.postEvent(event, atStart: false)
                    case "web": type == .leftMouseDown ? web.mouseDown(with: event) : web.mouseUp(with: event)
                    default: window.sendEvent(event)
                    }
                }
            }
            let hit = web.superview?.hitTest(location)
            let reply = {
                replyHandler(["nativeDragRegion": native, "windowDragCalls": nativeCloseDrags - before,
                              "appKitForwards": nativeCloseForwards - forwardedBefore,
                              "keyWindow": self.window.isKeyWindow, "active": NSApp.isActive,
                              "hitView": hit.map { String(describing: type(of: $0)) } ?? "无"], nil)
            }
            if delivery == "queue" {
                Task { @MainActor in
                    try? await Task.sleep(for: .milliseconds(160))
                    reply()
                }
            } else {
                reply()
            }
        } else if action == "snapshot" {
            Task {
                do {
                    let image = try await web.takeSnapshot(configuration: nil)
                    guard let data = image.tiffRepresentation,
                          let png = NSBitmapImageRep(data: data)?.representation(using: .png, properties: [:]),
                          let name = body["name"] as? String, ["before-1280", "before-980", "after-1280", "after-980"].contains(name) else {
                        replyHandler(nil, "无效快照")
                        return
                    }
                    try png.write(to: URL(fileURLWithPath: fixture.output, isDirectory: true).appendingPathComponent(name + ".png"))
                    replyHandler(true, nil)
                } catch {
                    replyHandler(nil, error.localizedDescription)
                }
            }
        } else {
            replyHandler(nil, "未知原生点击探针请求")
        }
    }

    private func finish(_ code: Int32) -> Never {
        window?.close()
        exit(code)
    }
}

try MainActor.assumeIsolated {
    let fixture = try JSONDecoder().decode(NativeCloseFixture.self, from: FileHandle.standardInput.readDataToEndOfFile())
    let application = NSApplication.shared
    application.setActivationPolicy(.accessory)
    let probe = NativeCloseProbe(fixture)
    application.delegate = probe
    application.run()
}
