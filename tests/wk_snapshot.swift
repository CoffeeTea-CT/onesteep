import AppKit
import WebKit

// 只访问本机 Runner。除换取短期会话外，快照窗口禁止所有 HTTP 写请求。
final class Snapshot: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    let destination: URL
    let page: URL
    let document: String
    let window = NSWindow(contentRect: CGRect(x: 0, y: 0, width: 1440, height: 960),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
    let web: WKWebView

    init(ticket: String, port: UInt16, document: String, destination: URL) {
        self.destination = destination
        self.document = document
        self.page = URL(string: "http://127.0.0.1:" + String(port) + "/#ticket=" + ticket)!
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController.addUserScript(WKUserScript(source: """
            const originalFetch = window.fetch.bind(window);
            window.fetch = (url, options) => {
              const target = new URL(url, location.href);
              if (target.origin !== location.origin ||
                  ((options?.method || "GET") !== "GET" &&
                   target.pathname !== "/api/auth/exchange")) {
                return Promise.reject(new Error("只读快照禁止写入"));
              }
              return originalFetch(url, options);
            };
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: config)
        super.init()
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        window.contentView = web
        window.title = "Runner · 只读视觉验收"
        window.center()
        window.orderBack(nil)
        web.navigationDelegate = self
        web.load(URLRequest(url: page))
    }

    @MainActor private func js(_ script: String) async throws -> Any? {
        try await withCheckedThrowingContinuation { continuation in
            web.evaluateJavaScript(script) { value, error in
                if let error { continuation.resume(throwing: error) }
                else { continuation.resume(returning: value) }
            }
        }
    }

    @MainActor private func waitFor(_ expression: String) async throws {
        for _ in 0..<80 {
            if try await js(expression) as? Bool == true { return }
            try await Task.sleep(nanoseconds: 175_000_000)
        }
        throw NSError(domain: "Snapshot", code: 1, userInfo: [NSLocalizedDescriptionKey: expression])
    }

    @MainActor private func save(_ name: String) async throws {
        let image: NSImage = try await withCheckedThrowingContinuation { continuation in
            web.takeSnapshot(with: nil) { image, error in
                if let image { continuation.resume(returning: image) }
                else { continuation.resume(throwing: error ?? NSError(domain: "Snapshot", code: 2)) }
            }
        }
        let bitmap = NSBitmapImageRep(data: image.tiffRepresentation!)!
        try bitmap.representation(using: .png, properties: [:])!.write(to: destination.appendingPathComponent(name))
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        decisionHandler(action.request.url?.host == "127.0.0.1" ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        Task { @MainActor in
            do {
                try await waitFor("document.querySelector('.dsh-effort-trigger')?.textContent.includes('Medium') === true")
                try await waitFor("!!document.querySelector('.dsh-plus-btn') && !!document.querySelector('.effort-popover [role=switch][aria-checked=true]') && !!document.querySelector('.dsh-send-btn')")
                _ = try await js("""
                  if (window.RunnerEditor || document.querySelector('script[src="vendor-editor.js"]') ||
                      performance.getEntriesByType('resource').some(entry => entry.name.endsWith('/vendor-editor.js'))) {
                    throw Error('普通对话首屏读取了编辑器资源');
                  }
                  true
                  """)
                _ = try await js("document.querySelector('.dsh-effort-trigger').click(); true")
                try await waitFor("document.querySelectorAll('.effort-popover:not([hidden]) .dsh-option').length >= 3")
                try await save("01-effort.png")
                _ = try await js("document.querySelector('.dsh-model-trigger').click(); true")
                try await waitFor("Array.from(document.querySelectorAll('.model-popover:not([hidden]) .dsh-segment')).map(n=>n.textContent).join('|') === 'Codex|Claude Code|Antigravity|DSH'")
                try await save("02-models.png")
                _ = try await js("[...document.querySelectorAll('.dsh-segment')].find(n=>n.textContent==='Antigravity').click(); true")
                try await waitFor("document.querySelector('.dsh-model-list').textContent.includes('Gemini 4 Carbon')")
                try await save("03-antigravity.png")
                let encoded = try JSONSerialization.data(withJSONObject: [document])
                let path = String(decoding: encoded, as: UTF8.self)
                _ = try await js("""
                    (() => {
                      document.querySelector('.dsh-segment').click();
                      closeComposerPopover();
                      const view = direct.view;
                      const path = (\(path))[0];
                      view.turns.push({text: '查看工作区文档',
                        reply: '[' + path.split('/').at(-1) + '](<' + path + '>)' + [
                          '', '', '~~~mermaid', 'flowchart LR', 'A[打开文档] --> B[检查内容]', '~~~',
                        ].join(String.fromCharCode(10)), steps: []});
                      renderDirect();
                      document.querySelector('.direct-reply .dsh-file-ref').click();
                      return true;
                    })()
                    """)
                try await waitFor("!!document.querySelector('.doc-prose[contenteditable=true] h1') && !!document.querySelector('.doc-prose blockquote') && !!document.querySelector('.doc-prose table td') && !!document.querySelector('.doc-prose .mermaid-preview svg')")
                try await waitFor("!!document.querySelector('.chat-mermaid svg')")
                _ = try await js("""
                  if (document.querySelectorAll('script[src="vendor-editor.js"]').length !== 1 ||
                      performance.getEntriesByType('resource').filter(entry => entry.name.endsWith('/vendor-editor.js')).length !== 1) {
                    throw Error('Markdown 与 Mermaid 没有共享同一次编辑器加载');
                  }
                  true
                  """)
                try await save("04-document.png")
                _ = try await js("document.querySelector('.doc-mermaid').scrollIntoView({block:'center'}); true")
                try await save("05-document-diagram.png")
                _ = try await js("document.querySelector('.doc-mermaid .diagram-edit').click(); true")
                try await waitFor("!!document.querySelector('.doc-mermaid .diagram-source:not([hidden])')")
                try await save("06-diagram-source.png")
                _ = try await js("""
                    (() => {
                      const host = document.createElement('div');
                      host.style.cssText = 'position:fixed;left:-5000px;width:400px';
                      document.body.append(host);
                      const before = ['# 标题', '', '> 引用', '', '| 名称 | 数量 |', '| --- | --- |',
                        '| 测试 | 1 |', '', '- [x] 任务', '', '~~~mermaid', 'flowchart LR', 'A[源码] --> B[预览]', '~~~'].join(String.fromCharCode(10));
                      const instance = RunnerEditor.create(host, before, () => {});
                      window.editorCheck = {host, instance};
                      instance.commands.setTextSelection(1);
                      instance.commands.insertContent('编辑');
                      if (!instance.getMarkdown().includes('# 编辑标题')) throw Error('标题编辑后未序列化');
                      instance.commands.undo();
                      if (instance.getMarkdown().includes('编辑标题')) throw Error('撤销失败');
                      instance.commands.redo();
                      let cell = 0;
                      instance.state.doc.descendants((node, position) => {
                        if (!cell && node.type.name === 'tableCell') cell = position;
                      });
                      instance.commands.setTextSelection(cell + 2);
                      if (!instance.commands.addRowAfter() || host.querySelectorAll('tr').length !== 3) throw Error('添加表格行失败');
                      if (!host.querySelector('[data-type=taskList] input:checked')) throw Error('任务列表渲染失败');
                      host.querySelector('.diagram-edit').click();
                      const input = host.querySelector('.diagram-source');
                      input.value = 'flowchart LR' + String.fromCharCode(10) + 'A[已修改] --> B[预览]';
                      input.dispatchEvent(new Event('input'));
                      if (!instance.getMarkdown().includes(input.value)) throw Error('Mermaid 源码未写入文档模型');
                      return true;
                    })()
                    """)
                try await waitFor("editorCheck.host.querySelector('.mermaid-preview svg')?.textContent.includes('已修改') === true")
                _ = try await js("editorCheck.instance.destroy(); editorCheck.host.remove(); true")
                print("WebKit 截图、Markdown 表格编辑、撤销重做和 Mermaid 重绘断言全部通过")
                NSApplication.shared.terminate(nil)
            } catch {
                let context = try? await js("document.body.innerText.slice(0,1400)")
                fputs("\(error.localizedDescription)\n\(String(describing: context))\n", stderr)
                exit(1)
            }
        }
    }
}

guard CommandLine.arguments.count == 3,
      let port = UInt16(ProcessInfo.processInfo.environment["RUNNER_SNAPSHOT_PORT"] ?? "8769"), port > 0,
      let ticket = readLine(), !ticket.isEmpty else { exit(2) }
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = Snapshot(ticket: ticket, port: port, document: CommandLine.arguments[1],
                        destination: URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true))
app.delegate = delegate
app.run()
