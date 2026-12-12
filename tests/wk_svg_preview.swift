import AppKit
import WebKit

@MainActor
private final class SVGPreviewAcceptance: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    private let ui: URL
    private let output: URL
    private let inputSVG: URL?
    private let web: WKWebView
    private let window = NSWindow(contentRect: CGRect(x: 80, y: 120, width: 1180, height: 820),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
    private var started = false

    init(ui: URL, output: URL, inputSVG: URL?) {
        self.ui = ui
        self.output = output
        self.inputSVG = inputSVG
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        web = WKWebView(frame: .zero, configuration: configuration)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard !started else { return }
        started = true
        print("SVG WK app setup")
        do {
            let icon = try Data(contentsOf: ui.appendingPathComponent("app-icon.png")).base64EncodedString()
            let css = try read("style.css")
            let roleCSS = try read("role-workflows.css")
            let page = try read("index.html")
                .replacingOccurrences(of: #"<script\b[^>]*>[^<]*</script>"#, with: "", options: .regularExpression)
                .replacingOccurrences(of: #"<link rel="stylesheet" href="style.css">"#,
                                      with: "<style>\(css)</style>")
                .replacingOccurrences(of: #"<link rel="stylesheet" href="role-workflows.css">"#,
                                      with: "<style>\(roleCSS)</style>")
                .replacingOccurrences(of: #"src="app-icon.png""#,
                                      with: "src=\"data:image/png;base64,\(icon)\"")
                .replacingOccurrences(of: "<head>", with: """
                    <head>
                    <meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'">
                    """)
            window.contentView = web
            window.title = "隔离 SVG 预览验收"
            window.orderBack(nil)
            web.navigationDelegate = self
            web.loadHTMLString(page, baseURL: ui)
        } catch { fail(error) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let scheme = action.request.url?.scheme
        print("WK navigation", action.request.url?.absoluteString ?? "(no URL)")
        decisionHandler(scheme == "file" || scheme == "about" ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        fail(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        fail(error)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        print("WK page loaded")
        Task {
            do {
                let scripts = try ["documents.js", "workspace-collaboration.js", "feishu-settings.js",
                                   "direct-context.js", "native-goals.js"].map(read)
                let app = try read("app.js").replacingOccurrences(of: #"\nstart\(\);\s*$"#,
                                                                   with: "", options: .regularExpression)
                _ = try await web.evaluateJavaScript((scripts + [app, "true"]).joined(separator: "\n;"))
                let svg = try inputSVG.map { try String(contentsOf: $0, encoding: .utf8) } ?? syntheticSVG
                let filePath = inputSVG?.standardizedFileURL.path ?? "/fixture/workspace/flow.svg"
                let cwd = inputSVG?.deletingLastPathComponent().standardizedFileURL.path ?? "/fixture/workspace"
                let fileName = inputSVG?.lastPathComponent ?? "flow.svg"
                let evidence = try await web.callAsyncJavaScript(fixture,
                    arguments: ["svg": svg, "filePath": filePath, "cwd": cwd, "fileName": fileName,
                                "actualInput": inputSVG != nil], in: nil, contentWorld: .page)
                print(evidence ?? "无验收回执")
                try await save("svg-expanded-fit.png")
                _ = try await web.evaluateJavaScript("document.querySelector('.dsh-effort-trigger').click(); true")
                try await waitFor("document.querySelector('.effort-popover:not([hidden])') !== null")
                try await save("svg-effort-popover.png")
                _ = try await web.evaluateJavaScript("document.querySelector('.dsh-model-trigger').click(); true")
                try await waitFor("document.querySelector('.model-popover:not([hidden])') !== null")
                try await save("svg-model-popover.png")
                _ = try await web.evaluateJavaScript("document.body.click(); true")
                window.setContentSize(NSSize(width: 980, height: 660))
                try await waitFor("window.innerWidth === 980 && window.innerHeight === 660")
                try await save("svg-980-expanded-message.png")
                let expandedGeometry = try await web.evaluateJavaScript(geometryEvidence) as? String
                print("980 expanded layout \(expandedGeometry ?? "unavailable")")
                _ = try await web.evaluateJavaScript("document.querySelector('#sidebar-toggle').click(); true")
                try await waitFor("document.querySelector('.app-shell').classList.contains('sidebar-collapsed')")
                try await save("svg-980-collapsed-message.png")
                let collapsedGeometry = try await web.evaluateJavaScript(geometryEvidence) as? String
                print("980 collapsed layout \(collapsedGeometry ?? "unavailable")")
                window.setContentSize(NSSize(width: 760, height: 820))
                try await waitFor("window.innerWidth < 800")
                try await save("svg-760-pressure.png")
                _ = try await web.evaluateJavaScript("document.querySelector('.doc-svg-size-toggle').click(); true")
                try await waitFor("document.querySelector('.doc-svg-view.is-full-size') !== null")
                _ = try await web.evaluateJavaScript("document.querySelector('.doc-svg-canvas').scrollTop = 0; true")
                try await save("svg-narrow-original-size-top.png")
                _ = try await web.evaluateJavaScript("Object.assign(document.querySelector('.doc-svg-canvas'), {scrollLeft:240, scrollTop:480}); true")
                try await save("svg-narrow-original-size-scroll.png")
                _ = try await web.evaluateJavaScript("document.querySelector('.doc-source-toggle').click(); true")
                try await waitFor("document.querySelector('.doc-source')?.readOnly === true")
                try await save("svg-source.png")
                _ = try await web.evaluateJavaScript("document.querySelector('.doc-source-toggle').click(); true")
                try await waitFor("document.querySelector('.doc-svg-image')?.naturalWidth > 0")
                try await save("svg-preview-restored.png")
                NSApplication.shared.terminate(nil)
            } catch { fail(error) }
        }
    }

    private func read(_ filename: String) throws -> String {
        try String(contentsOf: ui.appendingPathComponent(filename), encoding: .utf8)
    }

    private func waitFor(_ expression: String) async throws {
        for _ in 0..<100 {
            if try await web.evaluateJavaScript(expression) as? Bool == true { return }
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        throw NSError(domain: "SVGPreviewAcceptance", code: 1,
                      userInfo: [NSLocalizedDescriptionKey: "等待条件超时：\(expression)"])
    }

    private func save(_ filename: String) async throws {
        try await Task.sleep(nanoseconds: 350_000_000)
        let image: NSImage = try await withCheckedThrowingContinuation { continuation in
            web.takeSnapshot(with: nil) { image, error in
                if let image { continuation.resume(returning: image) }
                else { continuation.resume(throwing: error ?? NSError(domain: "SVGPreviewAcceptance", code: 2)) }
            }
        }
        let bitmap = NSBitmapImageRep(data: image.tiffRepresentation!)!
        try bitmap.representation(using: .png, properties: [:])!
            .write(to: output.appendingPathComponent(filename))
    }

    private func fail(_ error: Error) -> Never {
        let detail = (error as NSError).userInfo["WKJavaScriptExceptionMessage"] as? String ?? String(describing: error)
        FileHandle.standardError.write(Data("\(detail)\n".utf8))
        exit(1)
    }

    private let geometryEvidence = """
        (() => {
          const rect = selector => {
            const {left, top, right, bottom} = document.querySelector(selector).getBoundingClientRect();
            return {left, top, right, bottom};
          };
          const composer = rect('.dsh-composer-card');
          const pane = rect('.doc-split-pane');
          return JSON.stringify({width:innerWidth,height:innerHeight,
            sidebarCollapsed:document.querySelector('.app-shell').classList.contains('sidebar-collapsed'),
            composer,pane,composerOverlapsDocuments:composer.left<pane.right && composer.right>pane.left &&
              composer.top<pane.bottom && composer.bottom>pane.top,
            messageVisible:document.querySelector('.direct-reply')?.textContent.includes('退件预报')===true});
        })()
        """

    private let syntheticSVG = """
        <svg xmlns="http://www.w3.org/2000/svg" width="1200" height="1500" viewBox="0 0 1200 1500" font-size="14">
          <rect width="1200" height="1500" fill="#f8fafc"/>
          <rect x="100" y="100" width="380" height="120" rx="16" fill="#dbeafe" stroke="#2563eb" stroke-width="3"/>
          <text x="290" y="165" text-anchor="middle" font-size="28" fill="#172554">流程开始</text>
          <path d="M480 160h200" stroke="#475569" stroke-width="4" marker-end="url(#arrow)"/>
          <rect x="680" y="100" width="420" height="120" rx="16" fill="#dcfce7" stroke="#16a34a" stroke-width="3"/>
          <text x="890" y="165" text-anchor="middle" font-size="28" fill="#14532d">流程结束</text>
          <text x="600" y="800" text-anchor="middle" font-size="18" fill="#475569">中间节点</text>
          <defs><marker id="arrow" markerWidth="10" markerHeight="10" refX="8" refY="3" orient="auto"><path d="M0 0v6l9-3z" fill="#475569"/></marker></defs>
        </svg>
        """

    private let fixture = """
        const relativePath = fileName;
        const calls = [];
        request = async (path, options = {}) => {
          if (path === '/session') return {csrf:'fixture-csrf'};
          if (path === '/v2/models') return {codex:{available:true, default_model:'fixture-model',
            default_effort:'medium', models:[{id:'fixture-model', label:'Fixture', efforts:['medium']}]}};
          if (path === '/v2/workspaces') return {legacy:true, workspaces:[{id:'fixture', name:'SVG Fixture', path:cwd, legacy:true}]};
          if (path === '/v2/state') return {tasks:[], service_ready:true, channels:[]};
          if (path.startsWith('/v2/direct/threads?')) return [];
          if (path === '/v2/direct/mention-targets') return {targets:[]};
          calls.push({path, scope:options.scope, body:options.body || null});
          if (path.startsWith('/v2/files/read?')) {
            const params = new URLSearchParams(path.slice(path.indexOf('?') + 1));
            const requestedPath = params.get('path');
            if (requestedPath !== relativePath && requestedPath !== filePath)
              throw Error('SVG 文件读取路径与本机原文件不符 · ' + path);
            if (requestedPath === relativePath && params.get('cwd') !== cwd)
              throw Error('SVG 相对路径没有使用 cwd · ' + path);
            if (requestedPath === filePath && params.has('cwd'))
              throw Error('SVG 刷新读取意外改写了绝对路径 cwd · ' + path);
            return {path:filePath, name:fileName,
              relative_path:relativePath, content:svg, editable:false,
              sha256:'a'.repeat(64), mtime_ms:1, size_bytes:svg.length};
          }
          throw Error('SVG 预览不应发起额外的文件请求：' + path);
        };
        connectEvents = async () => {};
        workspaceState = {legacy:true, workspaces:[{id:'fixture', name:'SVG Fixture', path:cwd, legacy:true}]};
        await start();
        for (let attempt = 0; attempt < 100 && !document.querySelector('.dsh-model-trigger'); attempt++)
          await new Promise(resolve => setTimeout(resolve, 50));
        if (!document.querySelector('.dsh-model-trigger')) throw Error('直接对话输入栏未初始化');
        const scope = direct.view.grantScope;
        direct.view.turns.push({text:'核对 DemoProject 退件接机主流程',
          reply:'我已核对退件预报、收货校验与上架节点。\\n\\n[' + fileName + '](<' + relativePath + '>)',
          created_at:new Date().toISOString(), steps:[]});
        renderDirect();
        const reference = document.querySelector('.direct-reply .dsh-file-ref');
        if (!reference) throw Error('DemoProject 验收消息没有生成本机 SVG 文件入口');
        reference.click();
        for (let attempt = 0; attempt < 100 && !document.querySelector('.doc-svg-image')?.complete; attempt++)
          await new Promise(resolve => setTimeout(resolve, 50));
        const image = document.querySelector('.doc-svg-image');
        if (!image || !image.complete || image.naturalWidth <= 0 || image.naturalHeight <= 0)
          throw Error('实际 SVG 未按原始比例在惰性图片上下文中解码 · ' + JSON.stringify({complete:image?.complete,width:image?.naturalWidth,height:image?.naturalHeight}));
        if (image.loading !== 'lazy' || image.decoding !== 'async') throw Error('SVG 图片没有启用惰性加载');
        if (image.src.indexOf('data:image/svg+xml;charset=utf-8,') !== 0) throw Error('SVG 没有通过受限图片上下文显示');
        if (document.querySelector('.doc-svg-canvas').querySelector('svg'))
          throw Error('原始 SVG XML 被插入主文档 DOM');
        const parsed = new DOMParser().parseFromString(svg, 'image/svg+xml');
        const expectedWidth = parseFloat(parsed.documentElement.getAttribute('width'));
        const expectedHeight = parseFloat(parsed.documentElement.getAttribute('height'));
        const labels = [...parsed.getElementsByTagName('text')].map(node => node.textContent.trim()).filter(Boolean);
        if (!(expectedWidth > 0) || !(expectedHeight > 0) || labels.length < 2 ||
            parsed.documentElement.getAttribute('font-size') !== '14' ||
            Math.abs(image.naturalWidth / image.naturalHeight - expectedWidth / expectedHeight) > 0.02)
          throw Error('实际 SVG 的原始节点字号或关键节点文本不符合预期');
        if (actualInput && (expectedWidth < 1000 || expectedHeight < 1500 || labels.length < 30 ||
            !labels.some(label => label.includes('退件触发方式')) || !labels.some(label => label.includes('本期新增境外自有仓放行'))))
          throw Error('传入的实际流程图尺寸或关键节点与本次核验样本不符');
        const control = document.querySelector('.doc-source-toggle');
        if (!control || control.hidden || control.textContent.trim() !== '源码') throw Error('只读 SVG 源码入口不可见');
        control.click();
        const source = document.querySelector('.doc-source');
        if (!source || !source.readOnly || source.value !== svg) throw Error('只读源码视图没有保留原文');
        if (document.querySelector('.doc-code-view')) throw Error('源码模式沿用了普通 XML 代码预览，而非现有源码入口');
        control.click();
        if (!document.querySelector('.doc-svg-image') || document.querySelector('.doc-source'))
          throw Error('源码关闭后没有恢复 SVG 图像预览');
        const preview = document.querySelector('.doc-svg-view');
        const canvas = document.querySelector('.doc-svg-canvas');
        const previewImage = document.querySelector('.doc-svg-image');
        if (previewImage.getBoundingClientRect().width > canvas.clientWidth + 1)
          throw Error('默认适配窗口模式没有将图形缩入分栏宽度');
        document.querySelector('.doc-svg-size-toggle').click();
        const fullSize = previewImage.getBoundingClientRect();
        if (!preview.classList.contains('is-full-size') || fullSize.width < expectedWidth - 2 ||
            fullSize.height < expectedHeight - 2 ||
            canvas.scrollWidth <= canvas.clientWidth || canvas.scrollHeight <= canvas.clientHeight)
          throw Error('原尺寸查看没有保留图形自然尺寸和可滚动区域 · ' + JSON.stringify({width:fullSize.width,
            scrollWidth:canvas.scrollWidth,clientWidth:canvas.clientWidth,scrollHeight:canvas.scrollHeight,clientHeight:canvas.clientHeight}));
        canvas.scrollLeft = 240;
        canvas.scrollTop = 480;
        if (canvas.scrollTop < 400 || canvas.scrollLeft < 200)
          throw Error('实际流程图无法在原尺寸查看模式内横向、纵向滚动');
        canvas.scrollLeft = 0;
        canvas.scrollTop = 0;
        document.querySelector('.doc-svg-size-toggle').click();
        if (!calls.length) throw Error('SVG 预览没有通过已授权的文件读取入口');
        const firstQuery = new URL(calls[0].path, 'http://fixture.invalid').searchParams;
        if (calls.some(call => call.scope !== scope) ||
            firstQuery.get('path') !== relativePath || firstQuery.get('cwd') !== cwd ||
            calls.some(call => !call.path.startsWith('/v2/files/read?')))
          throw Error('文件读取没有沿用受授权的范围和工作目录 · ' + JSON.stringify(calls));
        return JSON.stringify({image:{width:previewImage.naturalWidth,height:previewImage.naturalHeight,
          loading:previewImage.loading,decoding:previewImage.decoding},svg_width:expectedWidth,svg_height:expectedHeight,
          node_count:labels.length,labels:labels.slice(0,5),source_font_size:'14px',
          readonly_source:true,raw_xml_in_main_dom:false,native_size_scrollable:true,read_scope:calls[0].scope,
          read_path:calls[0].path});
        """
}

MainActor.assumeIsolated {
    let arguments = CommandLine.arguments
    guard arguments.count == 3 || arguments.count == 4 else { fatalError("需要 UI 目录、截图目录和可选 SVG 夹具路径") }
    let app = NSApplication.shared
    let delegate = SVGPreviewAcceptance(ui: URL(fileURLWithPath: arguments[1], isDirectory: true),
                                        output: URL(fileURLWithPath: arguments[2], isDirectory: true),
                                        inputSVG: arguments.count == 4 ? URL(fileURLWithPath: arguments[3]) : nil)
    app.delegate = delegate
    delegate.applicationDidFinishLaunching(Notification(name: NSApplication.didFinishLaunchingNotification))
    DispatchQueue.global().asyncAfter(deadline: .now() + 30) {
        FileHandle.standardError.write(Data("WKWebView SVG 预览验收超时\n".utf8))
        exit(1)
    }
    withExtendedLifetime(delegate) { app.run() }
}
