import AppKit
import WebKit

private struct WorkflowFixture: Decodable {
    let url: String
    let ticket: String
    let workspace: String
    let rulePath: String
    let output: String
}

@MainActor
private final class WorkflowAcceptance: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    let fixture: WorkflowFixture
    let origin: URL
    let web: WKWebView
    let window = NSWindow(contentRect: CGRect(x: 0, y: 0, width: 1000, height: 730),
                          styleMask: [.borderless], backing: .buffered, defer: false)
    var started = false

    init(_ fixture: WorkflowFixture) {
        self.fixture = fixture
        origin = URL(string: fixture.url)!
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.applicationNameForUserAgent = "SteepNative"
        web = WKWebView(frame: .zero, configuration: configuration)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.contentView = web
        window.title = "工作区流程验收"
        window.orderBack(nil)
        web.navigationDelegate = self
        var url = URLComponents(url: origin, resolvingAgainstBaseURL: false)!
        url.fragment = "ticket=" + fixture.ticket
        web.load(URLRequest(url: url.url!))
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url
        decisionHandler(url?.scheme == origin.scheme && url?.host == origin.host && url?.port == origin.port
                        ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard !started else { return }
        started = true
        Task {
            do {
                try await scenario()
                NSApplication.shared.terminate(nil)
            } catch {
                fail(String(describing: error))
            }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        fail(String(describing: error))
    }

    private func scenario() async throws {
        try await wait("workspaceState?.workspaces?.length === 1")
        try await js("document.querySelector('#workspace-manage').click()")
        try await wait("document.querySelectorAll('.workspace-manager-rows li button').length === 1")
        try await js("document.querySelector('.workspace-manager-rows .workspace-manager-settings').click()")
        try await wait("""
            [...document.querySelectorAll('#workspace-manager-detail .workspace-manager-option')]
              .map(b => b.textContent).join('|') === '默认接单 Agent|分工规则|工作流'
            """)
        try await snapshot("00-workspace-settings.png")
        try await managerButton("默认接单 Agent")
        try await wait("document.querySelector('.workspace-collab-owner-panel')?.textContent.includes('DSH')")
        try await js("document.querySelector('.workspace-collab-owner-panel button').click()")
        try await js("""
            const chooser = document.querySelector('.workspace-collab-owner-panel select');
            chooser.value = 'claude_code';
            chooser.dispatchEvent(new Event('change', {bubbles: true}));
            """)
        try await managerButton("保存修改")
        try await wait("document.querySelector('.workspace-collab-owner-panel')?.textContent.includes('Claude Code')")
        try await snapshot("00a-workspace-owner.png")
        try await managerButton("返回工作区设置")
        try await wait("document.activeElement?.textContent === '默认接单 Agent'")
        try await managerButton("分工规则")
        try await wait("document.querySelector('.workspace-role-rules')?.textContent.includes('此工作区还没有分工规则文件')")
        guard !FileManager.default.fileExists(atPath: fixture.rulePath) else {
            fail("浏览分工规则创建了项目文件")
        }
        try await managerButton("新建分工规则")
        try await js("""
            const rules = document.querySelector('#workspace-role-rules-source');
            rules.value = '# 发布分工\\n\\n当需要复核时，请使用 @role:review。\\n';
            rules.dispatchEvent(new Event('input', {bubbles: true}));
            """)
        try await snapshot("00b-workspace-rules-edit.png")
        try await managerButton("取消")
        try await wait("Boolean(document.querySelector('#workspace-manager-confirmation:not([hidden])'))")
        try await js("document.querySelector('#workspace-manager-confirmation button').click()")
        try await wait("document.querySelector('#workspace-role-rules-source').value.includes('@role:review')")
        try await managerButton("保存")
        try await wait("""
            document.querySelector('.workspace-role-rules-preview h3')?.textContent === '发布分工' &&
            document.querySelector('.workspace-role-rules [role=status]')?.textContent === '分工规则已保存。'
            """)
        try await snapshot("00c-workspace-rules-view.png")
        try await managerButton("编辑")
        try await js("""
            const rules = document.querySelector('#workspace-role-rules-source');
            rules.value += '\\n需要保留的草稿';
            rules.dispatchEvent(new Event('input', {bubbles: true}));
            """)
        let ruleURL = URL(fileURLWithPath: fixture.rulePath)
        let outsideChange = try String(contentsOf: ruleURL, encoding: .utf8) + "\n磁盘独立更新。\n"
        try outsideChange.write(to: ruleURL, atomically: true, encoding: .utf8)
        try await managerButton("保存")
        try await wait("""
            document.querySelector('.workspace-role-rules [role=alert]')?.textContent.includes('草稿还在') &&
            document.querySelector('#workspace-role-rules-source')?.value.endsWith('需要保留的草稿')
            """)
        try await snapshot("00d-workspace-rules-conflict.png")
        try await managerButton("放弃草稿并重新读取")
        try await wait("document.querySelector('.workspace-role-rules-preview')?.textContent.includes('磁盘独立更新')")
        try await managerButton("返回工作区设置")
        try await wait("document.activeElement?.textContent === '分工规则'")
        try await managerButton("工作流")
        try await wait("[...document.querySelectorAll('.role-workflow-content button')].some(b => b.textContent === '新建流程')")
        try await button("新建流程")
        try await js("""
            const fields = document.querySelectorAll('.role-workflow-fields input');
            fields[0].value = '发布复核'; fields[1].value = 'webkit-release';
            fields[2].value = '流程/webkit-release.md';
            const source = document.querySelector('.role-workflow-source');
            source.value = '# 发布复核\\n\\n## 适用条件\\n发布前。\\n\\n## 步骤\\n1. 请使用 ';
            source.setSelectionRange(source.value.length, source.value.length);
            document.querySelector('.role-workflow-role-menu summary').click();
            """)
        try await wait("Boolean(document.querySelector('.role-workflow-role-menu[open]'))")
        try await snapshot("01-workflow-create.png")
        try await button("评审 · @role:review")
        try await wait("document.querySelector('.role-workflow-source').value.endsWith('@role:review')")
        try await managerButton("返回工作区设置")
        try await wait("Boolean(document.querySelector('#workspace-manager-confirmation:not([hidden])'))")
        try await js("document.querySelector('#workspace-manager-confirmation button').click()")
        try await wait("document.querySelector('.role-workflow-source')?.value.endsWith('@role:review')")
        try await button("创建流程")
        try await wait("document.querySelector('.role-workflow-message[role=status]')?.textContent === '流程已创建。'")
        try await js("""
            const source = document.querySelector('.role-workflow-source');
            source.value += '\\n\\n## 交付物\\n复核回执。\\n';
            source.dispatchEvent(new Event('input', {bubbles:true}));
            """)
        try await button("保存流程")
        try await wait("document.querySelector('.role-workflow-message[role=status]')?.textContent === '流程已保存。'")
        try await snapshot("02-workflow-saved.png")
        window.setContentSize(NSSize(width: 520, height: 690))
        try await wait("window.innerWidth <= 522")
        try await wait("""
            (() => {
              const area = document.querySelector('#workspace-manager-body');
              const editor = document.querySelector('.role-workflow-form');
              return editor.scrollWidth <= editor.clientWidth + 2 && area.scrollWidth <= area.clientWidth + 2;
            })()
            """)
        try await snapshot("03-workflow-narrow.png")
        try await button("在对话中使用")
        try await wait("""
            direct.view.workspace === '\(fixture.workspace)' && direct.view.paths.length === 1 &&
            direct.view.paths[0].path.endsWith('/流程/webkit-release.md') &&
            !direct.view.run && !document.querySelector('#workspaces-dialog').open &&
            document.querySelector('.dsh-send-btn').disabled &&
            document.querySelector('.dsh-composer-input').placeholder === '输入要按工作流处理的任务'
            """)
        try await snapshot("04-workflow-draft.png")
        try await js("document.querySelector('#sidebar-toggle').click()")
        try await wait("""
            document.querySelector('#sidebar-toggle').getAttribute('aria-expanded') === 'false' &&
            document.querySelector('.sidebar').getBoundingClientRect().width <= 65
            """)
        try await snapshot("05-workflow-collapsed.png")
        try await js("document.querySelector('#sidebar-settings').click()")
        try await wait("Boolean(document.querySelector('[data-role-id=review].workspace-collab-role-item'))")
        try await wait("""
            document.querySelector('#settings-tab-roles').textContent === '角色' &&
            !document.querySelector('#settings-panel-roles select') &&
            !document.querySelector('#settings-panel-roles').textContent.includes('管理工作区')
            """)
        try await snapshot("06-global-roles-narrow.png")
        window.setContentSize(NSSize(width: 1000, height: 730))
        try await wait("""
            window.innerWidth >= 998 &&
            document.querySelector('.workspace-collab-role-detail').getBoundingClientRect().width > 250
            """)
        try await snapshot("06a-global-roles-wide.png")
        window.setContentSize(NSSize(width: 520, height: 690))
        try await wait("window.innerWidth <= 522")
        try await js("document.querySelector('[data-role-id=review].workspace-collab-role-item').click()")
        try await js("""
            const prompt = document.querySelector('[aria-label="默认提示词"]');
            prompt.value = '注意发布结果。';
            prompt.dispatchEvent(new Event('input', {bubbles:true}));
            """)
        try await settingsButton("保存修改")
        try await wait("document.querySelector('.workspace-collab-status')?.textContent === '已保存修改。'")
        try await js("document.querySelector('[data-role-id=review].workspace-collab-role-item').click()")
        try await js("document.querySelector('.workspace-collab-remove').click()")
        try await settingsButton("确认移除")
        try await wait("document.querySelector('.workspace-collab-error')?.textContent.includes('仍引用 @role:review')")
        try await wait("""
            (() => {
              const bounds = document.querySelector('.workspace-collab-confirm').getBoundingClientRect();
              const pane = document.querySelector('.settings-pane').getBoundingClientRect();
              return bounds.bottom <= pane.bottom + 1;
            })()
            """)
        try await snapshot("07-global-role-edit-narrow.png")
        try await js("document.querySelector('#settings-dialog [data-close]').click()")
        try await js("document.querySelector('#workspace-manage').click()")
        try await wait("Boolean(document.querySelector('.workspace-manager-rows .workspace-manager-settings'))")
        try await js("document.querySelector('.workspace-manager-rows .workspace-manager-settings').click()")
        try await managerButton("分工规则")
        try await wait("""
            (() => {
              const preview = document.querySelector('.workspace-role-rules-preview');
              const area = document.querySelector('#workspace-manager-body');
              return preview?.textContent.includes('磁盘独立更新') && area.scrollWidth <= area.clientWidth + 2;
            })()
            """)
        try await snapshot("08-workspace-rules-narrow.png")
        print("WKWebView 已验证全局角色读写、工作区接单 Agent、分工规则冲突及工作流至对话草稿。模型请求为零。")
    }

    private func button(_ text: String) async throws {
        try await js("[...document.querySelectorAll('.role-workflow-content button')].find(b => b.textContent === '\(text)').click()")
    }

    private func managerButton(_ text: String) async throws {
        try await js("[...document.querySelectorAll('#workspace-manager-detail button')].find(b => b.textContent === '\(text)').click()")
    }

    private func settingsButton(_ text: String) async throws {
        try await js("[...document.querySelectorAll('#settings-panel-roles button')].find(b => b.textContent === '\(text)').click()")
    }

    @discardableResult
    private func js(_ source: String) async throws -> Any? {
        try await web.evaluateJavaScript("(() => { \(source); return true; })()")
    }

    private func wait(_ condition: String) async throws {
        for _ in 0..<100 {
            if (try? await web.evaluateJavaScript(condition)) as? Bool == true { return }
            try await Task.sleep(for: .milliseconds(60))
        }
        fail("等待页面状态超时 · \(condition)")
    }

    private func snapshot(_ name: String) async throws {
        window.displayIfNeeded()
        try await Task.sleep(for: .milliseconds(120))
        let image = try await web.takeSnapshot(configuration: nil)
        guard let tiff = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: tiff),
              let png = bitmap.representation(using: .png, properties: [:]) else { fail("无法生成截图 \(name)") }
        try png.write(to: URL(fileURLWithPath: fixture.output).appendingPathComponent(name))
    }

    private func fail(_ reason: String) -> Never {
        FileHandle.standardError.write(Data((reason + "\n").utf8))
        exit(1)
    }
}

try MainActor.assumeIsolated {
    let input = FileHandle.standardInput.readDataToEndOfFile()
    let fixture = try JSONDecoder().decode(WorkflowFixture.self, from: input)
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let delegate = WorkflowAcceptance(fixture)
    app.delegate = delegate
    withExtendedLifetime(delegate) { app.run() }
}
