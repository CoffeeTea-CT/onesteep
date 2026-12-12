import AppKit
import WebKit

@MainActor
private final class MessageLinksAcceptance: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    private let ui: URL
    private let output: URL
    private let browserGetMode: Bool
    private var fixturePort: Int?
    private var requestLog: URL?
    private var fixtureProcess: Process?
    private var fixtureFiles: [URL] = []
    private let web: WKWebView
    private let window = NSWindow(contentRect: CGRect(x: 80, y: 100, width: 1060, height: 720),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
    private var loaded = false
    private var activeClickIndex: Int?
    private var openedLinks: [Int: String] = [:]
    private var openRoutes: [Int: String] = [:]
    private var openErrors: [Int: String] = [:]
    private var sourceOrigins: [Int: String] = [:]
    private var frontmostBefore: pid_t?

    init(ui: URL, output: URL, browserGetMode: Bool) {
        self.ui = ui
        self.output = output
        self.browserGetMode = browserGetMode
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        web = WKWebView(frame: .zero, configuration: configuration)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            if browserGetMode { try startLocalHttpFixture() }
            frontmostBefore = NSWorkspace.shared.frontmostApplication?.processIdentifier
            let css = try ["style.css", "role-workflows.css"].map(read).joined(separator: "\n")
            let icon = try Data(contentsOf: ui.appendingPathComponent("app-icon.png")).base64EncodedString()
            let page = try read("index.html")
                .replacingOccurrences(of: #"<script\b[^>]*>[^<]*</script>"#, with: "", options: .regularExpression)
                .replacingOccurrences(of: #"<link rel="stylesheet" href="style.css">"#, with: "<style>\(css)</style>")
                .replacingOccurrences(of: #"<link rel="stylesheet" href="role-workflows.css">"#, with: "")
                .replacingOccurrences(of: #"src="app-icon.png""#, with: "src=\"data:image/png;base64,\(icon)\"")
            window.contentView = web
            window.title = "隔离消息链接验收"
            window.setFrame(CGRect(x: 80, y: 100, width: 1060, height: 720), display: true)
            window.orderBack(nil)
            web.navigationDelegate = self
            web.uiDelegate = self
            let baseURL = browserGetMode ? URL(string: "http://127.0.0.1:8769/")! : ui
            web.loadHTMLString(page, baseURL: baseURL)
        } catch { fail(error) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if browserGetMode, url.scheme == "http", url.host == "127.0.0.1", url.port == 8769,
           action.navigationType != .linkActivated {
            decisionHandler(.allow)
            return
        }
        if ["http", "https"].contains(url.scheme?.lowercased() ?? ""), action.navigationType == .linkActivated {
            decisionHandler(.cancel)
            routeExternalLink(url, action: action, route: "navigation delegate")
            return
        }
        decisionHandler(url.isFileURL || url.scheme == "about" ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        guard let url = navigationAction.request.url,
              ["http", "https"].contains(url.scheme?.lowercased() ?? ""),
              navigationAction.navigationType == .linkActivated else { return nil }
        routeExternalLink(url, action: navigationAction, route: "new-window delegate")
        return nil
    }

    private func routeExternalLink(_ url: URL, action: WKNavigationAction, route: String) {
        guard let index = activeClickIndex else { return }
        let origin = action.sourceFrame.securityOrigin
        let originName = "\(origin.protocol)://\(origin.host):\(origin.port)"
        openedLinks[index] = url.absoluteString
        sourceOrigins[index] = originName
        openRoutes[index] = route
        guard browserGetMode else { return }
        guard let fixturePort else {
            openErrors[index] = "loopback_fixture_not_ready"
            return
        }
        guard origin.protocol == "http", origin.host == "127.0.0.1", origin.port == 8769,
              url.scheme == "http", url.host == "127.0.0.1", url.port == fixturePort else {
            openErrors[index] = "non_fixture_origin_or_destination"
            return
        }

        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = false
        configuration.addsToRecentItems = false
        configuration.promptsUserIfNeeded = false
        NSWorkspace.shared.open(url, configuration: configuration) { _, error in
            Task { @MainActor in
                if let error { self.openErrors[index] = String(describing: type(of: error)) }
            }
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard !loaded else { return }
        loaded = true
        Task {
            do {
                let scripts = try ["documents.js", "role-workflows.js", "workspace-collaboration.js",
                                   "feishu-settings.js", "direct-context.js", "native-goals.js"].map(read)
                let app = try read("app.js").replacingOccurrences(of: #"\nstart\(\);\s*$"#,
                                                                   with: "", options: .regularExpression)
                _ = try await web.evaluateJavaScript((scripts + [app, "true"]).joined(separator: "\n;"))
                let nonce = UUID().uuidString.lowercased()
                let bareURL = browserGetMode ?
                    "http://127.0.0.1:\(fixturePort!)/fixture/bare/\(nonce)?kind=bare&nonce=\(nonce)" :
                    "https://example.test/fixture/bare/\(nonce)?kind=bare&nonce=\(nonce)"
                let markdownURL = browserGetMode ?
                    "http://127.0.0.1:\(fixturePort!)/fixture/markdown/\(nonce)(pair)?kind=markdown&nonce=\(nonce)" :
                    "https://example.test/fixture/markdown/\(nonce)(pair)?kind=markdown&nonce=\(nonce)"
                try await js("""
                    (() => {
                      direct.view = {workspace:'core', grantScope:'fixture-scope', thread:{cwd:'/fixture/repo'}};
                      const reply = [
                        '括号（https://example.test/fullwidth）和 (https://example.test/path(foo))。',
                        '裸链接 https://example.test/search?q=one&lang=zh.，尾句。',
                        'Markdown [网页](https://example.test/guide?q=one&lang=zh)。',
                        'Markdown [括号路径](<\(markdownURL)>);',
                        '代码 `https://example.test/inline`。',
                        '~~~text', 'https://example.test/fenced', '~~~',
                        '本地 [说明](docs/readme.md#L12)',
                      ].join(String.fromCharCode(10));
                      const turn = {text:'用户裸链接 \(bareURL)；句末标点保留。', reply, steps:[], images:[]};
                      document.querySelector('#direct-turns').replaceChildren(directTurn(turn, direct.view));
                      const anchors = [...document.querySelectorAll('.direct-reply .dsh-ext-link')];
                      if (anchors.length !== 5) throw Error('网页链接数量错误：' + anchors.length);
                      const userLink = document.querySelector('.dsh-user-bubble .dsh-ext-link');
                      const markdownLink = anchors.find(anchor => anchor.textContent === '括号路径');
                      if (userLink?.href !== '\(bareURL)' || markdownLink?.href !== '\(markdownURL)') {
                        throw Error('用户裸 URL 或括号 Markdown 目标不正确');
                      }
                      userLink.dataset.wkExternal = '0';
                      markdownLink.dataset.wkExternal = '1';
                      window.__externalOpenTargets = [userLink.href, markdownLink.href];
                      if (document.querySelector('.direct-reply .dsh-file-ref')?.dataset.filePath !== 'docs/readme.md' ||
                          document.querySelector('.direct-reply .dsh-file-ref')?.dataset.fileCwd !== '/fixture/repo') {
                        throw Error('本地 Markdown 链接没有保留工作区路径');
                      }
                      if (document.querySelectorAll('.direct-reply pre a, .direct-reply code a').length ||
                          !document.querySelector('.direct-reply pre code')?.textContent.includes('https://example.test/fenced') ||
                          ![...document.querySelectorAll('.direct-reply code')].some(code => code.textContent === 'https://example.test/inline')) {
                        throw Error('代码片段中的 URL 被转换成网页链接');
                      }
                      window.__messageLinkTargets = anchors.map(anchor => anchor.href);
                      return true;
                    })()
                    """)
                try await waitFor("window.__externalOpenTargets?.length === 2")
                try await saveScreenshot()
                let expected = try await web.evaluateJavaScript("window.__externalOpenTargets") as? [String]
                guard let expected, expected.count == 2 else { throw CocoaError(.coderInvalidValue) }
                for index in expected.indices {
                    activeClickIndex = index
                    try await clickLink(index: index)
                    guard openedLinks[index] == expected[index] else {
                        throw NSError(domain: "Steep.MessageLinks", code: 1, userInfo: [
                            NSLocalizedDescriptionKey: "第 \(index + 1) 个真实点击地址不匹配，页面 \(expected[index])，WKWebView \(openedLinks[index] ?? "未打开")"
                        ])
                    }
                    guard openRoutes[index] == "navigation delegate" else {
                        throw NSError(domain: "Steep.MessageLinks", code: 3, userInfo: [
                            NSLocalizedDescriptionKey: "第 \(index + 1) 个外链没有交给 Runner 的导航委托"
                        ])
                    }
                    if browserGetMode {
                        guard sourceOrigins[index] == "http://127.0.0.1:8769", openErrors[index] == nil else {
                            throw NSError(domain: "Steep.MessageLinks", code: 4, userInfo: [
                                NSLocalizedDescriptionKey: "WK 点击未走到本机 Runner 的 NSWorkspace 外链路径"
                            ])
                        }
                        let components = URLComponents(string: expected[index])!
                        let targetPath = components.path.removingPercentEncoding ?? components.path
                        try await waitForBrowserRequest(path: targetPath, query: components.percentEncodedQuery ?? "")
                    }
                }
                if browserGetMode {
                    let frontmostAfter = NSWorkspace.shared.frontmostApplication?.processIdentifier
                    let frontmostUnchanged = frontmostAfter == frontmostBefore
                    let requests = expected.map { target in
                        let components = URLComponents(string: target)!
                        return components.percentEncodedPath + "?" + (components.percentEncodedQuery ?? "")
                    }
                    print("WK 真实点按到系统默认浏览器 GET 已验证：\(requests.joined(separator: " | "))；前台进程保持：\(frontmostUnchanged)")
                } else {
                    print("WKWebView 离线真实点按通过，已验证用户裸 URL 与含括号的 Markdown URL href")
                }
                stopLocalHttpFixture()
                NSApplication.shared.terminate(nil)
            } catch { fail(error) }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        fail(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        fail(error)
    }

    private func clickLink(index: Int) async throws {
        _ = try await web.evaluateJavaScript("""
            (() => {
              const link = document.querySelector('[data-wk-external="\(index)"]');
              if (!link || link.target !== '_blank') throw Error('目标超链接不可见或缺少新窗口目标');
              window.__wkTrustedLinkClick = false;
              link.addEventListener('click', event => { window.__wkTrustedLinkClick = event.isTrusted; }, {once:true});
              link.scrollIntoView({block:'center'});
              return true;
            })()
            """)
        let point = try await web.evaluateJavaScript("""
            (() => {
              const link = document.querySelector('[data-wk-external="\(index)"]');
              const rect = link.getBoundingClientRect();
              return [rect.left + rect.width / 2, rect.top + rect.height / 2];
            })()
            """) as? [Double]
        guard let point, point.count == 2 else { throw CocoaError(.coderInvalidValue) }
        let location = NSPoint(x: point[0], y: web.bounds.height - point[1])
        for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
            guard let event = NSEvent.mouseEvent(with: type, location: location, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
                eventNumber: 1, clickCount: 1, pressure: type == .leftMouseDown ? 1 : 0) else {
                throw CocoaError(.validationMissingMandatoryProperty)
            }
            window.sendEvent(event)
        }
        try await waitFor("window.__wkTrustedLinkClick === true")
    }

    private func waitForBrowserRequest(path: String, query: String) async throws {
        guard let requestLog else { throw CocoaError(.fileNoSuchFile) }
        for _ in 0..<100 {
            if let content = try? String(contentsOf: requestLog, encoding: .utf8) {
                for line in content.split(separator: "\n") {
                    guard let data = line.data(using: .utf8),
                          let row = try? JSONSerialization.jsonObject(with: data) as? [String: String] else { continue }
                    let receivedPath = row["path"].flatMap { $0.removingPercentEncoding } ?? row["path"]
                    if row["method"] == "GET", receivedPath == path, row["query"] == query { return }
                }
            }
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        throw NSError(domain: "Steep.MessageLinks", code: 6, userInfo: [
            NSLocalizedDescriptionKey: "默认浏览器未请求期望的本机 path/query"
        ])
    }

    private func startLocalHttpFixture() throws {
        let directory = URL(fileURLWithPath: "/private/tmp", isDirectory: true)
        let nonce = UUID().uuidString.lowercased()
        let script = directory.appendingPathComponent("steep-browser-fixture-\(nonce).py")
        let ready = directory.appendingPathComponent("steep-browser-fixture-\(nonce).json")
        let log = directory.appendingPathComponent("steep-browser-fixture-\(nonce).jsonl")
        let source = #"""
            import json, os, sys
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            from urllib.parse import urlsplit
            os.umask(0o077)
            ready_path, log_path = sys.argv[1:3]
            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    parsed = urlsplit(self.path)
                    with open(log_path, 'a', encoding='utf-8') as log:
                        log.write(json.dumps({'method':'GET','path':parsed.path,'query':parsed.query}) + chr(10))
                        log.flush()
                    body = b'<!doctype html><title>Local link fixture</title>'
                    self.send_response(200)
                    self.send_header('Content-Type','text/html; charset=utf-8')
                    self.send_header('Content-Length',str(len(body)))
                    self.send_header('Cache-Control','no-store')
                    self.end_headers()
                    self.wfile.write(body)
                def log_message(self, _format, *args):
                    return
            server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
            server.daemon_threads = True
            with open(ready_path,'w',encoding='utf-8') as ready:
                json.dump({'port':server.server_address[1]},ready)
            server.serve_forever()
            """#
        try source.write(to: script, atomically: true, encoding: .utf8)
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-B", "-u", script.path, ready.path, log.path]
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        try process.run()
        fixtureProcess = process
        fixtureFiles = [script, ready, log]
        for _ in 0..<60 {
            if let data = try? Data(contentsOf: ready),
               let object = try? JSONSerialization.jsonObject(with: data) as? [String: Int],
               let port = object["port"], (1...65535).contains(port) {
                fixturePort = port
                requestLog = log
                return
            }
            if !process.isRunning { break }
            Thread.sleep(forTimeInterval: 0.05)
        }
        stopLocalHttpFixture()
        throw NSError(domain: "Steep.MessageLinks", code: 7, userInfo: [
            NSLocalizedDescriptionKey: "无法启动 127.0.0.1 临时 HTTP 夹具"
        ])
    }

    private func stopLocalHttpFixture() {
        if fixtureProcess?.isRunning == true {
            fixtureProcess?.terminate()
            fixtureProcess?.waitUntilExit()
        }
        for file in fixtureFiles { try? FileManager.default.removeItem(at: file) }
        fixtureFiles.removeAll()
        fixtureProcess = nil
    }

    private func waitFor(_ expression: String) async throws {
        for _ in 0..<60 {
            if try await web.evaluateJavaScript(expression) as? Bool == true { return }
            try await Task.sleep(nanoseconds: 40_000_000)
        }
        throw NSError(domain: "Steep.MessageLinks", code: 2, userInfo: [
            NSLocalizedDescriptionKey: "WKWebView 等待超时：\(expression)"
        ])
    }

    private func saveScreenshot() async throws {
        let image: NSImage = try await withCheckedThrowingContinuation { continuation in
            web.takeSnapshot(with: nil) { image, error in
                if let image { continuation.resume(returning: image) }
                else { continuation.resume(throwing: error ?? CocoaError(.fileWriteUnknown)) }
            }
        }
        guard let representation = image.tiffRepresentation,
              let data = NSBitmapImageRep(data: representation)?.representation(using: .png, properties: [:]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try data.write(to: output.appendingPathComponent("message-links-wk.png"))
    }

    private func read(_ filename: String) throws -> String {
        try String(contentsOf: ui.appendingPathComponent(filename), encoding: .utf8)
    }

    private func js(_ source: String) async throws {
        _ = try await web.evaluateJavaScript(source)
    }

    private func fail(_ error: Error) -> Never {
        stopLocalHttpFixture()
        FileHandle.standardError.write(Data("\(error)\n".utf8))
        exit(1)
    }

    func acceptanceTimeout() -> Never {
        fail(NSError(domain: "Steep.MessageLinks", code: 8, userInfo: [
            NSLocalizedDescriptionKey: "消息链接 WKWebView 验收超时"
        ]))
    }
}

MainActor.assumeIsolated {
    let arguments = CommandLine.arguments
    let browserGetMode = arguments.count == 4 && arguments[3] == "--browser-get"
    guard arguments.count == 3 || browserGetMode else {
        fatalError("参数格式为 UI 目录、截图目录，可选 --browser-get")
    }
    let application = NSApplication.shared
    application.setActivationPolicy(.accessory)
    let delegate = MessageLinksAcceptance(
        ui: URL(fileURLWithPath: arguments[1], isDirectory: true),
        output: URL(fileURLWithPath: arguments[2], isDirectory: true),
        browserGetMode: browserGetMode)
    application.delegate = delegate
    DispatchQueue.main.asyncAfter(deadline: .now() + 90) {
        delegate.acceptanceTimeout()
    }
    withExtendedLifetime(delegate) { application.run() }
}
