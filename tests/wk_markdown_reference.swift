import AppKit
import WebKit

@MainActor
private final class MarkdownReferenceAcceptance: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    private let ui: URL
    private let output: URL
    private let cwd: String
    private let expectedPath: String
    private let web: WKWebView
    private let window = NSWindow(contentRect: CGRect(x: 80, y: 100, width: 1060, height: 720),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
    private var loaded = false

    init(ui: URL, output: URL, cwd: String, expectedPath: String) {
        self.ui = ui
        self.output = output
        self.cwd = cwd
        self.expectedPath = expectedPath
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        web = WKWebView(frame: .zero, configuration: configuration)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            let css = try read("style.css")
            let icon = try Data(contentsOf: ui.appendingPathComponent("app-icon.png")).base64EncodedString()
            let page = try read("index.html")
                .replacingOccurrences(of: #"<script\b[^>]*>[^<]*</script>"#,
                                      with: "", options: .regularExpression)
                .replacingOccurrences(of: #"<link rel="stylesheet" href="style.css">"#,
                                      with: "<style>\(css)</style>")
                .replacingOccurrences(of: #"src="app-icon.png""#,
                                      with: "src=\"data:image/png;base64,\(icon)\"")
            window.contentView = web
            window.title = "隔离 Markdown 文件定位验收"
            window.orderBack(nil)
            web.navigationDelegate = self
            web.loadHTMLString(page, baseURL: ui)
        } catch { fail(error) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url
        decisionHandler(url?.isFileURL == true || url?.scheme == "about" ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard !loaded else { return }
        loaded = true
        Task {
            do {
                let scripts = try ["documents.js", "workspace-collaboration.js", "feishu-settings.js",
                                   "direct-context.js", "native-goals.js"].map(read)
                let app = try read("app.js").replacingOccurrences(of: #"\nstart\(\);\s*$"#,
                                                                   with: "", options: .regularExpression)
                _ = try await web.evaluateJavaScript((scripts + [app, "true"]).joined(separator: "\n;"))
                let fixture = """
                    (() => {
                      const cwd = \(literal(cwd));
                      const expectedPath = \(literal(expectedPath));
                      const filename = 'WMS-8.2.3 接口映射清单.md';
                      window.RunnerEditor = {
                        create(host, content) {
                          host.textContent = content;
                          return {destroy() {}, on() {}};
                        }
                      };
                      direct.view = {workspace:'pm', grantScope:'fixture-scope', thread:{cwd}};
                      window.__fileRequests = [];
                      window.__fileRequest = null;
                      request = async (path, options = {}) => {
                        const url = new URL(path, 'http://fixture.invalid');
                        if (url.pathname !== '/v2/files/read') throw Error('unexpected request ' + path);
                        const record = {
                          path:url.searchParams.get('path'), cwd:url.searchParams.get('cwd'), scope:options.scope
                        };
                        window.__fileRequests.push(record);
                        window.__fileRequest = record;
                        return {path:expectedPath, name:filename,
                          relative_path:expectedPath.startsWith(cwd + '/') ? expectedPath.slice(cwd.length + 1) : expectedPath,
                          content:'# WMS fixture\\n\\n目标附件已打开',
                          editable:true, sha256:'0'.repeat(64), mtime_ms:0};
                      };
                      const reply = [
                        '- **附件 · 方案取舍与范围边界**：[方案取舍与范围边界说明.md](file:///fixture/repo/方案取舍与范围边界说明.md)',
                        '- **新增附件 · 接口映射清单**：[WMS-8.2.3 接口映射清单.md](file:///fixture/repo/WMS-8.2.3%20接口映射清单.md)',
                        '11. **补齐接口映射清单附件** → 已落盘为 `WMS-8.2.3 接口映射清单.md`。',
                      ].join(String.fromCharCode(10));
                      const turn = {text:'定位工作区附件', reply, steps:[], images:[]};
                      document.querySelector('#direct-turns').replaceChildren(directTurn(turn, direct.view));
                      const chips = [...document.querySelectorAll('.direct-reply .dsh-file-ref')];
                      const target = chips.find(chip => chip.dataset.filePath === filename);
                      if (chips.length !== 3 || !target) throw Error('截图中的 Markdown 文件芯片未渲染');
                      if (target.dataset.fileCwd !== cwd) throw Error('文件芯片没有保留原会话 cwd');
                      target.addEventListener('click', event => {
                        window.__wkTrustedFileClick = event.isTrusted;
                      }, {once:true});
                      window.__markdownTargetChip = target;
                      window.__expectedFileRequest = {path:filename, cwd};
                      return true;
                    })()
                    """
                try await js(fixture)
                try await clickTargetChip()
                try await waitFor("window.__fileRequest !== null")
                try await waitFor("document.querySelector('.doc-tab-label')?.textContent.includes('WMS-8.2.3 接口映射清单.md')")
                let evidence = try await web.evaluateJavaScript("""
                    ({trusted:window.__wkTrustedFileClick,
                      request:window.__fileRequest,
                      requests:window.__fileRequests,
                      activeTab:document.querySelector('.doc-tab-label')?.textContent,
                      paneHidden:document.querySelector('.doc-split-pane')?.hidden,
                      content:document.querySelector('.doc-editor')?.textContent,
                      noticeHidden:document.querySelector('#notice')?.hidden})
                    """) as? [String: Any]
                print("WK 文件芯片回执：\(String(describing: evidence))")
                let trusted = (evidence?["trusted"] as? NSNumber)?.boolValue == true
                let paneHidden = (evidence?["paneHidden"] as? NSNumber)?.boolValue ?? true
                let requests = evidence?["requests"] as? [[String: Any]] ?? []
                let clickRequest = requests.first
                guard let evidence,
                      trusted,
                      clickRequest?["path"] as? String == "WMS-8.2.3 接口映射清单.md",
                      clickRequest?["cwd"] as? String == cwd,
                      evidence["activeTab"] as? String == "WMS-8.2.3 接口映射清单.md",
                      !paneHidden,
                      (evidence["content"] as? String)?.contains("目标附件已打开") == true,
                      (evidence["noticeHidden"] as? NSNumber)?.boolValue == true else {
                    throw NSError(domain: "Steep.MarkdownReference", code: 1, userInfo: [
                        NSLocalizedDescriptionKey: "WK 点击没有显示正确附件内容，或文档工作台报错"
                    ])
                }
                try await saveScreenshot()
                print("WKWebView 真实点击通过：\(clickRequest?["path"] as? String ?? "") · \(cwd)；文档面板已打开")
                NSApplication.shared.terminate(nil)
            } catch { fail(error) }
        }
    }

    private func clickTargetChip() async throws {
        _ = try await web.evaluateJavaScript("""
            (() => {
              const target = window.__markdownTargetChip;
              const rect = target?.getBoundingClientRect();
              if (!target || !rect?.width || !rect?.height) throw Error('文件芯片不可见');
              window.__wkTrustedFileClick = false;
              target.scrollIntoView({block:'center'});
              return true;
            })()
            """)
        let point = try await web.evaluateJavaScript("""
            (() => {
              const rect = window.__markdownTargetChip.getBoundingClientRect();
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
        try await waitFor("window.__wkTrustedFileClick === true")
    }

    private func waitFor(_ expression: String) async throws {
        for _ in 0..<80 {
            if try await web.evaluateJavaScript(expression) as? Bool == true { return }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        throw NSError(domain: "Steep.MarkdownReference", code: 2, userInfo: [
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
        try data.write(to: output.appendingPathComponent("markdown-reference-wk.png"))
    }

    private func read(_ filename: String) throws -> String {
        try String(contentsOf: ui.appendingPathComponent(filename), encoding: .utf8)
    }

    private func literal(_ value: String) -> String {
        let data = try! JSONSerialization.data(withJSONObject: [value])
        return String(decoding: data.dropFirst().dropLast(), as: UTF8.self)
    }

    private func js(_ source: String) async throws {
        _ = try await web.evaluateJavaScript(source)
    }

    private func fail(_ error: Error) -> Never {
        FileHandle.standardError.write(Data("\(error)\n".utf8))
        exit(1)
    }
}

MainActor.assumeIsolated {
    let arguments = CommandLine.arguments
    guard arguments.count == 5 else { fatalError("需要 UI 目录、截图目录、会话 cwd 与目标文件路径") }
    let application = NSApplication.shared
    application.setActivationPolicy(.accessory)
    let delegate = MarkdownReferenceAcceptance(
        ui: URL(fileURLWithPath: arguments[1], isDirectory: true),
        output: URL(fileURLWithPath: arguments[2], isDirectory: true),
        cwd: arguments[3], expectedPath: arguments[4])
    application.delegate = delegate
    DispatchQueue.global().asyncAfter(deadline: .now() + 30) {
        FileHandle.standardError.write(Data("Markdown 文件定位 WKWebView 验收超时\n".utf8))
        exit(1)
    }
    withExtendedLifetime(delegate) { application.run() }
}
