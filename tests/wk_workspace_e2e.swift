import AppKit
import WebKit

private struct Fixture: Decodable {
    let url: String
    let ticket: String
    let owner: String
    let phase: String
    let output: String
    let existing: String
    let created: String
    let forbidden: String
    let pm: String
    let settingsCreated: String
    let existingID: String?
    let createdID: String?
}

@MainActor
private final class WorkspaceAcceptance: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    let fixture: Fixture
    let origin: URL
    let web: WKWebView
    let window = NSWindow(contentRect: CGRect(x: 0, y: 0, width: 1280, height: 840),
                          styleMask: [.borderless], backing: .buffered, defer: false)
    private var selections: [(action: String, path: String)]
    private var started = false

    init(_ fixture: Fixture) {
        self.fixture = fixture
        origin = URL(string: fixture.url)!
        switch fixture.phase {
        case "change": selections = [("create", fixture.created), ("bind", fixture.existing), ("bind", fixture.existing)]
        case "restart": selections = [("bind", fixture.pm)]
        case "settings": selections = [("create", fixture.settingsCreated)]
        default: selections = []
        }
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.applicationNameForUserAgent = "SteepNative"
        web = WKWebView(frame: .zero, configuration: config)
        super.init()
        config.userContentController.add(self, name: "steepWorkspace")
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        window.contentView = web
        window.title = "隔离工作区验收"
        window.orderBack(nil)
        web.navigationDelegate = self
        var page = URLComponents(url: origin, resolvingAgainstBaseURL: false)!
        page.path = "/"
        if fixture.phase == "restart" { page.queryItems = [URLQueryItem(name: "panel", value: "workspaces")] }
        page.fragment = "ticket=" + fixture.ticket
        web.load(URLRequest(url: page.url!))
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url
        decisionHandler(url?.scheme == origin.scheme && url?.host == origin.host && url?.port == origin.port
                        ? .allow : .cancel)
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        let frame = message.frameInfo
        guard message.name == "steepWorkspace", frame.isMainFrame,
              frame.securityOrigin.host == origin.host, frame.securityOrigin.port == origin.port,
              message.body as? String == selections.first?.action, let selected = selections.first else {
            fail("收到不匹配的原生选路径请求")
        }
        selections.removeFirst()
        // 只替代 Finder 的选路径操作。写请求使用真实设备 Owner 认证和生产 API。
        Task {
            do {
                var payload = try await ownerPost("api/v2/workspaces/bind", body: [
                    "path": selected.path, "create": selected.action == "create"
                ])
                payload["selectedPath"] = selected.path
                let literal = String(decoding: try JSONSerialization.data(withJSONObject: payload), as: UTF8.self)
                _ = try await js("window.__steepWorkspaces(\(literal)); true")
            } catch {
                fail("原生路径验收失败 · \(error.localizedDescription)")
            }
        }
    }

    private func ownerPost(_ path: String, body: [String: Any]) async throws -> [String: Any] {
        var request = URLRequest(url: origin.appendingPathComponent(path))
        request.httpMethod = "POST"
        request.setValue("Bearer " + fixture.owner, forHTTPHeaderField: "Authorization")
        request.setValue("1", forHTTPHeaderField: "X-Runner-CLI")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, response) = try await URLSession.shared.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200, let payload = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            fail("真实 Owner 请求未返回 200 · \(path) · HTTP \(status)")
        }
        return payload
    }

    private func js(_ source: String) async throws -> Any? {
        do {
            return try await web.evaluateJavaScript(source)
        } catch let error as NSError {
            if let detail = error.userInfo["WKJavaScriptExceptionMessage"] as? String {
                fail("WKWebView 执行验收断言失败 · \(detail)")
            }
            throw error
        }
    }

    private func waitFor(_ condition: String) async throws {
        for _ in 0..<80 {
            if try await js(condition) as? Bool == true { return }
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        let status = try await js("""
            [...document.querySelectorAll('#workspace-manager-error:not([hidden]), .workspace-collab-error:not([hidden]), #settings-body > p.error')]
              .map(item => item.textContent).join(' · ')
            """) ?? ""
        fail("条件未满足 · \(condition) · \(status)")
    }

    private func literal(_ value: String) -> String {
        String(decoding: try! JSONEncoder().encode(value), as: UTF8.self)
    }

    private func click(_ selector: String, startsWith title: String) async throws {
        _ = try await js("""
            (() => {
              const control = Array.from(document.querySelectorAll(\(literal(selector))))
                .find(item => item.textContent.trim().startsWith(\(literal(title))));
              if (!control || control.disabled) throw Error('找不到可用控件');
              control.click();
              return true;
            })()
            """)
    }

    private func managementRow(_ name: String, startsWith title: String) async throws {
        _ = try await js("""
            (() => {
              const row = Array.from(document.querySelectorAll('.workspace-manager-rows li'))
                .find(item => item.querySelector('strong').textContent === \(literal(name)));
              const control = Array.from(row?.querySelectorAll('button') || [])
                .find(item => item.textContent.trim().startsWith(\(literal(title))));
              if (!control || control.disabled) throw Error('找不到项目操作');
              control.click();
              return true;
            })()
            """)
    }

    private func workspace(_ path: String) -> String {
        "workspaceState?.workspaces.find(item => item.path === \(literal(path)))"
    }

    private func snapshot(_ name: String) async throws {
        try await Task.sleep(nanoseconds: 180_000_000)
        let configuration = WKSnapshotConfiguration()
        configuration.snapshotWidth = 1280
        let result = try await web.takeSnapshot(configuration: configuration)
        guard let tiff = result.tiffRepresentation, let bitmap = NSBitmapImageRep(data: tiff),
              let png = bitmap.representation(using: .png, properties: [:]) else {
            fail("无法输出验收截图")
        }
        try png.write(to: URL(fileURLWithPath: fixture.output, isDirectory: true).appendingPathComponent(name))
    }

    private func change() async throws {
        try await waitFor("Boolean(token && csrf && workspaceState?.workspaces.length === 4)")
        try await click("#workspace-manage", startsWith: "管理")
        try await waitFor("document.querySelectorAll('.workspace-manager-rows li').length === 4")
        try await snapshot("01-legacy-manager.png")

        _ = try await js("""
            window.ownerOnlyStatus = null;
            fetch('/api/v2/workspaces/bind', {method:'POST', headers:{
              Authorization:'Bearer ' + token, 'Content-Type':'application/json', 'X-Runner-CSRF':csrf
            }, body:JSON.stringify({path:\(literal(fixture.forbidden)),create:true})})
              .then(response => { window.ownerOnlyStatus = response.status });
            true
            """)
        try await waitFor("window.ownerOnlyStatus === 401")
        try await click("#workspace-manager-actions button", startsWith: "新建空白工作区")
        try await waitFor("Boolean(\(workspace(fixture.created))) && document.querySelectorAll('.workspace-manager-rows li').length === 5")
        guard FileManager.default.fileExists(atPath: fixture.created) else { fail("新建目录未落盘") }
        try await click("#workspace-manager-actions button", startsWith: "绑定已有目录")
        try await waitFor("Boolean(\(workspace(fixture.existing))) && document.querySelectorAll('.workspace-manager-rows li').length === 6")
        guard let id = try await js("\(workspace(fixture.existing)).id") as? String else {
            fail("真实绑定未产生项目 ID")
        }
        try await snapshot("02-created-and-bound.png")

        try await managementRow("已有验收项目", startsWith: "设置")
        try await click("#workspace-manager-detail button", startsWith: "移除绑定")
        try await waitFor("Boolean(\(workspace(fixture.existing))) && document.querySelector('#workspaces-dialog').textContent.includes('原生记录都会保留')")
        try await click("#workspace-manager-detail button", startsWith: "确认移除")
        try await waitFor("!\(workspace(fixture.existing)) && document.querySelectorAll('.workspace-manager-rows li').length === 5")
        guard FileManager.default.fileExists(atPath: fixture.existing + "/保留.md") else { fail("移除改动了磁盘项目") }
        try await click("#workspace-manager-actions button", startsWith: "绑定已有目录")
        try await waitFor("\(workspace(fixture.existing))?.id === \(literal(id))")

        try await managementRow("Primary-Project", startsWith: "设置")
        try await click("#workspace-manager-detail button", startsWith: "移除绑定")
        try await click("#workspace-manager-detail button", startsWith: "确认移除")
        try await waitFor("!workspaceState.workspaces.some(item => item.id === 'pm') && !document.querySelector('.direct-session-project[data-workspace=pm]')")
        try await snapshot("03-pm-unbound.png")
        print("真实 UI 流程通过。网页越权请求被拒绝，新建、绑定、二次确认、重绑及移除 PM 均已执行。")
    }

    private func restart() async throws {
        try await waitFor("Boolean(token && document.querySelector('#workspaces-dialog').open && workspaceState?.workspaces.length === 5)")
        try await waitFor("""
            !workspaceState.workspaces.some(item => item.id === 'pm') &&
            workspaceState.workspaces.some(item => item.id === 'creative') &&
            workspaceState.workspaces.some(item => item.id === 'other') &&
            \(workspace(fixture.existing))?.id === \(literal(fixture.existingID!)) &&
            \(workspace(fixture.created))?.id === \(literal(fixture.createdID!))
            """)
        let note = fixture.pm + "/验收.md"
        _ = try await js("""
            window.pmFileStatus = null;
            request('/v2/files/read?' + new URLSearchParams({path:\(literal(note))}))
              .then(() => { window.pmFileStatus = 200 }, error => { window.pmFileStatus = error.status });
            true
            """)
        try await waitFor("window.pmFileStatus === 409")
        try await snapshot("04-pm-still-unbound-after-restart.png")
        try await click("#workspace-manager-actions button", startsWith: "绑定已有目录")
        try await waitFor("workspaceState.workspaces.some(item => item.id === 'pm') && Boolean(document.querySelector('.direct-session-project[data-workspace=pm]'))")
        _ = try await js("""
            window.pmFileContents = null;
            request('/v2/files/read?' + new URLSearchParams({path:\(literal(note))}))
              .then(data => { window.pmFileContents = data.content });
            true
            """)
        try await waitFor("window.pmFileContents === 'PM 目录原文'")
        try await snapshot("05-pm-restored-after-restart.png")
        print("重启真实 Runner 后 PM 仍已移除，Core 不回退授权。重新绑定恢复原 ID 和文档读取。")
    }

    private func openSettings() async throws {
        try await waitFor("Boolean(token && csrf && workspaceState?.workspaces.length === 6)")
        _ = try await js("document.querySelector('#sidebar-settings').click(); true")
        try await waitFor("""
            !document.querySelector('#settings-panel-roles select') &&
            document.querySelector('#settings-panel-roles')?.textContent.includes('角色目录')
            """)
    }

    private func setPartner(_ role: String) async throws {
        _ = try await js("""
            (() => {
              document.querySelector('[aria-label="编辑' + \(literal(role)) + '"]').click();
              const editor = document.querySelector('.workspace-collab-editor');
              const advanced = editor.querySelector('.workspace-collab-advanced-editor');
              if (advanced.open || editor.textContent.includes('主 Agent 例外')) throw Error('角色高级设置不正确');
              const picker = editor.querySelector('.role-picker');
              const partner = picker.querySelector('[aria-label="默认执行客户端"]');
              if (partner.querySelector('[value=antigravity]')?.textContent !== 'Antigravity CLI') {
                throw Error('搭档选择器没有使用 Antigravity CLI 名称');
              }
              partner.value = 'antigravity';
              partner.dispatchEvent(new Event('change'));
              if (picker.querySelector('[aria-label=本机模型]').value !== 'follow_client' ||
                  !editor.textContent.includes('以只读方式受委派')) {
                throw Error('该角色没有呈现 Antigravity CLI 的实际选择和约束');
              }
              return true;
            })()
            """)
        try await click(".workspace-collab-editor button", startsWith: "保存修改")
        try await waitFor("""
            !document.querySelector('.workspace-collab-editor') &&
            document.querySelector('.workspace-collab-status').textContent === '已保存修改。'
            """)
    }

    private func checkRoleOrder(customName: String? = nil) async throws {
        let names = (["方案搭档", "执行搭档"] + (customName.map{[$0]} ?? [])).joined(separator: "|")
        try await waitFor("""
            [...document.querySelectorAll('.workspace-collab-role-item:is([data-role-id=peer], [data-role-id=execution], [data-role-id=ui]) strong')]
              .map(heading => heading.textContent.trim()).join('|') === \(literal(names))
            """)
    }

    private func partnersReopened() async throws {
        for name in ["方案搭档", "执行搭档"] {
            _ = try await js("document.querySelector('[aria-label=\"编辑' + \(literal(name)) + '\"]').click(); true")
            try await waitFor("""
                document.querySelector('.workspace-collab-editor [aria-label="默认执行客户端"]')?.value === 'antigravity' &&
                document.querySelector('.workspace-collab-editor [aria-label="本机模型"]')?.value === 'follow_client'
                """)
            try await click(".workspace-collab-editor button", startsWith: "放弃")
        }
    }

    private func customRoleName(_ name: String) async throws {
        _ = try await js("""
            (() => {
              const name = document.querySelector('.workspace-collab-editor [aria-label="角色名称"]');
              name.value = \(literal(name));
              name.dispatchEvent(new Event('input', {bubbles:true}));
              name.dispatchEvent(new Event('change', {bubbles:true}));
              return true;
            })()
            """)
    }

    private func customRoleVisible(_ name: String) -> String {
        """
        [...document.querySelectorAll('.workspace-collab-role-item')].some(role =>
          role.querySelector('strong')?.textContent.trim() === \(literal(name)) &&
          role.getAttribute('data-role-id') === 'ui' &&
          role.querySelector('.workspace-collab-role-item-model')?.textContent.includes('DSH') &&
          role.querySelector('img')?.src.startsWith('data:image/png;base64,'))
        """
    }

    private func revealRole(_ name: String) async throws {
        _ = try await js("""
            (() => {
              const role = [...document.querySelectorAll('.workspace-collab-role-item')].find(item =>
                item.querySelector('strong')?.textContent.trim() === \(literal(name)));
              if (!role) throw Error('找不到可截图的搭档角色');
              role.scrollIntoView({block:'center'});
              return true;
            })()
            """)
    }

    private func addAndRenameRole() async throws {
        try await click(".workspace-collab button", startsWith: "新建角色")
        try await customRoleName("UI 搭档")
        _ = try await js("""
            const editor = document.querySelector('.workspace-collab-editor');
            const prompt = editor.querySelector('[aria-label=默认提示词]');
            prompt.value = '关注界面交互';
            prompt.dispatchEvent(new Event('input', {bubbles:true}));
            if (editor.querySelector('[aria-label=调用标识]').placeholder !== 'ui' ||
                editor.querySelector('[aria-label=协作方式], [aria-label=交付物]')) throw Error('角色常用字段意外变化');
            true
            """)
        _ = try await js("""
            const customPicker = document.querySelector('.workspace-collab-editor [aria-label=默认执行客户端]');
            customPicker.value = 'dsh';
            customPicker.dispatchEvent(new Event('change', {bubbles:true}));
            if (document.querySelector('.workspace-collab-binding textarea')) throw Error('新搭档不应附带空白触发表单');
            true
            """)
        _ = try await web.callAsyncJavaScript("""
            const editor = document.querySelector('.workspace-collab-editor');
            const input = editor.querySelector('input[type=file]');
            const canvas = document.createElement('canvas');
            canvas.width = 400; canvas.height = 300;
            const pixels = canvas.getContext('2d');
            pixels.fillStyle = '#408BC5';
            pixels.fillRect(0, 0, canvas.width, canvas.height);
            const typed = new DataTransfer();
            const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg'));
            typed.items.add(new File([blob], 'avatar.jpg', {type:'image/jpeg'}));
            input.files = typed.files;
            input.dispatchEvent(new Event('change', {bubbles:true}));
            for (let n = 0; !editor.querySelector('.workspace-collab-avatar-preview img') && n < 60; n++)
              await new Promise(resolve => setTimeout(resolve, 25));
            if (!editor.querySelector('.workspace-collab-avatar-preview img')) throw Error('不能上传 JPEG 头像');
            return true;
            """, arguments: [:], in: nil, contentWorld: .page)
        try await click(".workspace-collab-editor button", startsWith: "保存修改")
        try await waitFor(customRoleVisible("UI 搭档"))
        try await checkRoleOrder(customName: "UI 搭档")
        _ = try await js("document.querySelector('[aria-label=\"编辑UI 搭档\"]').click(); true")
        try await customRoleName("资料核对搭档")
        try await click(".workspace-collab-editor button", startsWith: "放弃")
        try await waitFor(customRoleVisible("UI 搭档"))
        try await waitFor("!(\(customRoleVisible("资料核对搭档")))")
        _ = try await js("document.querySelector('[aria-label=\"编辑UI 搭档\"]').click(); true")
        try await customRoleName("资料核对搭档")
        try await click(".workspace-collab-editor button", startsWith: "保存修改")
        try await waitFor(customRoleVisible("资料核对搭档"))
        try await checkRoleOrder(customName: "资料核对搭档")
        try await revealRole("资料核对搭档")
        try await snapshot("09a-custom-partner-renamed.png")
    }

    private func removeReopenedRole() async throws {
        try await waitFor(customRoleVisible("资料核对搭档"))
        try await checkRoleOrder(customName: "资料核对搭档")
        try await revealRole("资料核对搭档")
        try await snapshot("11a-custom-partner-reopened.png")
        _ = try await js("document.querySelector('[aria-label=\"编辑资料核对搭档\"]').click(); true")
        try await click(".workspace-collab-editor button", startsWith: "移除角色")
        try await waitFor("!document.querySelector('.workspace-collab-confirm').hidden && ![...document.querySelectorAll('.workspace-collab-confirm button')].find(item => item.textContent === '确认移除').disabled")
        try await click(".workspace-collab-editor button", startsWith: "确认移除")
        try await waitFor("""
            !document.querySelector('[aria-label="编辑资料核对搭档"]') &&
            document.querySelector('.workspace-collab-status').textContent === '已移除角色。'
            """)
        try await partnersReopened()
        try await checkRoleOrder()
        try await revealRole("方案搭档")
        try await snapshot("11b-custom-partner-removed.png")
    }

    private func settingsChange() async throws {
        try await openSettings()
        _ = try await js("document.querySelector('#settings-dialog [data-close]').click(); true")
        _ = try await js("document.querySelector('#workspace-manage').click(); true")
        try await waitFor("document.querySelector('#workspaces-dialog').open")
        try await click("#workspace-manager-actions button", startsWith: "新建空白工作区")
        try await waitFor("workspaceState.workspaces.some(item => item.name === '设置新增项目')")
        try await snapshot("06-settings-folder-added.png")
        try await managementRow("设置新增项目", startsWith: "设置")
        try await click("#workspace-manager-detail button", startsWith: "移除绑定")
        try await click("#workspace-manager-detail button", startsWith: "确认移除")
        try await waitFor("!workspaceState.workspaces.some(item => item.name === '设置新增项目')")
        _ = try await js("document.querySelector('#workspaces-dialog [data-close]').click(); true")
        try await waitFor("!document.querySelector('#workspaces-dialog').open")
        try await snapshot("07-settings-folder-removed.png")

        try await openSettings()
        try await setPartner("方案搭档")
        try await setPartner("执行搭档")
        try await partnersReopened()
        try await snapshot("08-global-role-settings-saved.png")
        try await addAndRenameRole()
        print("真实工作区入口可以增删绑定，全局角色设置保存默认执行者和角色名称。")
    }

    private func settingsReopen() async throws {
        try await openSettings()
        try await partnersReopened()
        try await snapshot("10-global-role-settings-reopened.png")
        try await removeReopenedRole()
        print("重新启动真实 Runner 和 WKWebView 后，全局角色设置从源文件恢复。")
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard !started else { return }
        started = true
        Task {
            do {
                switch fixture.phase {
                case "change": try await change()
                case "restart": try await restart()
                case "settings": try await settingsChange()
                case "settings-reopen": try await settingsReopen()
                default: fail("未识别的验收阶段")
                }
                guard selections.isEmpty else { fail("部分原生选路径操作未执行") }
                NSApplication.shared.terminate(nil)
            } catch {
                fail(error.localizedDescription)
            }
        }
    }

    private func fail(_ reason: String) -> Never {
        FileHandle.standardError.write(Data((reason + "\n").utf8))
        exit(1)
    }
}

try MainActor.assumeIsolated {
    let input = FileHandle.standardInput.readDataToEndOfFile()
    let fixture = try JSONDecoder().decode(Fixture.self, from: input)
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let delegate = WorkspaceAcceptance(fixture)
    app.delegate = delegate
    withExtendedLifetime(delegate) { app.run() }
}
