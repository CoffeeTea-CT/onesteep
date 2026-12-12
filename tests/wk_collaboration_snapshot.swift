import AppKit
import WebKit

@MainActor
private final class FixtureMentionGrant: NSObject, WKScriptMessageHandlerWithReply {
    var bodies: [String] = []

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard message.frameInfo.isMainFrame, let payload = message.body as? [String: String],
              let scope = payload["scope"], UUID(uuidString: scope) != nil,
              let body = payload["body"] else {
            replyHandler(nil, "夹具只接受带窗口范围和正文的请求")
            return
        }
        bodies.append(body)
        replyHandler("fixture-grant-\(bodies.count)", nil)
    }
}

@MainActor
private final class FixtureFileMenu: NSObject, WKScriptMessageHandler {
    var links: [[String: Any]] = []

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        if message.frameInfo.isMainFrame, let link = message.body as? [String: Any] { links.append(link) }
    }
}

// 使用静态 UI 与内置配置夹具，禁止连接运行时或外部网络。
@MainActor
final class CollaborationSnapshots: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    let destination: URL
    let ui: URL
    let matrix: String
    private let mentionGrant = FixtureMentionGrant()
    private let fileMenu = FixtureFileMenu()
    let window = NSWindow(contentRect: CGRect(x: 0, y: 0, width: 1280, height: 840),
                          styleMask: [.borderless], backing: .buffered, defer: false)
    let web: WKWebView

    init(ui: URL, matrix: String, destination: URL) {
        self.ui = ui
        self.matrix = matrix
        self.destination = destination
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController.addScriptMessageHandler(mentionGrant, contentWorld: .page, name: "steepMentionGrant")
        config.userContentController.add(fileMenu, name: "steepFileMenu")
        config.userContentController.addUserScript(WKUserScript(
            source: "window.fetch = () => Promise.reject(new Error('静态截图禁止网络访问'));",
            injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: config)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            let css = try ["style.css", "role-workflows.css", "direct-library.css", "direct-session-sources.css"].map {
                try String(contentsOf: ui.appendingPathComponent($0), encoding: .utf8)
            }.joined(separator: "\n")
            let icon = try Data(contentsOf: ui.appendingPathComponent("app-icon.png")).base64EncodedString()
            let page = try String(contentsOf: ui.appendingPathComponent("index.html"), encoding: .utf8)
                .replacingOccurrences(of: #"<script\b[^>]*>[^<]*</script>"#, with: "", options: .regularExpression)
                .replacingOccurrences(of: #"<link rel="stylesheet" href="style.css">"#, with: "<style>\(css)</style>")
                .replacingOccurrences(of: #"src="app-icon.png""#, with: "src=\"data:image/png;base64,\(icon)\"")
            window.contentView = web
            window.title = "Steep · 协同设置验收"
            window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
            window.orderBack(nil)
            web.navigationDelegate = self
            web.loadHTMLString(page, baseURL: ui)
        } catch {
            fail(error)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let scheme = action.request.url?.scheme
        decisionHandler(scheme == "file" || scheme == "about" ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        fail(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        fail(error)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        fail(CocoaError(.fileReadUnknown))
    }

    private func js(_ script: String) async throws {
        _ = try await web.evaluateJavaScript(script)
    }

    private func clickFileLink(_ selector: String = ".dsh-file-ref .dsh-file-name", control: Bool = false) async throws {
        let coordinates = try await web.evaluateJavaScript("""
            (() => {
              const rect = document.querySelector('\(selector)').getBoundingClientRect();
              return [rect.left + rect.width / 2, rect.top + rect.height / 2];
            })()
            """) as? [Double]
        guard let coordinates, coordinates.count == 2 else { throw CocoaError(.validationMissingMandatoryProperty) }
        let location = NSPoint(x: coordinates[0], y: web.bounds.height - coordinates[1])
        let flags: NSEvent.ModifierFlags = control ? .control : []
        let down: NSEvent.EventType = control ? .leftMouseDown : .rightMouseDown
        let up: NSEvent.EventType = control ? .leftMouseUp : .rightMouseUp
        for type in [down, up] {
            guard let event = NSEvent.mouseEvent(with: type, location: location, modifierFlags: flags,
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
                eventNumber: 1, clickCount: 1, pressure: type == down ? 1 : 0) else {
                throw CocoaError(.validationMissingMandatoryProperty)
            }
            window.sendEvent(event)
        }
    }

    private func clickButton(_ selector: String) async throws {
        try await js("""
            (() => {
              const button = document.querySelector('\(selector)');
              if (!button) throw Error('找不到目标按钮');
              window.__wkTrustedClick = null;
              button.addEventListener('click', event => { window.__wkTrustedClick = event.isTrusted; }, {once:true});
              return true;
            })()
            """)
        let coordinates = try await web.evaluateJavaScript("""
            (() => {
              const button = document.querySelector('\(selector)');
              if (!button || button.hidden || button.disabled) throw Error('找不到可点击控件');
              const rect = button.getBoundingClientRect();
              return [rect.left + rect.width / 2, rect.top + rect.height / 2];
            })()
            """) as? [Double]
        guard let coordinates, coordinates.count == 2 else { throw CocoaError(.validationMissingMandatoryProperty) }
        let location = NSPoint(x: coordinates[0], y: web.bounds.height - coordinates[1])
        for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
            guard let event = NSEvent.mouseEvent(with: type, location: location, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
                eventNumber: 1, clickCount: 1, pressure: type == .leftMouseDown ? 1 : 0) else {
                throw CocoaError(.validationMissingMandatoryProperty)
            }
            window.sendEvent(event)
        }
        let clicked = try await web.callAsyncJavaScript("""
            for (let frame = 0; frame < 15 && window.__wkTrustedClick === null; frame++)
              await new Promise(done => requestAnimationFrame(done));
            return window.__wkTrustedClick === true;
            """, arguments: [:], in: nil, contentWorld: .page)
        guard clicked as? Bool == true else {
            throw NSError(domain: "Steep.MessageQuote", code: 2, userInfo: [
                NSLocalizedDescriptionKey: "真实鼠标点按未在 15 帧内收到 trusted click"
            ])
        }
    }

    private func waitForQuotedDraft(_ count: Int, selector: String = ".dsh-composer-input") async throws {
        let result = try await web.callAsyncJavaScript("""
            const shelf = document.querySelector(selector).closest('form').querySelector('.composer-quotes');
            for (let frame = 0; frame < 20 && shelf.children.length !== count; frame++)
              await new Promise(done => requestAnimationFrame(done));
            return shelf.children.length === count;
            """, arguments: ["count": count, "selector": selector], in: nil, contentWorld: .page)
        guard result as? Bool == true else { throw CocoaError(.coderInvalidValue) }
    }

    private func openFromFileMenu(_ selector: String) async throws {
        let count = fileMenu.links.count
        try await clickFileLink(selector)
        try await Task.sleep(nanoseconds: 90_000_000)
        guard fileMenu.links.count == count + 1, let id = fileMenu.links.last?["requestId"] as? String,
              UUID(uuidString: id) != nil else { throw CocoaError(.validationMissingMandatoryProperty) }
        try await js("if (!window.__steepOpenFileReference('\(id)')) throw Error('本轮文件菜单无法打开'); true")
        try await Task.sleep(nanoseconds: 110_000_000)
    }

    private func checkMarkdownFileLocation() async throws {
        let vendor = try String(contentsOf: ui.appendingPathComponent("vendor-editor.js"), encoding: .utf8)
        try await js(vendor + "\n;true")
        window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 620), display: true)
        try await js("""
            (() => {
              const lines = ['---', 'title: 验收记录', 'stage: 预览', '---', '# Markdown 验收记录', ''];
              for (let line = 7; line <= 50; line++) {
                const prefix = '第 ' + line + ' 行';
                lines.push(line < 12 ? prefix + ' · ' + 'fixture wrapped paragraph '.repeat(8) : prefix + ' · 验收内容');
              }
              const cwd = '/fixture/repo';
              const path = 'notes/acceptance.md';
              const file = {path:cwd+'/'+path,name:'acceptance.md',relative_path:path,editable:true,
                content:lines.join(String.fromCharCode(10)),sha256:'initial'};
              const readBefore = request;
              window.markdownLocationFixture = {lines, readBefore};
              request = async (endpoint, options) => {
                if (endpoint.startsWith('/v2/files/read?')) return {...file};
                if (endpoint === '/v2/files/write') {
                  Object.assign(file, {content:options.body.content,sha256:'draft'});
                  return {sha256:file.sha256};
                }
                throw Error('Markdown 定位夹具禁止其他请求');
              };
              const view = {grantScope:'acaf5f78-5423-44f2-a70b-b456d118ea52',thread:{cwd}};
              direct.view = view;
              const turn = {text:'验收 Markdown 第 12–15 行',steps:[],reply:'[验收文档 (lines 12–15)]('+path+
                '#L12-L15) · [第 3 行]('+path+'#L3) · [末尾]('+path+'#L999-L1001) · [全文]('+path+')'};
              document.querySelector('#direct-turns').replaceChildren(directTurn(turn,view));
              document.querySelector('[data-file-line-start="12"]').click();
              return true;
            })()
            """)
        try await Task.sleep(nanoseconds: 110_000_000)
        try await js("""
            if (document.querySelector('.doc-prose h1')?.textContent !== 'Markdown 验收记录' || document.querySelector('.doc-source')) {
              throw Error('带行号链接左键仍须打开 Markdown 富文本');
            }
            window.selectedMarkdown = () => {
              const input = document.querySelector('.doc-source');
              return input?.value.slice(input.selectionStart,input.selectionEnd);
            };
            true
            """)
        try await openFromFileMenu("[data-file-line-start=\"12\"]")
        try await js("""
            if (selectedMarkdown() !== [...markdownLocationFixture.lines.slice(11,15), ''].join(String.fromCharCode(10)) ||
                document.activeElement !== document.querySelector('.doc-source') ||
                document.querySelector('.doc-body').scrollTop < 40) throw Error('Markdown 第 12–15 行没有选中并滚入视口');
            true
            """)
        try await snapshot("00b-markdown-selected-lines.png", width: 1280, height: 620)
        try await openFromFileMenu("[data-file-line-start=\"3\"]")
        try await js("""
            if (selectedMarkdown() !== 'stage: 预览' + String.fromCharCode(10)) throw Error('Markdown 第 3 行须含 frontmatter 定位');
            const input = document.querySelector('.doc-source');
            input.value = input.value.replace('第 12 行','草稿第 12 行');
            input.dispatchEvent(new InputEvent('input', {bubbles:true}));
            input.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));
            input.value += '，组合输入';
            markdownLocationFixture.composing = input;
            true
            """)
        try await openFromFileMenu("[data-file-line-start=\"999\"]")
        try await js("""
            if (document.querySelector('.doc-source') !== markdownLocationFixture.composing) throw Error('组合输入被行定位抢占');
            markdownLocationFixture.composing.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));
            true
            """)
        try await Task.sleep(nanoseconds: 120_000_000)
        try await js("""
            if (selectedMarkdown() !== '第 50 行 · 验收内容，组合输入' || !document.querySelector('.doc-source').value.includes('草稿第 12 行')) {
              throw Error('越界范围应夹紧到末行，定位需保留原草稿及组合输入');
            }
            true
            """)
        try await openFromFileMenu(".dsh-file-ref:not([data-file-line-start])")
        try await js("""
            if (!document.querySelector('.doc-prose h1') || document.querySelector('.doc-source') ||
                !document.querySelector('.doc-prose').textContent.includes('草稿第 12 行')) {
              throw Error('无行号 Markdown 仍须使用富文本并保留草稿');
            }
            document.querySelector('[aria-label="收起分栏"]').click();
            request = markdownLocationFixture.readBefore;
            document.querySelector('#direct-turns').replaceChildren();
            direct.view = null;
            true
            """)
        window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
    }

    private func checkAttachmentLinks() async throws {
        try await js("""
            (() => {
              window.attachmentFixture = {workspaceState, catalog:direct.catalog, request, posted:[]};
              workspaceState = {legacy:false,workspaces:[{id:'fixture',name:'附件验收',path:'/fixture/attachments'}]};
              direct.catalog = {codex:{available:true,default_model:'fixture',models:[{id:'fixture',efforts:[]}]}};
              request = async (path, options) => {
                if (path === '/v2/direct/send') {
                  attachmentFixture.posted = options.body.context_paths.map(item=>item.path);
                  return {run_id:'fixture-attachments'};
                }
                throw Error('附件夹具禁止其他请求');
              };
              openNewDirect();
              const root = '/fixture/attachments/';
              const image = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aQxkAAAAASUVORK5CYII=';
              direct.view.paths = [
                {path:root+'image.png',name:'image.png',kind:'file',preview:image},
                {path:root+'archive.zip',name:'archive.zip',kind:'file'},
                {path:root+'folder',name:'folder',kind:'dir'},
                {path:root+'remove.zip',name:'remove.zip',kind:'file'},
              ];
              direct.view.text = '核对本机附件';
              renderDirect();
              const remove = document.querySelector('[data-file-path$="/remove.zip"] + button');
              if (!remove || remove.closest('[data-file-path]')) throw Error('移除按钮不应属于文件菜单节点');
              remove.click();
              if (direct.view.paths.length !== 3) throw Error('移除附件按钮不再工作');
              return true;
            })()
            """)
        let initialCount = fileMenu.links.count
        for name in ["image.png", "archive.zip", "folder"] {
            try await clickFileLink("#direct-composer [data-file-path$=\"/\(name)\"]")
            try await Task.sleep(nanoseconds: 85_000_000)
        }
        try await snapshot("00a-attachment-file-links.png", width: 1280, height: 840)
        try await js("document.querySelector('.dsh-send-btn').click(); true")
        try await Task.sleep(nanoseconds: 150_000_000)
        try await js("""
            if (attachmentFixture.posted.join(',') !== ['/fixture/attachments/image.png',
                '/fixture/attachments/archive.zip','/fixture/attachments/folder'].join(',') ||
                document.querySelectorAll('#direct-turns [data-file-path]').length !== 3) {
              throw Error('发送后的图片、ZIP 与目录必须继续带有实际路径');
            }
            true
            """)
        try await clickFileLink("#direct-turns [data-file-path$=\"/image.png\"]")
        try await Task.sleep(nanoseconds: 100_000_000)
        let actualPaths = fileMenu.links.dropFirst(initialCount).compactMap { $0["path"] as? String }
        let expectedPaths = ["image.png", "archive.zip", "folder", "image.png"].map { "/fixture/attachments/" + $0 }
        guard actualPaths == expectedPaths else { throw NSError(domain: "FixtureFileMenu", code: 2,
            userInfo: [NSLocalizedDescriptionKey: "附件真实右键路径不匹配：\(actualPaths)"]) }
        try await js("""
            document.querySelector('#direct-turns .material-image').click();
            if (!document.querySelector('#image-dialog').open) throw Error('图片左键预览不再工作');
            document.querySelector('#image-dialog').close();
            workspaceState = attachmentFixture.workspaceState;
            direct.catalog = attachmentFixture.catalog;
            request = attachmentFixture.request;
            direct.runs.delete(direct.view.run);
            direct.view = null;
            document.querySelector('#direct-turns').replaceChildren();
            document.querySelector('#direct-composer').replaceChildren();
            true
            """)
    }

    private func checkFileLink() async throws {
        try await js("""
            (() => {
              const fixturePath = 'src/Foo (demo).ts';
              const scope = '3d42776e-035a-455c-abe1-13b93e80b1b1';
              const cwd = '/fixture/repo';
              const view = {grantScope:scope, thread:{cwd}};
              direct.view = view;
              const turn = {text:'查看代码片段',steps:[],reply:'[源文件](<' + fixturePath + '#L12-L15>) · [网页](https://example.com/tmp/link.md)'};
              document.querySelector('#direct-turns').replaceChildren(directTurn(turn, view));
              const chip = document.querySelector('.dsh-file-ref');
              const web = document.querySelector('.dsh-ext-link');
              if (!chip || chip.dataset.filePath !== fixturePath || chip.dataset.fileCwd !== cwd ||
                  chip.dataset.fileScope !== scope || chip.dataset.fileLineStart !== '12' || chip.dataset.fileLineEnd !== '15' ||
                  web.matches('[data-file-path]')) throw Error('文件链接没有保留精确路径、来源和行号');
              const synthetic = new MouseEvent('contextmenu', {button:2,cancelable:true,bubbles:true});
              if (!chip.dispatchEvent(synthetic) || synthetic.defaultPrevented) throw Error('合成右键不得屏蔽系统默认菜单');
              request = async (path, options) => {
                const url = new URL(path,'http://fixture');
                if (url.pathname !== '/v2/files/read' || url.searchParams.get('path') !== fixturePath ||
                    url.searchParams.get('cwd') !== cwd || options.scope !== scope) throw Error('左键不应变更文件读请求');
                return {path:cwd + '/' + fixturePath,relative_path:fixturePath,name:'Foo (demo).ts',
                  content:Array.from({length:25}, (_,i) => 'const line' + (i+1) + ' = ' + (i+1) + ';').join(String.fromCharCode(10)),
                  sha256:'same',editable:true};
              };
              return true;
            })()
            """)
        try await clickFileLink()
        try await Task.sleep(nanoseconds: 150_000_000)
        try await clickFileLink(control: true)
        try await Task.sleep(nanoseconds: 150_000_000)
        guard fileMenu.links.count == 2, fileMenu.links.allSatisfy({
            $0["path"] as? String == "src/Foo (demo).ts" && $0["cwd"] as? String == "/fixture/repo" &&
            $0["scope"] as? String == "3d42776e-035a-455c-abe1-13b93e80b1b1" &&
            $0["lineStart"] as? Int == 12 && $0["lineEnd"] as? Int == 15
        }), let olderId = fileMenu.links.first?["requestId"] as? String, UUID(uuidString: olderId) != nil,
            let requestId = fileMenu.links.last?["requestId"] as? String, UUID(uuidString: requestId) != nil,
            olderId != requestId else { throw NSError(domain: "FixtureFileMenu", code: 1,
            userInfo: [NSLocalizedDescriptionKey: "真实右键和 Control-click 应只各发一次文件菜单请求，实际 \(fileMenu.links)"]) }
        try await js("""
            if (document.querySelector('.doc-split-pane:not([hidden])') ||
                window.__steepOpenFileReference('\(olderId)') ||
                !window.__steepOpenFileReference('\(requestId)') ||
                window.__steepOpenFileReference('\(requestId)')) {
              throw Error('原生打开操作只能使用当前右键目标一次，点击右键本身不打开预览');
            }
            true
            """)
        try await Task.sleep(nanoseconds: 120_000_000)
        try await js("""
            if ([...document.querySelectorAll('.doc-code-line.is-target-line')].map(row=>row.dataset.line).join(',') !== '12,13,14,15') {
              throw Error('原生菜单的打开操作须高亮完整行范围');
            }
            document.querySelector('[aria-label="收起分栏"]').click();
            document.querySelector('.dsh-file-ref').click();
            true
            """)
        try await Task.sleep(nanoseconds: 100_000_000)
        try await js("""
            if (!document.querySelector('.doc-split-pane:not([hidden])') ||
                [...document.querySelectorAll('.doc-code-line.is-target-line')].map(row=>row.dataset.line).join(',') !== '12,13,14,15') {
              throw Error('左键仍须照原行为打开并高亮完整行范围');
            }
            true
            """)
        try await snapshot("00-file-link-range.png", width: 1280, height: 840)
        try await js("""
            document.querySelector('[aria-label="收起分栏"]').click();
            document.querySelector('#direct-turns').replaceChildren();
            direct.view = null;
            true
            """)
    }

    private func setPartnerDraft(_ agent: String, model: String = "", effort: String = "") async throws {
        try await js("""
            (() => {
              const editor = document.querySelector('.workspace-collab-editor');
              const advanced = editor.querySelector('.workspace-collab-advanced-editor');
              advanced.open = true;
              const controls = editor.querySelectorAll('.role-picker select, .workspace-collab-default-advanced select');
              for (const [index, value] of ['\(agent)','\(model)','\(effort)'].entries()) {
                if (!value) continue;
                controls[index].value = value;
                if (controls[index].value !== value) throw Error('夹具缺少所选搭档参数');
                controls[index].dispatchEvent(new Event('change', {bubbles:true}));
              }
              return true;
            })()
            """)
    }

    private func checkRoleAvatar() async throws {
        _ = try await web.callAsyncJavaScript("""
            const editor = document.querySelector('.workspace-collab-editor');
            const input = editor.querySelector('input[type=file]');
            const button = label => [...editor.querySelectorAll('button')].find(item => item.textContent === label);
            const pause = () => new Promise(resolve => setTimeout(resolve, 25));
            async function choose(file) {
              const transfer = new DataTransfer();
              transfer.items.add(file);
              input.files = transfer.files;
              input.dispatchEvent(new Event('change', {bubbles:true}));
              const status = editor.querySelector('.workspace-collab-avatar-status');
              for (let n = 0; status.textContent.includes('正在处理') && n < 60; n++) await pause();
              if (status.textContent.includes('正在处理')) throw Error('头像处理超时');
              return status.textContent;
            }
            const canvas = document.createElement('canvas');
            canvas.width = 1600; canvas.height = 1100;
            const ctx = canvas.getContext('2d');
            const frame = ctx.createImageData(canvas.width, canvas.height);
            let random = 12345;
            for (let n = 0; n < frame.data.length; n += 4) {
              random = Math.imul(1664525, random) + 1013904223;
              frame.data[n] = random >>> 24;
              frame.data[n + 1] = random >>> 16;
              frame.data[n + 2] = random >>> 8;
              frame.data[n + 3] = 255;
            }
            ctx.putImageData(frame, 0, 0);
            const large = await new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
            if (!large || large.size < 1024 * 1024) throw Error('头像夹具不是大尺寸图');
            const avatar = () => editor.querySelector('.workspace-collab-avatar-preview img');
            const upload = await choose(new File([large], 'large.png', {type:'image/png'}));
            if (upload || !avatar()) throw Error('大尺寸头像选取失败: ' + upload);
            const first = avatar().src;
            const bytes = atob(first.split(',')[1]);
            if (first.indexOf('data:image/png;base64,') !== 0 || bytes.length > 32768 ||
                bytes.charCodeAt(19) !== 96 || bytes.charCodeAt(23) !== 96) throw Error('头像未压成 96px PNG');
            const refusal = await choose(new File(['<svg xmlns="http://www.w3.org/2000/svg"></svg>'], 'pretend.png', {type:'image/png'}));
            if (!refusal.includes('请选择') || avatar()?.src !== first) throw Error('伪装 SVG 改动了头像');
            ctx.fillStyle = '#5F88C0';
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            const replacement = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg'));
            const replaced = await choose(new File([replacement], 'replacement.jpg', {type:'image/jpeg'}));
            if (replaced || avatar()?.src === first || !avatar()) throw Error('替换头像失败: ' + replaced);
            button('移除头像').click();
            if (avatar() || !editor.querySelector('.workspace-role-avatar-placeholder')) throw Error('移除未恢复自然占位');
            if (await choose(new File([replacement], 'replacement.jpg', {type:'image/jpeg'}))) throw Error('再次选择头像失败');
            return true;
            """, arguments: [:], in: nil, contentWorld: .page)
    }

    private func checkEditorActions(canSave: Bool) async throws {
        try await js("""
            (() => {
              const editor = document.querySelector('.workspace-collab-editor');
              const actions = [...editor.querySelectorAll('button')];
              const save = actions.find(button => button.textContent.trim() === '保存修改');
              const discard = actions.find(button => button.textContent.trim() === '放弃');
              if (!save || !discard || save.disabled === \(canSave) || discard.disabled ||
                  !editor.textContent.includes('默认执行者')) {
                throw Error('主 Agent 或保存操作状态不符合预期');
              }
              save.parentElement.scrollIntoView({block:'nearest'});
              const a = save.getBoundingClientRect(), b = discard.getBoundingClientRect();
              const viewport = editor.closest('.settings-pane').getBoundingClientRect();
              if (Math.abs(a.width - 80) > 0.5 || Math.abs(a.height - 32) > 0.5 ||
                  Math.abs(a.width - b.width) > 0.5 ||
                  Math.abs(a.height - b.height) > 0.5 ||
                  Math.abs((a.top + a.height / 2) - (b.top + b.height / 2)) > 0.5) {
                throw Error('保存与放弃的尺寸或垂直中心不一致: ' + JSON.stringify([a, b]));
              }
              if ([a,b].some(rect => rect.top < viewport.top - 0.5 || rect.bottom > viewport.bottom + 0.5)) {
                throw Error('保存与放弃落在设置滚动可见区之外: ' + JSON.stringify([viewport, a, b]));
              }
              return true;
            })()
            """)
    }

    private func checkCreateRoleWhileEditing(role: String, width: Int, height: Int) async throws {
        try await js("""
            (() => {
              const panel = document.querySelector('#workspace-roles');
              const form = () => panel.querySelector('.workspace-collab-editor');
              const name = () => form()?.querySelector('[aria-label="角色名称"]');
              const action = label => [...form().querySelectorAll('button')].find(node => node.textContent === label);
              const chooseExisting = () => panel.querySelector('[aria-label="编辑\(role)"]').click();
              const add = () => [...panel.querySelectorAll('.workspace-collab-add-role')]
                .find(node => node.getClientRects().length);
              chooseExisting();
              if (add().disabled) throw Error('未修改的角色应可直接新建');
              add().click();
              if (name()?.value !== '' || form().querySelector('[aria-label="调用标识"]').value !== '') {
                throw Error('未修改时没有打开空白新建表单');
              }
              const blank = form();
              add().click();
              if (form() !== blank || document.activeElement !== name()) throw Error('重复新建应聚焦当前表单');
              action('放弃').click();
              chooseExisting();
              name().value = '角色新建夹具草稿';
              name().dispatchEvent(new Event('input', {bubbles:true}));
              add().click();
              const decision = form().querySelector('.workspace-collab-create-decision');
              const pane = decision.closest('.settings-pane').getBoundingClientRect();
              const bounds = decision.getBoundingClientRect();
              if (decision.hidden || document.activeElement !== action('继续编辑') ||
                  bounds.top < pane.top - 1 || bounds.bottom > pane.bottom + 1) {
                throw Error('未保存选择应完整可见并聚焦继续编辑 ' +
                  JSON.stringify({hidden:decision.hidden, focus:document.activeElement?.textContent, pane, bounds}));
              }
              return true;
            })()
            """)
        try await snapshot("settings-create-role-decision-\(width).png", width: width, height: height)
        _ = try await web.callAsyncJavaScript("""
            const panel = document.querySelector('#workspace-roles');
            const form = () => panel.querySelector('.workspace-collab-editor');
            const name = () => form()?.querySelector('[aria-label="角色名称"]');
            const action = label => [...form().querySelectorAll('button')].find(node => node.textContent === label);
            const add = () => [...panel.querySelectorAll('.workspace-collab-add-role')]
              .find(node => node.getClientRects().length);
            const original = form();
            const decision = original.querySelector('.workspace-collab-create-decision');
            action('继续编辑').click();
            if (!decision.hidden || form() !== original || name()?.value !== '角色新建夹具草稿') {
              throw Error('继续编辑应保留原表单');
            }
            add().click();
            try {
              let rejectSave;
              window.fixtureRoleCreateWrite = () => new Promise((resolve, reject) => { rejectSave = reject; });
              action('保存并新建').click();
              if (!rejectSave || !add().disabled || !action('放弃并新建').disabled) throw Error('写入期间可重复新建');
              rejectSave(new Error('夹具写入失败'));
              for (let n = 0; add().disabled && n < 8; n++) await Promise.resolve();
              if (form() !== original || name()?.value !== '角色新建夹具草稿' ||
                  !original.querySelector('.workspace-collab-error').textContent.includes('夹具写入失败')) {
                throw Error('保存失败应保留原草稿');
              }
            } finally { delete window.fixtureRoleCreateWrite; }
            action('放弃并新建').click();
            if (form() === original || name()?.value !== '' || !panel.querySelector('[aria-label="编辑\(role)"]')) {
              throw Error('放弃当前草稿后应进入新建，原角色名称应保留');
            }
            action('放弃').click();
            return true;
            """, arguments: [:], in: nil, contentWorld: .page)
    }

    private func save(_ name: String, width: Int = 1280, height: Int = 840,
                      tab: String = "roles", editor: Bool = false,
                      sidebarCollapsed: Bool = false) async throws {
        try await Task.sleep(nanoseconds: 300_000_000)
        try await js("""
            (() => {
              const modal = document.querySelector('#settings-dialog');
              const rect = modal.getBoundingClientRect();
              const pane = modal.querySelector('.settings-pane');
              const nav = modal.querySelector('.settings-nav');
              const visible = modal.querySelector('.settings-tab-panel:not([hidden])');
              if (innerWidth !== \(width) || innerHeight !== \(height) || !modal.open ||
                  Math.abs((window.innerWidth - rect.right) - rect.left) > 2 ||
                  Math.abs((window.innerHeight - rect.bottom) - rect.top) > 2 ||
                  Math.abs(rect.width - \(width <= 680 ? width - 20 : min(860, width - 40))) > 1 ||
                  Math.abs(rect.height - \(width <= 680 ? 680 : 650)) > 1) {
                throw Error(`设置弹窗尺寸或位置错误: vp=${innerWidth}x${innerHeight} rect=${JSON.stringify(rect)}`);
              }
              if ([modal, modal.querySelector('#settings-body'), pane].some(node => node.scrollWidth > node.clientWidth) ||
                  getComputedStyle(modal).backgroundColor === 'rgba(0, 0, 0, 0)') throw Error('设置弹窗溢出或透明');
              if (nav.querySelectorAll('[role=tab]').length !== 4 ||
                  nav.querySelector('[aria-selected=true]').id !== 'settings-tab-\(tab)' ||
                  visible?.id !== 'settings-panel-\(tab)' ||
                  getComputedStyle(nav).flexDirection !== '\(width <= 680 ? "row" : "column")' ||
                  document.querySelector('.app-shell').classList.contains('sidebar-collapsed') !== \(sidebarCollapsed)) {
                throw Error('设置页签布局或侧栏状态错误');
              }
              if (Array.from(modal.querySelectorAll('.settings-tab-panel[hidden]')).some(panel =>
                  getComputedStyle(panel).display !== 'none')) throw Error('非活动页签仍然显示');
              const panel = modal.querySelector('.workspace-collab');
              if (!panel.textContent.includes('角色目录') || panel.textContent.includes('管理工作区') ||
                  panel.querySelectorAll('.workspace-collab-editor').length !== \(editor ? 1 : 0)) {
                throw Error('全局角色目录或编辑器不符合预期');
              }
              if ('\(tab)' === 'roles') {
                if (panel.textContent.includes('主 Agent 例外')) throw Error('角色库展示了工作区分工');
                const directory = panel.querySelector('.workspace-collab-directory');
                const detail = panel.querySelector('.workspace-collab-role-detail');
                const list = directory?.querySelectorAll('.workspace-collab-role-item');
                if (!directory || !detail || !list.length ||
                    [...list].some(item => item.scrollWidth > item.clientWidth + 2) ||
                    (\(width > 680) && directory.getBoundingClientRect().right > detail.getBoundingClientRect().left + .5)) {
                  throw Error('角色目录或详情的横向布局异常');
                }
                if (\(editor)) {
                  const form = panel.querySelector('.workspace-collab-editor');
                  const effort = form.querySelector('.workspace-collab-default-editor [aria-label="思考档位"]');
                  const prompt = form.querySelector('[aria-label="默认提示词"]');
                  if (effort || !prompt || !form.querySelector('.workspace-collab-default-advanced [aria-label="思考档位"]') ||
                      form.querySelector('[aria-label="协作方式"], [aria-label="交付物"]')) {
                    throw Error('角色常用字段或高级设置超出约定');
                  }
                }
                if (\(width <= 680) && (\(editor) ?
                    getComputedStyle(directory).display !== 'none' || getComputedStyle(detail).display === 'none' :
                    getComputedStyle(detail).display !== 'none' || getComputedStyle(directory).display === 'none')) {
                  throw Error('窄窗应只显示角色目录或编辑详情');
                }
              }
              return true;
            })()
            """)
        try await snapshot(name, width: width, height: height)
    }

    @discardableResult
    private func snapshot(_ name: String, width: Int, height: Int) async throws -> NSBitmapImageRep {
        let configuration = WKSnapshotConfiguration()
        configuration.rect = CGRect(x: 0, y: 0, width: width, height: height)
        configuration.snapshotWidth = NSNumber(value: width)
        let image = try await web.takeSnapshot(configuration: configuration)
        guard let tiff = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: tiff),
              let pixels = bitmap.cgImage else {
            throw CocoaError(.fileWriteUnknown)
        }
        let output: NSBitmapImageRep
        if pixels.width == width && pixels.height == height {
            output = bitmap
        } else {
            guard let canvas = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
                                         bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                         bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
                throw CocoaError(.fileWriteUnknown)
            }
            canvas.interpolationQuality = .high
            canvas.draw(pixels, in: CGRect(x: 0, y: 0, width: width, height: height))
            guard let resized = canvas.makeImage() else { throw CocoaError(.fileWriteUnknown) }
            output = NSBitmapImageRep(cgImage: resized)
        }
        guard let png = output.representation(using: .png, properties: [:]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try png.write(to: destination.appendingPathComponent(name))
        return output
    }

    private func checkReplySelection() async throws {
        try await js("""
            bindReplySelection();
            const selectionFixture = el('article', 'direct-agent',
              markdown('**我来测。**所选文字，首行。以下是自动折行的正文，接着选取所选文字的选区。这是结尾。', true, '/tmp'));
            selectionFixture.style.cssText = 'position:fixed;left:0;top:0;width:290px;padding:10px;background:white;z-index:10000';
            const swatch = document.createElement('i');
            swatch.style.cssText = 'position:absolute;top:0;left:0;width:2px;height:2px;background:var(--primary-soft)';
            selectionFixture.append(swatch);
            document.body.append(selectionFixture);
            true
            """)
        for (index, state) in ["first", "wrapped", "across"].enumerated() {
            let result = try await web.callAsyncJavaScript("""
                const prose = selectionFixture.querySelector('.prose');
                const text = prose.querySelector('p').lastChild;
                const phrase = '所选文字';
                const first = text.data.indexOf(phrase), last = text.data.lastIndexOf(phrase);
                const r = new Range();
                r.setStart(text, state === 'wrapped' ? last : first);
                r.setEnd(text, (state === 'first' ? first : last) + phrase.length);
                const s = getSelection(); s.removeAllRanges(); s.addRange(r);
                await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
                const rects = [...r.getClientRects()].filter(rect => rect.width);
                if (s.toString() !== text.data.slice(r.startOffset, r.endOffset) ||
                    getComputedStyle(prose).lineHeight !== '24px' ||
                    (state === 'across' && rects.length < 2)) throw Error('回复选区、原文或行距发生偏移');
                return rects.map(rect => [rect.left, rect.right, rect.top, rect.bottom]);
                """, arguments: ["state": state], in: nil, contentWorld: .page)
            let bitmap = try await snapshot("00-selection-\(index)-\(state).png", width: 290, height: 110)
            guard let rects = result as? [[Double]], !rects.isEmpty,
                  let swatch = bitmap.colorAt(x: 0, y: 0)?.usingColorSpace(.deviceRGB) else { throw CocoaError(.coderReadCorrupt) }
            for rect in rects {
                let left = Int(ceil(rect[0])), right = Int(floor(rect[1]))
                let top = Int(round(rect[2])), bottom = Int(round(rect[3]))
                let rows = (top-3..<bottom+3).filter { y in
                    // Scaling to CSS pixels can blend the edge row slightly with white.
                    (left..<right).contains { x in
                        guard let pixel = bitmap.colorAt(x: x, y: y)?.usingColorSpace(.deviceRGB) else { return false }
                        let tolerance: CGFloat = 4.0 / 255
                        return abs(pixel.redComponent - swatch.redComponent) <= tolerance &&
                            abs(pixel.greenComponent - swatch.greenComponent) <= tolerance &&
                            abs(pixel.blueComponent - swatch.blueComponent) <= tolerance
                    }
                }
                guard rows.first == top, rows.last == bottom - 1 else {
                    throw NSError(domain: "Steep.ReplySelection", code: 1, userInfo: [
                        NSLocalizedDescriptionKey: "\(state) 选区应覆盖 \(top)..<\(bottom)，实际为 \(rows)"
                    ])
                }
            }
        }
        _ = try await web.callAsyncJavaScript("""
            getSelection().removeAllRanges();
            await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
            if (selectionFixture.querySelector('[data-text-selection]')) throw Error('取消选择后仍有底色');
            selectionFixture.remove();
            """, arguments: [:], in: nil, contentWorld: .page)
    }

    private func selectMessageText(_ selector: String, phrase: String) async throws {
        _ = try await web.callAsyncJavaScript("""
            const body = document.querySelector(selector);
            if (!body) throw Error('找不到引用正文');
            body.scrollIntoView({block:'center'});
            const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
            let text = null, start = -1;
            while (walker.nextNode()) {
              const offset = walker.currentNode.data.indexOf(phrase);
              if (offset >= 0) { text = walker.currentNode; start = offset; break; }
            }
            if (!text) throw Error('引用正文中找不到目标文字');
            const range = document.createRange();
            range.setStart(text, start);
            range.setEnd(text, start + phrase.length);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            const action = document.querySelector('button.message-quote');
            for (let frame = 0; frame < 15 && action?.hidden; frame++)
              await new Promise(done => requestAnimationFrame(done));
            await new Promise(done => requestAnimationFrame(done));
            const bounds = action?.getBoundingClientRect();
            if (document.querySelectorAll('button.message-quote').length !== 1 || action.hidden ||
                action.textContent.trim() !== '引用文本' || !bounds || bounds.width <= 0) {
              throw Error('有效消息选区应显示唯一的「引用文本」按钮');
            }
            return true;
            """, arguments: ["selector": selector, "phrase": phrase], in: nil, contentWorld: .page)
    }

    private func waitForMessageQuote(hidden: Bool) async throws {
        let result = try await web.callAsyncJavaScript("""
            const action = document.querySelector('button.message-quote');
            for (let frame = 0; frame < 15 && action?.hidden !== hidden; frame++)
              await new Promise(done => requestAnimationFrame(done));
            return action?.hidden === hidden;
            """, arguments: ["hidden": hidden], in: nil, contentWorld: .page)
        guard result as? Bool == true else {
            throw NSError(domain: "Steep.MessageQuote", code: 1, userInfo: [
                NSLocalizedDescriptionKey: "引用按钮状态未在 15 帧内更新"
            ])
        }
    }

    private func checkMessageQuote() async throws {
        try await js("""
            bindMessageQuotes();
            (() => {
              window.quoteFixture = {
                saved: {workspaceState, catalog:direct.catalog, request, writeClipboard,
                  directView:direct.view, directActive:direct.active,
                  directRun:direct.runs.get('fixture-message-quote'),
                  sidebarCollapsed:document.querySelector('.app-shell').classList.contains('sidebar-collapsed')},
                clipboard: [], calls: []
              };
              writeClipboard = async value => { quoteFixture.clipboard.push(value); return true; };
              request = async (path, options = {}) => {
                quoteFixture.calls.push({path, body:options.body || null, mentionGrant:options.mentionGrant || null});
                if (path.startsWith('/v2/direct/mention-targets?')) return {targets:[
                  {kind:'agent',id:'claude_code',label:'Claude Code',available:true}
                ]};
                if (path === '/v2/direct/send') return {run_id:'fixture-message-quote',replay:[]};
                throw Error('引用验收夹具禁止其他请求：' + path);
              };
              workspaceState = {legacy:false,workspaces:[{id:'pm',name:'Primary-Project',path:'/fixture/pm'}]};
              direct.catalog = {codex:{available:true,default_model:'fixture',models:[{id:'fixture',efforts:[]}]}};
              const view = emptyDirectView('pm');
              view.thread = {id:'fixture-message-quote',agent:'codex',workspace:'pm',title:'引用验收',cwd:'/fixture/pm'};
              view.text = '已有草稿';
              view.paths = [{path:'/fixture/pm/keep.md',name:'keep.md',kind:'file'}];
              view.turns = [
                {text:'用户可复制正文。用户引用第一行\\n用户引用第二行 @Claude Code',
                  reply:'Agent 回复正文 @Claude Code',steps:[],duration_ms:1200},
                {text:'第二条用户消息。',reply:'第二条 Agent 回复。',steps:[],duration_ms:1300},
              ];
              quoteFixture.view = view;
              direct.view = view;
              renderDirect();
              return true;
            })()
            """)

        try await js("""
            (() => {
              const user = document.querySelector('.dsh-user-row .user-message-copy[aria-label="复制消息"]');
              const reply = document.querySelector('.direct-agent .dsh-msg-footer .dsh-copy[aria-label="复制回复"]');
              if (!user || !reply) throw Error('用户消息复制入口或原有复制回复入口缺失');
              user.click();
              reply.click();
              return true;
            })()
            """)
        try await Task.sleep(nanoseconds: 60_000_000)
        try await js("""
            if (quoteFixture.clipboard.join('|') !==
                '用户可复制正文。用户引用第一行\\n用户引用第二行 @Claude Code|Agent 回复正文 @Claude Code') {
              throw Error('用户消息复制或原有复制回复没有写入隔离剪贴板夹具');
            }
            true
            """)

        try await selectMessageText(".dsh-user-bubble", phrase: "用户引用第一行\n用户引用第二行 @Claude Code")
        try await snapshot("17-message-quote-selected-1280.png", width: 1280, height: 840)
        try await clickButton("button.message-quote")
        try await waitForQuotedDraft(1)
        try await js("""
            (() => {
              const input = document.querySelector('.dsh-composer-input');
              const expected = '已有草稿';
              if (input.value !== expected || quoteFixture.view.text !== expected || document.activeElement !== input ||
                  quoteFixture.view.paths.length !== 1 || quoteFixture.view.paths[0].path !== '/fixture/pm/keep.md' ||
                  document.querySelectorAll('#direct-composer .dsh-context-path').length !== 1 ||
                  !document.querySelector('button.message-quote').hidden || quoteFixture.calls.length) {
                throw Error('引用用户正文后须保留草稿和附件、聚焦输入框且不发请求');
              }
              return true;
            })()
            """)

        try await selectMessageText(".direct-reply .prose", phrase: "Agent 回复正文 @Claude Code")
        try await clickButton("button.message-quote")
        try await waitForQuotedDraft(2)
        try await js("""
            (() => {
              const input = document.querySelector('.dsh-composer-input');
              const expected = '已有草稿';
              if (input.value !== expected || quoteFixture.view.text !== expected || document.activeElement !== input ||
                  quoteFixture.view.paths.length !== 1 || quoteFixture.calls.length) {
                throw Error('引用 Agent 正文应追加 Markdown 引用并保留现有状态，不能发请求');
              }
              return true;
            })()
            """)
        try await js("""
            (() => {
              const shelf = document.querySelector('#direct-composer .composer-quotes');
              const first = shelf.querySelector('details');
              first.querySelector('summary').click();
              if (!first.open || !first.querySelector('.quote-full').textContent.includes('用户引用第二行')) throw Error('引用无法展开原文');
              first.querySelector('summary').click();
              const input = document.querySelector('.dsh-composer-input');
              input.addQuote('临时引用');
              shelf.querySelector('.quote-card:last-child .quote-remove').click();
              if (shelf.children.length !== 2 || input.value !== '已有草稿') throw Error('移除一条引用影响了其他草稿');
              return true;
            })()
            """)
        try await snapshot("18-message-quote-inserted-1280.png", width: 1280, height: 840)

        try await js("""
            (() => {
              const first = document.querySelectorAll('.dsh-user-bubble')[0].firstChild;
              const second = document.querySelectorAll('.dsh-user-bubble')[1].firstChild;
              const range = document.createRange();
              range.setStart(first, 0);
              range.setEnd(second, second.length);
              const selection = window.getSelection();
              selection.removeAllRanges();
              selection.addRange(range);
              return true;
            })()
            """)
        try await waitForMessageQuote(hidden: true)
        try await js("""
            if (!document.querySelector('button.message-quote').hidden) throw Error('跨消息选区不应显示引用按钮');
            window.getSelection().removeAllRanges();
            true
            """)

        try await js("""
            (() => {
              const main = document.createElement('main');
              main.id = 'quote-task-fixture';
              main.style.cssText = 'position:fixed;left:48px;top:68px;width:420px;height:260px;z-index:10;padding:16px;background:white;overflow:auto';
              const scroll = document.createElement('div');
              scroll.id = 'task-tab-content';
              scroll.style.cssText = 'height:150px;overflow:auto';
              const body = document.createElement('article');
              body.className = 'chat-agent';
              const prose = document.createElement('div');
              prose.className = 'prose';
              const paragraph = document.createElement('p');
              paragraph.textContent = '任务中心可引用的回复正文';
              prose.append(paragraph);
              body.append(prose);
              scroll.append(body);
              const form = document.createElement('form');
              form.className = 'chat-composer';
              const input = document.createElement('textarea');
              input.className = 'chat-input';
              input.maxLength = 1000;
              input.value = '任务草稿';
              const taskDraft = {text:input.value};
              form.append(composerQuotes(taskDraft, input, () => {}).shelf, input);
              main.append(scroll, form);
              document.body.append(main);
              quoteFixture.taskMain = main;
              return true;
            })()
            """)
        try await selectMessageText("#quote-task-fixture .chat-agent > .prose", phrase: "任务中心可引用的回复正文")
        try await clickButton("button.message-quote")
        try await waitForQuotedDraft(1,
                                     selector: "#quote-task-fixture .chat-composer .chat-input")
        try await js("""
            (() => {
              const input = document.querySelector('#quote-task-fixture .chat-composer .chat-input');
              if (input.value !== '任务草稿' || document.querySelector('#quote-task-fixture .quote-full').textContent !== '任务中心可引用的回复正文' ||
                  document.activeElement !== input || quoteFixture.calls.length) {
                throw Error('任务中心聊天输入框引用结果、焦点或请求状态异常');
              }
              quoteFixture.taskMain.remove();
              return true;
            })()
            """)

        window.setFrame(CGRect(x: 0, y: 0, width: 520, height: 780), display: true)
        try await Task.sleep(nanoseconds: 180_000_000)
        try await js("document.querySelector('.app-shell').classList.add('sidebar-collapsed'); true")
        try await selectMessageText(".dsh-user-bubble", phrase: "用户引用第二行 @Claude Code")
        try await js("""
            (() => {
              const button = document.querySelector('button.message-quote');
              const rect = button.getBoundingClientRect();
              if (rect.left < 0 || rect.top < 0 || rect.right > innerWidth || rect.bottom > innerHeight) {
                throw Error('窄屏引用按钮越出视口');
              }
              return true;
            })()
            """)
        try await snapshot("19-message-quote-narrow-520.png", width: 520, height: 780)
        try await js("window.getSelection().removeAllRanges(); true")
        window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
        try await Task.sleep(nanoseconds: 180_000_000)

        try await js("document.querySelector('.dsh-send-btn').click(); true")
        try await Task.sleep(nanoseconds: 120_000_000)
        try await js("""
            (() => {
              const sends = quoteFixture.calls.filter(item => item.path === '/v2/direct/send');
              if (sends.length !== 1 || quoteFixture.calls.some(item => item.path !== '/v2/direct/send') ||
                  sends[0].body.collaboration_targets || sends[0].mentionGrant ||
                  !sends[0].body.text.startsWith('> 用户引用第一行') || !sends[0].body.text.endsWith('已有草稿') ||
                  !sends[0].body.text.includes('> Agent 回复正文 @Claude Code') ||
                  sends[0].body.context_paths?.[0]?.path !== '/fixture/pm/keep.md') {
                throw Error('Markdown 引用中的 @ 不得触发协作委派，显式发送仍保留引用和附件');
              }
              const saved = quoteFixture.saved;
              workspaceState = saved.workspaceState;
              direct.catalog = saved.catalog;
              request = saved.request;
              writeClipboard = saved.writeClipboard;
              direct.view = saved.directView;
              direct.active = saved.directActive;
              if (saved.directRun) direct.runs.set('fixture-message-quote', saved.directRun);
              else direct.runs.delete('fixture-message-quote');
              document.querySelector('.app-shell').classList.toggle('sidebar-collapsed', saved.sidebarCollapsed);
              document.querySelector('button.message-quote').hidden = true;
              delete window.quoteFixture;
              return true;
            })()
            """)
    }

    private func checkComposerControls() async throws {
        _ = try await web.callAsyncJavaScript("""
            const saved = {active:direct.active, view:direct.view, catalog:direct.catalog, request};
            const calls = [];
            request = async path => {
              calls.push(path);
              if (path.startsWith('/v2/direct/goal?')) return {supported:true,goal:null};
              throw Error('查看目标时触发了意外请求：' + path);
            };
            const view = emptyDirectView('pm');
            view.thread = {id:'fixture-controls',agent:'codex',title:'整理库存差异',workspace:'pm',cwd:'/fixture/pm'};
            view.turns = [{text:'请帮我核对这三种库存初始化方案。',reply:'先核对各仓的截止时间，再对比相同时间点的库存。',steps:[]}];
            view.quotes = ['先核对各仓的截止时间，再对比相同时间点的库存。'];
            view.contextUsage = {used_tokens:34000,limit_tokens:200000,percent:17};
            direct.active = true; direct.view = view;
            direct.catalog = {codex:{available:true,default_model:'GPT-6.2-Sol',models:[{id:'GPT-6.2-Sol',efforts:['medium']}]}};
            renderDirect();
            const input = document.querySelector('.dsh-composer-input');
            input.focus(); input.value = '/目标'; input.dispatchEvent(new Event('input',{bubbles:true}));
            for (let i=0; i<25 && !document.querySelector('.dsh-goal-command-option')?.offsetWidth; i++)
              await new Promise(ok=>requestAnimationFrame(ok));
            if (!document.querySelector('.dsh-goal-command-option')?.offsetWidth ||
                !document.querySelector('.dsh-context-usage')?.title.includes('17%') ||
                !document.querySelector('.dsh-permission-trigger')?.offsetWidth ||
                document.querySelector('.composer-quotes .quote-excerpt')?.textContent !== view.quotes[0] ||
                calls.length !== 1) throw Error('目标候选、权限、上下文或引用未正确共存：'+JSON.stringify(calls));
            window.controlFixture = saved;
            return true;
            """, arguments: [:], in: nil, contentWorld: .page)
        try await Task.sleep(nanoseconds: 250_000_000)
        try await snapshot("21-native-controls.png", width: 1280, height: 840)
        try await js("""
            (() => {
              const saved = window.controlFixture;
              direct.active=saved.active; direct.view=saved.view; direct.catalog=saved.catalog; request=saved.request;
              return true;
            })()
            """)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        Task {
            do {
                let script = try String(contentsOf: ui.appendingPathComponent("app.js"), encoding: .utf8)
                    .replacingOccurrences(of: #"\nstart\(\);\s*$"#, with: "", options: .regularExpression)
                let collaboration = try String(contentsOf: ui.appendingPathComponent("workspace-collaboration.js"), encoding: .utf8)
                let documents = try String(contentsOf: ui.appendingPathComponent("documents.js"), encoding: .utf8)
                let index = try String(contentsOf: ui.appendingPathComponent("index.html"), encoding: .utf8)
                let directModules = try ["direct-context.js", "native-goals.js", "role-workflows.js", "direct-library.js",
                                         "direct-session-sources.js"].filter { index.contains("src=\"\($0)\"") }
                    .map { try String(contentsOf: ui.appendingPathComponent($0), encoding: .utf8) }
                try await js(([documents, collaboration] + directModules + [script, "true"]).joined(separator: "\n;"))
                try await checkReplySelection()
                try await checkMessageQuote()
                try await checkComposerControls()
                try await checkFileLink()
                try await checkMarkdownFileLocation()
                try await checkAttachmentLinks()
                try await js("""
                    (() => {
                      const matrix = \(matrix);
                      const modal = document.querySelector('#settings-dialog');
                      if (getComputedStyle(modal).display !== 'none') throw Error('设置弹窗关闭时仍然可见');
                      for (const id of ['record-dialog', 'runtime-dialog']) {
                        const drawer = document.getElementById(id);
                        drawer.showModal();
                        if (Math.abs(innerWidth - drawer.getBoundingClientRect().right - 14) > 1) {
                          throw Error('记录或运行信息抽屉未靠右');
                        }
                        drawer.close();
                      }
                      const models = {dsh: {available:true, default_model:'test-provider/deepseek-v4-pro', default_effort:'high',
                        models:[{id:'test-provider/deepseek-v4-pro', efforts:['low','medium','high','max']},
                          {id:'test-provider/deepseek-v4-flash', efforts:['low','medium','high','max']}]}};
                      for (const [agent, model] of [['codex','gpt-6.2-sol'], ['claude_code','test-gateway/deepseek-v4-pro[1m]']]) {
                        models[agent] = {default_model:model, default_effort:'high', models:[
                          {id:model, efforts:['medium','high','max']}, {id:'gpt-6-luna', efforts:['max']}
                        ]};
                      }
                      const workspaces = [['pm','Primary-Project'],['creative','Creative-Project'],
                        ['other','Secondary-Project'],['core','Demo-Workspace']].map(([id,name]) =>
                          ({id,name,path:'/fixture/' + name,legacy:true}));
                      const roles = {version:1,default_owner:null,owners:{},
                        partner_roles:{peer:{name:'方案搭档',kind:'peer'},execution:{name:'执行搭档',kind:'execution'}},
                        role_defaults:{peer:{agent:'codex',model:'gpt-6.2-sol',effort:'medium',fast_mode:true},
                          execution:{agent:'codex',model:'gpt-6-luna',effort:'max',fast_mode:false}}};
                      request = async (path, options) => {
                        if (path === '/v2/roles') {
                          if (options?.body && window.fixtureRoleCreateWrite) return window.fixtureRoleCreateWrite();
                          return {revision:'fixture',settings:roles};
                        }
                        if (path === '/v2/workspaces') return {legacy:true, workspaces};
                        throw Error('协同夹具禁止其他请求');
                      };
                      renderSettings({models, collaboration_matrix:matrix, matrix_revision:'fixture', workspaces,
                        matrix_path:'.agent/profile/collaboration-matrix.json', default_owners:{core:'codex'},
                        workflows:{core:{path:'.agent/automation/workflows/default.yaml',
                          definition:{role_configs:{owner:{agent:'codex',model:'gpt-6.2-sol',effort:'medium'}}}}},
                        routing:{accounts:{work:'pm',personal:'creative'},cross_account:{allow_auto_route:true}},
                        health:{channels:[],codex:{},claude_code:{},antigravity:{},launch_agent:{}}});
                      direct.catalog = models;
                      readCatalog = async () => models;
                      modal.showModal();
                      return true;
                    })()
                    """)
                try await save("01-settings-pm-summary.png")
                try await checkCreateRoleWhileEditing(role: "方案搭档", width: 1280, height: 840)
                try await js("""
                    const roles = document.querySelector('#workspace-roles');
                    if (roles.querySelector('.workspace-collab-owner-panel') ||
                        document.querySelector('#workspace-collab-workflow-tab') ||
                        !roles.querySelector('[aria-label="复制角色引用 @role:peer"]')) {
                      throw Error('普通角色入口只应显示角色设置与稳定引用');
                    }
                    true
                    """)
                try await js("""
                    (() => {
                      const panel = document.querySelector('#settings-panel-roles');
                      panel.focus();
                      if (document.activeElement === panel || panel.querySelector('select') ||
                          panel.querySelector('.workspace-collab-toolbar')) throw Error('全局角色页有多余的工作区控件');
                      return true;
                    })()
                    """)
                try await js("""
                    document.querySelector('[aria-label=编辑执行搭档]').scrollIntoView({block:'nearest'});
                    true
                    """)
                try await save("01b-settings-pm-execution-summary.png")
                try await js("""
                    document.querySelector('.settings-pane').scrollTop = 0;
                    document.querySelector('[aria-label=编辑方案搭档]').click();
                    true
                    """)
                try await save("01a-settings-pm-edit-disabled.png", editor: true)
                try await checkEditorActions(canSave: false)
                try await js("""
                    const partner = document.querySelector('.workspace-collab-editor .role-picker select');
                    if (partner.querySelector('[value=antigravity]').textContent !== 'Antigravity CLI') {
                      throw Error('搭档下拉框中的 Antigravity CLI 名称不正确');
                    }
                    partner.value = 'antigravity';
                    partner.dispatchEvent(new Event('change'));
                    if (!document.querySelector('.workspace-collab-editor').textContent.includes('以只读方式受委派')) {
                      throw Error('Antigravity 方案材料范围没有显示');
                    }
                    true
                    """)
                try await checkRoleAvatar()
                try await js("document.querySelector('.settings-pane').scrollTop = 0; true")
                try await save("02-settings-pm-review-edit.png", editor: true)
                try await checkEditorActions(canSave: true)
                try await js("""
                    [...document.querySelectorAll('.workspace-collab-editor button')]
                      .find(item => item.textContent === '放弃').click();
                    true
                    """)
                try await js("""
                    if (document.querySelector('.workspace-collab-role-item img')) throw Error('放弃编辑仍更换了列表头像');
                    true
                    """)
                window.setFrame(CGRect(x: 0, y: 0, width: 840, height: 840), display: true)
                try await save("02b-settings-pm-summary-840px.png", width: 840)
                try await js("""
                    document.querySelector('[aria-label=编辑方案搭档]').click();
                    true
                    """)
                try await checkEditorActions(canSave: false)
                try await setPartnerDraft("claude_code", model: "test-gateway/deepseek-v4-pro[1m]", effort: "high")
                try await js("document.querySelector('.workspace-collab-actions').scrollIntoView({block:'nearest'}); true")
                try await save("02a-settings-pm-edit-840px.png", width: 840, editor: true)
                try await checkEditorActions(canSave: true)
                try await js("""
                    [...document.querySelectorAll('.workspace-collab-editor button')]
                      .find(item => item.textContent === '放弃').click();
                    true
                    """)
                window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
                try await js("""
                    document.querySelector('#settings-tab-routing').click();
                    document.querySelector('.app-shell').classList.add('sidebar-collapsed');
                    true
                    """)
                try await save("03-modal-routing-tab.png", tab: "routing", sidebarCollapsed: true)
                window.setFrame(CGRect(x: 0, y: 0, width: 520, height: 780), display: true)
                try await js("""
                    document.querySelector('#settings-tab-roles').click();
                    true
                    """)
                try await save("04-modal-narrow-roles.png", width: 520, height: 780, sidebarCollapsed: true)
                try await checkCreateRoleWhileEditing(role: "执行搭档", width: 520, height: 780)
                try await js("""
                    document.querySelector('[aria-label=编辑执行搭档]').click();
                    const name = document.querySelector('.workspace-collab-editor [aria-label=角色名称]');
                    name.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}));
                    if (document.querySelector('.workspace-collab-editor') || !document.querySelector('#settings-dialog').open)
                      throw Error('窄窗 Esc 应从角色详情返回角色目录');
                    true
                    """)
                try await js("""
                    document.querySelector('[aria-label=编辑执行搭档]').click();
                    true
                    """)
                try await checkEditorActions(canSave: false)
                try await setPartnerDraft("claude_code", model: "test-gateway/deepseek-v4-pro[1m]", effort: "high")
                try await js("document.querySelector('.workspace-collab-actions').scrollIntoView({block:'nearest'}); true")
                try await save("04a-settings-narrow-execution-edit.png", width: 520, height: 780,
                               editor: true, sidebarCollapsed: true)
                try await checkEditorActions(canSave: true)
                window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
                try await js("""
                    document.querySelector('#settings-dialog').close();
                    document.querySelector('.app-shell').classList.remove('sidebar-collapsed');
                    switchView('tasks');
                    renderConnection(true, [{account: 'work', connected: true}]);
                    if (document.querySelector('.system-strip') || document.querySelector('.page-footer')) {
                      throw Error('残留冗余状态栏或页脚');
                    }
                    true
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("05-tasks-clean.png", width: 1280, height: 840)
                try await js("""
                    switchView('direct');
                    direct.view = {...emptyDirectView('pm'), selection:{agent:'dsh'}};
                    renderDirect();
                    document.querySelector('.dsh-model-trigger').click();
                    const directNames = [...document.querySelectorAll('.model-popover .dsh-segment')].map(item => item.textContent.trim());
                    if (!directNames.includes('Antigravity') || directNames.includes('Antigravity CLI')) {
                      throw Error('直接对话的 Antigravity 命名发生漂移');
                    }
                    if (!document.querySelector('.model-popover [aria-pressed=true]')?.textContent.includes('DSH') ||
                        document.querySelector('.dsh-effort-trigger')?.textContent.trim() !== 'High' ||
                        document.querySelector('.effort-popover [role="switch"]')) throw Error('DSH 模型或档位选择未显示');
                    true
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("06-direct-dsh-models.png", width: 1280, height: 840)
                try await js("""
                    (() => {
                      closeComposerPopover();
                      window.fixtureMentionCalls = [];
                      request = async (path) => {
                        fixtureMentionCalls.push(path);
                        if (!path.startsWith('/v2/direct/mention-targets?')) throw Error('候选选择不应发送消息');
                        return {targets:[
                          {kind:'agent',id:'claude_code',label:'Claude Code',available:true},
                          {kind:'role',id:'peer',label:'方案搭档',available:true},
                          {kind:'role',id:'ui',label:'资料核对搭档',available:false},
                        ]};
                      };
                      const input = document.querySelector('.dsh-composer-input');
                      input.focus();
                      if (fixtureMentionCalls.length) throw Error('空白对话不应预读候选');
                      input.value = '请 @';
                      input.setSelectionRange(input.value.length, input.value.length);
                      input.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText'}));
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 220_000_000)
                try await js("""
                    (() => {
                      const panel = document.querySelector('.dsh-mention-popover:not([hidden])');
                      const rect = panel?.getBoundingClientRect();
                      const composer = document.querySelector('.dsh-composer-card').getBoundingClientRect();
                      if (!rect || rect.left < composer.left || rect.right > innerWidth || rect.bottom > composer.top ||
                          [...panel.querySelectorAll('.dsh-mention-label')].map(node => node.textContent).join('|') !== 'Claude Code|方案搭档|资料核对搭档' ||
                          [...panel.querySelectorAll('.dsh-mention-kind')].map(node => node.textContent).join('|') !== 'Bot|Bot|Bot · 不可用' ||
                          !panel.querySelector('button:disabled') ||
                          fixtureMentionCalls.join(',') !== '/v2/direct/mention-targets?workspace=pm&owner=dsh') {
                        throw Error('直接对话的候选位置、分组、作用域或可用状态异常');
                      }
                      return true;
                    })()
                    """)
                try await snapshot("06a-direct-mention-menu.png", width: 1280, height: 840)
                try await js("""
                    (() => {
                      const input = document.querySelector('.dsh-composer-input');
                      const key = (name, extra={}) => input.dispatchEvent(new KeyboardEvent('keydown',
                        {key:name,bubbles:true,cancelable:true,...extra}));
                      key('ArrowDown');
                      if (key('Enter') || input.value !== '请 @方案搭档 ' ||
                          direct.view.selection.agent !== 'dsh' || fixtureMentionCalls.length !== 1) {
                        throw Error('Enter 应选择搭档并保留主 Agent，不能发送对话');
                      }
                      const before = fixtureMentionCalls.length;
                      input.dispatchEvent(new CompositionEvent('compositionstart',{bubbles:true}));
                      input.value='@方';
                      input.setSelectionRange(input.value.length,input.value.length);
                      input.dispatchEvent(new InputEvent('input',{bubbles:true,isComposing:true}));
                      key('Enter',{isComposing:true});
                      if (fixtureMentionCalls.length !== before || input.value !== '@方') throw Error('输入法中间态被拦截');
                      input.dispatchEvent(new CompositionEvent('compositionend',{bubbles:true,data:'方'}));
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 160_000_000)
                try await js("""
                    (() => {
                      const input = document.querySelector('.dsh-composer-input');
                      if (!document.querySelector('.dsh-mention-popover:not([hidden])')?.textContent.includes('方案搭档')) {
                        throw Error('输入法提交后没有恢复候选');
                      }
                      input.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
                      if (input.value !== '@方' || !document.querySelector('.dsh-mention-popover').hidden) {
                        throw Error('Esc 应收起候选并保留文字');
                      }
                      direct.view.text = '';
                      renderDirect();
                      return true;
                    })()
                    """)
                window.setFrame(CGRect(x: 0, y: 0, width: 520, height: 780), display: true)
                try await Task.sleep(nanoseconds: 200_000_000)
                try await js("""
                    (() => {
                      closeComposerPopover();
                      document.querySelector('.app-shell').classList.add('sidebar-collapsed');
                      document.querySelector('.workspace-popover').parentElement.querySelector('button').click();
                      const panel = document.querySelector('.workspace-popover:not([hidden])');
                      const target = [...panel.querySelectorAll('button')].find(option => option.textContent.trim() === 'Creative-Project');
                      target.click();
                      if (direct.view.workspace !== 'creative') throw Error('DSH 对话选工作区失败');
                      document.querySelector('.dsh-model-trigger').click();
                      const models = document.querySelector('.model-popover:not([hidden])');
                      const rect = models?.getBoundingClientRect();
                      if (!rect || rect.left < 0 || rect.right > innerWidth ||
                          models.scrollWidth > models.clientWidth ||
                          document.querySelector('#direct-main').getBoundingClientRect().height !== innerHeight) {
                        throw Error('窄窗 DSH 模型选择面板被裁切 ' + JSON.stringify({rect, width:innerWidth, height:innerHeight, main:document.querySelector('#direct-main').getBoundingClientRect(), sw:models?.scrollWidth, cw:models?.clientWidth}));
                      }
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("07-direct-dsh-narrow-collapsed.png", width: 520, height: 780)
                try await js("""
                    (() => {
                      closeComposerPopover();
                      fixtureMentionCalls = [];
                      const view = direct.view;
                      view.thread = {id:'fixture-mentions-existing',agent:'codex',workspace:'creative',title:'已有对话'};
                      view.text = '先 @Claude Code 再整理';
                      renderDirect();
                      const input = document.querySelector('.dsh-composer-input');
                      input.focus();
                      input.setSelectionRange('先 @Clau'.length, '先 @Clau'.length);
                      input.dispatchEvent(new Event('select'));
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 220_000_000)
                try await js("""
                    (() => {
                      const panel = document.querySelector('.dsh-mention-popover:not([hidden])');
                      const box = panel?.getBoundingClientRect();
                      if (!box || box.left < 64 || box.right > innerWidth || !panel.textContent.includes('Claude Code') ||
                          fixtureMentionCalls.filter(path => path.startsWith('/v2/direct/mention-targets')).join(',') !==
                            '/v2/direct/mention-targets?workspace=creative&owner=codex' ||
                          fixtureMentionCalls.some(path => !path.includes('workspace=creative&owner=codex'))) {
                        const input = document.querySelector('.dsh-composer-input');
                        throw Error('已有对话候选状态异常：' + JSON.stringify({box,calls:fixtureMentionCalls,
                          caret:input.selectionStart,active:document.activeElement === input, labels:panel?.textContent}));
                      }
                      return true;
                    })()
                    """)
                try await snapshot("07a-direct-mention-existing-520px.png", width: 520, height: 780)
                try await js("""
                    (() => {
                      const input = document.querySelector('.dsh-composer-input');
                      const option = document.querySelector('.dsh-mention-option');
                      option.focus({preventScroll:true});
                      if (document.activeElement !== option || !option.closest('ul[aria-label="协作对象和项目文件"]') ||
                          option.getAttribute('role') || document.querySelector('.dsh-mention-popover').hidden) {
                        throw Error('候选必须保留可访问按钮，并允许焦点临时移入候选');
                      }
                      option.click();
                      if (input.value !== '先 @Claude Code 再整理' || input.selectionStart !== '先 @Claude Code '.length) {
                        throw Error('光标中间选择应保留后缀，不能重复拼接 Claude Code');
                      }
                      if (document.activeElement !== input) throw Error('选择后焦点应回到输入框');
                      input.value = '@';
                      input.setSelectionRange(1,1);
                      input.dispatchEvent(new InputEvent('input',{inputType:'insertText',bubbles:true}));
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 100_000_000)
                try await js("""
                    (() => {
                      const input = document.querySelector('.dsh-composer-input');
                      window.fixturePressedMention = document.querySelector('.dsh-mention-option');
                      input.addEventListener('blur', event => { window.fixtureUnrelatedMentionBlur = !event.relatedTarget; }, {once:true});
                      input.blur();
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 65_000_000)
                try await js("""
                    (() => {
                      const input = document.querySelector('.dsh-composer-input');
                      if (!fixtureUnrelatedMentionBlur || document.querySelector('.dsh-mention-popover').hidden) {
                        throw Error('无下一焦点的辅助激活前置失焦过早关闭了候选');
                      }
                      fixturePressedMention.click();
                      if (input.value !== '@Claude Code ' || input.selectionStart !== input.value.length ||
                          document.activeElement !== input || !document.querySelector('.dsh-mention-popover').hidden) {
                        throw Error('无下一焦点的辅助激活应插入候选并恢复输入焦点');
                      }
                      input.value = '@Cla';
                      input.setSelectionRange(input.value.length,input.value.length);
                      input.dispatchEvent(new InputEvent('input',{inputType:'insertText',bubbles:true}));
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 100_000_000)
                try await js("""
                    (() => {
                      const input = document.querySelector('.dsh-composer-input');
                      const option = document.querySelector('.dsh-mention-option');
                      if (option.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,cancelable:true}))) {
                        throw Error('鼠标点候选不得抢走输入框焦点');
                      }
                      option.dispatchEvent(new MouseEvent('click',{bubbles:true,cancelable:true}));
                      if (input.value !== '@Claude Code ' || document.activeElement !== input) {
                        throw Error('鼠标选择后的内容或焦点不正确');
                      }
                      input.value = '@';
                      input.setSelectionRange(1,1);
                      input.dispatchEvent(new InputEvent('input',{inputType:'insertText',bubbles:true}));
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 100_000_000)
                try await js("""
                    (() => {
                      const input = document.querySelector('.dsh-composer-input');
                      document.querySelector('.dsh-model-trigger').focus();
                      if (!document.querySelector('.dsh-mention-popover').hidden || input.value !== '@') {
                        throw Error('焦点移到候选外应关闭提示，不插入任何内容');
                      }
                      openNewDirect();
                      return true;
                    })()
                    """)
                window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
                try await js("""
                    (() => {
                      document.querySelector('.app-shell').classList.remove('sidebar-collapsed');
                      window.fixtureAddressSends = [];
                      window.fixtureDirectoryReads = 0;
                      const targets = [
                        {kind:'agent',id:'claude_code',label:'Claude Code',available:true},
                        {kind:'role',id:'peer',label:'方案搭档',available:true}
                      ];
                      request = async (path, options) => {
                        if (path.startsWith('/v2/direct/mention-targets?')) {
                          fixtureDirectoryReads++;
                          return {targets};
                        }
                        if (path === '/v2/direct/send') {
                          fixtureAddressSends.push(options);
                          const run_id = 'fixture-collab-' + fixtureAddressSends.length;
                          const cursor = fixtureAddressSends.length * 2;
                          return {run_id,replay:[
                            {run_id,kind:'step',cursor,running:true,step:{id:'fixture-step',label:'搭档协作',detail:'夹具处理中'}},
                            {run_id,kind:'delta',cursor:cursor+1,text:'夹具协作回执'}
                          ]};
                        }
                        throw Error('静态寻址夹具禁止其他请求');
                      };
                      window.fixtureAddressText = (value, caret = value.length, inputType = 'insertText') => {
                        if (direct.view.workspace !== 'pm') {
                          direct.view.workspace = 'pm';
                          renderDirect();
                        }
                        const input = document.querySelector('.dsh-composer-input');
                        input.focus();
                        input.value = value;
                        input.setSelectionRange(caret,caret);
                        input.dispatchEvent(new InputEvent('input',{bubbles:true,inputType}));
                      };
                      fixtureAddressText('先看材料，再让 @方 核对','先看材料，再让 @方'.length);
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 180_000_000)
                try await js("""
                    (() => {
                      document.querySelector('.dsh-mention-option').click();
                      const input = document.querySelector('.dsh-composer-input');
                      const send = document.querySelector('.dsh-send-btn');
                      if (input.value !== '先看材料，再让 @方案搭档 核对' || fixtureAddressSends.length ||
                          send.getAttribute('aria-label') !== '发送并协作') {
                        throw Error('选择候选应只保留正文位置，发送前不可启动协作');
                      }
                      return true;
                    })()
                    """)
                try await snapshot("07b-selected-collaboration-send.png", width: 1280, height: 840)
                try await js("document.querySelector('.dsh-send-btn').click(); true")
                try await Task.sleep(nanoseconds: 260_000_000)
                try await js("""
                    (() => {
                      const sent = fixtureAddressSends[0];
                      if (!sent || JSON.stringify(sent.body.collaboration_targets) !== '[{"kind":"role","id":"peer"}]' ||
                          sent.body.agent !== 'codex' || sent.mentionGrant !== 'fixture-grant-1' ||
                          !document.querySelector('#direct-turns').textContent.includes('正在搭档协作') ||
                          !document.querySelector('#direct-turns').textContent.includes('夹具协作回执')) {
                        throw Error('明确选择的中间搭档需要带 grant 发送，并沿原消息显示回执');
                      }
                      return true;
                    })()
                    """)
                try await snapshot("07c-addressed-on-original-turn.png", width: 1280, height: 840)
                try await js("""
                    (() => {
                      const scheduleFrame = window.requestAnimationFrame;
                      const cancelFrame = window.cancelAnimationFrame;
                      const run_id = direct.view.run;
                      const cursor = direct.runs.get(run_id).cursor;
                      window.requestAnimationFrame = () => 98765;
                      window.cancelAnimationFrame = () => {};
                      try {
                        directEvent({run_id,kind:'reply',cursor:cursor+1,text:'夹具最终协作回执'});
                        directEvent({run_id,kind:'done',cursor:cursor+2,duration_ms:23});
                        if (document.querySelector('.direct-reply').textContent !== '夹具最终协作回执' ||
                            document.querySelector('.dsh-process-row').classList.contains('in-progress') ||
                            document.querySelector('.dsh-send-btn').getAttribute('aria-label') !== '发送') {
                          throw Error('快速结束须同步绘制最终回执及正常发送状态');
                        }
                      } finally {
                        window.requestAnimationFrame = scheduleFrame;
                        window.cancelAnimationFrame = cancelFrame;
                      }
                      return true;
                    })()
                    """)
                try await snapshot("07d-addressed-final-reply.png", width: 1280, height: 840)
                try await js("""
                    (() => {
                      openNewDirect();
                      const directoryReadsBefore = fixtureDirectoryReads;
                      fixtureAddressText('把这份清单交给 @Claude Code、@方案搭档 核对单据',undefined,'insertFromPaste');
                      if (fixtureDirectoryReads !== directoryReadsBefore || fixtureAddressSends.length !== 1) {
                        throw Error('粘贴直接点名应继续等待确实发送');
                      }
                      document.querySelector('.dsh-send-btn').click();
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 240_000_000)
                try await js("""
                    (() => {
                      const sent = fixtureAddressSends[1];
                      if (!sent || JSON.stringify(sent.body.collaboration_targets) !==
                          '[{"kind":"agent","id":"claude_code"},{"kind":"role","id":"peer"}]' ||
                          sent.mentionGrant !== 'fixture-grant-2' || sent.body.agent !== 'codex') {
                        throw Error('未展开候选的句中分派多目标应在发送时解析并保留主 Agent');
                      }
                      openNewDirect();
                      fixtureAddressText('@Claude Code 不要改文件，只检查清单',undefined,'insertFromPaste');
                      document.querySelector('.dsh-send-btn').click();
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 240_000_000)
                try await js("""
                    (() => {
                      const sent = fixtureAddressSends[2];
                      if (!sent || JSON.stringify(sent.body.collaboration_targets) !==
                          '[{"kind":"agent","id":"claude_code"}]' || sent.mentionGrant !== 'fixture-grant-3') {
                        throw Error('只读约束不取消用户的明确派工');
                      }
                      openNewDirect();
                      fixtureAddressText('请不要 @Claude Code 核对',undefined,'insertFromPaste');
                      document.querySelector('.dsh-send-btn').click();
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 200_000_000)
                try await js("""
                    if (fixtureAddressSends.length !== 4 || fixtureAddressSends[3].body.collaboration_targets ||
                        fixtureAddressSends[3].body.permission_mode !== 'follow_native' ||
                        fixtureAddressSends[3].mentionGrant !== 'fixture-grant-4') {
                      throw Error('常规 Codex 发送应签发跟随权限，否定提及不可委派');
                    }
                    openNewDirect();
                    true
                    """)
                let issued = try await web.evaluateJavaScript("fixtureAddressSends.slice(0,4).map(item=>item.encodedBody)")
                guard let issueBodies = issued as? [String], issueBodies == mentionGrant.bodies else {
                    throw CocoaError(.validationMissingMandatoryProperty)
                }
                window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
                try await js("""
                    (() => {
                      closeComposerPopover();
                      document.querySelector('.app-shell').classList.remove('sidebar-collapsed');
                      renderConnection(true, []);
                      applyWorkspaceState({workspaces:[], legacy:false});
                      const setup = document.querySelector('#workspace-first-run');
                      const picker = [...setup.querySelectorAll('button')];
                      if (setup.hidden || picker.length !== 2 || !document.querySelector('#direct-composer').hidden ||
                          document.querySelector('.workspace-filter-menu')) {
                        throw Error('独立 App 的空工作区引导不正确');
                      }
                      const calls = [];
                      pickWorkspace = (create) => calls.push(create);
                      picker[0].click();
                      picker[1].click();
                      if (calls.join(',') !== 'false,true') throw Error('原生目录选择入口未区分绑定和新建');
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("08-standalone-first-run.png", width: 1280, height: 840)
                window.setFrame(CGRect(x: 0, y: 0, width: 520, height: 780), display: true)
                try await Task.sleep(nanoseconds: 200_000_000)
                try await js("""
                    (() => {
                      document.querySelector('.app-shell').classList.add('sidebar-collapsed');
                      const records = [
                        {id:'ws-ca', name:'季度复盘', path:'/fixture/季度复盘', legacy:false},
                        {id:'ws-cb', name:'原有项目', path:'/fixture/原有项目', legacy:false},
                      ];
                      applyWorkspaceState({workspaces:records, legacy:false, selectedPath:records[1].path}, true);
                      if (document.querySelector('#direct-composer').hidden ||
                          direct.view.workspace !== 'ws-cb' ||
                          !document.querySelector('.direct-session-project[data-workspace=ws-cb]')) {
                        throw Error('绑定后新目录没有出现在对话和侧栏');
                      }
                      document.querySelector('.workspace-popover').parentElement.querySelector('button').click();
                      const menu = document.querySelector('.workspace-popover:not([hidden])');
                      const active = menu.querySelector('[aria-pressed=true]');
                      const choices = [...menu.querySelectorAll('button')].map(option => option.textContent.trim());
                      if (JSON.stringify(choices) !== JSON.stringify(records.map(entry => entry.name))) {
                        throw Error('输入框的工作区菜单应只列出已绑定的目录');
                      }
                      const rect = menu.getBoundingClientRect();
                      if (active?.textContent !== '原有项目' || rect.left < 64 || rect.right > innerWidth) {
                        throw Error('独立工作区选择菜单在窄窗中被遮挡');
                      }
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("09-standalone-workspace-menu.png", width: 520, height: 780)
                try await js("""
                    (() => {
                      closeComposerPopover();
                      request = async (path) => {
                        if (path === '/v2/roles') {
                          return {revision:'global',settings:{version:1,default_owner:null,owners:{},
                            partner_roles:{execution:{name:'执行搭档',kind:'execution'}},
                            role_defaults:{execution:{agent:'codex',model:'follow_client'}}}};
                        }
                        throw Error('独立设置夹具禁止其他请求');
                      };
                      renderSettings({legacy:false, collaboration_matrix:null, routing:{}, models:direct.catalog, workspaces:[],
                        health:{channels:[],codex:{},claude_code:{},antigravity:{},launch_agent:{}}});
                      document.querySelector('#settings-dialog').showModal();
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("10-standalone-settings-workspaces.png", width: 520, height: 780)
                try await js("""
                    document.querySelector('[aria-label=编辑执行搭档]').click();
                    const emptyEditor = document.querySelector('.workspace-collab-editor');
                    if (emptyEditor.querySelector('.workspace-collab-binding textarea') ||
                        [...emptyEditor.querySelectorAll('.workspace-collab-binding p:not([hidden])')].some(
                          node => node.textContent.includes('以只读方式受委派'))) {
                      throw Error('空白执行配置出现无关的规则或权限字段');
                    }
                    true
                    """)
                try await checkEditorActions(canSave: false)
                try await Task.sleep(nanoseconds: 220_000_000)
                try await snapshot("10a-project-edit-disabled-520px.png", width: 520, height: 780)
                try await js("""
                    const projectPartner = document.querySelector('.workspace-collab-editor .role-picker select');
                    projectPartner.value = 'antigravity';
                    projectPartner.dispatchEvent(new Event('change'));
                    const projectEditor = document.querySelector('.workspace-collab-editor');
                    const permission = [...projectEditor.querySelectorAll('.workspace-collab-binding p:not([hidden])')]
                      .find(node => node.textContent.includes('以只读方式受委派'));
                    if (!permission || projectEditor.querySelector('.workspace-collab-binding textarea') || !permission.getBoundingClientRect().height) {
                      throw Error('窄窗需要显示权限提示，同时保持新搭档无重复触发表单');
                    }
                    true
                    """)
                try await checkEditorActions(canSave: true)
                try await Task.sleep(nanoseconds: 220_000_000)
                try await snapshot("10b-project-edit-enabled-520px.png", width: 520, height: 780)
                try await js("""
                    [...document.querySelectorAll('.workspace-collab-editor button')]
                      .find(item => item.textContent === '放弃').click();
                    true
                    """)
                window.setFrame(CGRect(x: 0, y: 0, width: 1280, height: 840), display: true)
                try await js("""
                    (() => {
                      document.querySelector('#settings-dialog').close();
                      document.querySelector('.app-shell').classList.remove('sidebar-collapsed');
                      const records = [
                        {id:'pm', name:'Primary-Project', path:'/fixture/Demo-Workspace/Primary-Project', legacy:true},
                        {id:'creative', name:'Creative-Project', path:'/fixture/Demo-Workspace/Creative-Project', legacy:true},
                        {id:'other', name:'Secondary-Project', path:'/fixture/Demo-Workspace/Secondary-Project', legacy:true},
                        {id:'core', name:'Demo-Workspace', path:'/fixture/Demo-Workspace', legacy:true},
                      ];
                      let active = records;
                      window.workspacesFixture = {removed: [], nativeActions: []};
                      request = async (path, options) => {
                        if (path === '/v2/workspaces') return {legacy:true, workspaces:active};
                        if (path === '/v2/workspaces/unbind') {
                          const id = options.body.id;
                          workspacesFixture.removed.push(id);
                          active = active.filter(row => row.id !== id);
                          return {legacy:true, workspaces:active};
                        }
                        throw Error('夹具拒绝非工作区请求');
                      };
                      pickWorkspace = (create) => {
                        workspacesFixture.nativeActions.push(create ? 'create' : 'bind');
                        if (create) return;
                        active = records;
                        window.__steepWorkspaces({legacy:true, workspaces:active, selectedPath:records[0].path});
                      };
                      direct.threadRevision = 'workspace-fixture';
                      direct.threads = records.slice(0, 3).map((row, index) => ({
                        id:row.id, workspace:row.id, directory:row.name, agent:'codex',
                        title:['订单核对','选题复盘','资料整理'][index],
                      }));
                      applyWorkspaceState({legacy:true, workspaces:active});
                      bindDirect();
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await js("""
                    (() => {
                      const filters = document.querySelector('.thread-filters');
                      const manager = document.querySelector('#workspace-manage');
                      const sidebar = document.querySelector('.sidebar').getBoundingClientRect();
                      const search = document.querySelector('.thread-search').getBoundingClientRect();
                      const create = document.querySelector('#new-direct').getBoundingClientRect();
                      const filter = filters.querySelector('.agent-filter-trigger').getBoundingClientRect();
                      const manage = manager.getBoundingClientRect();
                      const center = rect => rect.top + rect.height / 2;
                      if (filters.querySelectorAll('details').length !== 1 || filter.left <= search.right ||
                          create.left <= filter.right || Math.abs(center(search) - center(filter)) > 1 ||
                          Math.abs(center(create) - center(filter)) > 1 || manage.right >= sidebar.right ||
                          !manager.closest('.direct-session-section-projects') ||
                          !document.querySelector('#sidebar-settings').getBoundingClientRect().width) {
                        throw Error('搜索、Agent 筛选、管理或新对话的位置不正确');
                      }
                      return true;
                    })()
                    """)
                try await snapshot("11-steep-workspace-filters.png", width: 1280, height: 840)
                try await js("""
                    (() => {
                      const view = direct.view, selected = view?.selection?.agent;
                      const menu = document.querySelector('.agent-filter-menu');
                      menu.querySelector('summary').click();
                      [...menu.querySelectorAll('button')].find(b => b.textContent === 'DSH').click();
                      if (direct.agentFilter !== 'dsh' || direct.workspace !== 'all' || direct.view !== view ||
                          view?.selection?.agent !== selected) throw Error('筛选改变了当前聊天或发送目标');
                      document.querySelector('.agent-filter-trigger').click();
                      return true;
                    })()
                    """)
                try await snapshot("20-agent-filter.png", width: 1280, height: 840)
                try await js("document.querySelector('.agent-filter-option').click(); true")
                try await js("""
                    (() => {
                      window.beforeFilterTest = workspaceState;
                      const rows = Array.from({length:12}, (_,i) => ({
                        id:'filter-' + i, name:i < 2 ? '同名工作区' : '跨部门资料和研究'.repeat(4) + i,
                        path:'/fixture/' + i + '/项目', legacy:false
                      }));
                      applyWorkspaceState({legacy:true,workspaces:[...workspaceState.workspaces,...rows]});
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 180_000_000)
                try await js("""
                    (() => {
                      const group = document.querySelector('.direct-session-section-projects');
                      const cards = [...group.querySelectorAll('.direct-session-project-title')];
                      const duplicates = cards.filter(card => card.textContent.trim() === '同名工作区');
                      if (duplicates.length !== 2 || !duplicates[0].title.includes('/fixture/0/项目') ||
                          !duplicates[1].title.includes('/fixture/1/项目') ||
                          cards.some(card => card.scrollWidth > card.clientWidth + 1)) {
                        throw Error('同名项目无法通过路径区分，或长名称撑破侧栏');
                      }
                      const view = direct.view;
                      duplicates[1].focus();
                      duplicates[1].click();
                      const opened = document.querySelector('.direct-session-project[data-workspace=filter-1]');
                      if (direct.view !== view || !opened?.open ||
                          document.activeElement !== opened.querySelector('summary')) {
                        throw Error('项目展开改变会话或丢失键盘焦点');
                      }
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 150_000_000)
                try await snapshot("16-project-tree.png", width: 900, height: 780)
                try await js("applyWorkspaceState(beforeFilterTest); true")

                try await js("""
                    document.querySelector('#workspace-manage').click();
                    if (document.querySelectorAll('.workspace-manager-rows li').length !== 4 ||
                        document.title !== '工作区管理 · OneSteep') throw Error('四个工作区没有进入同一管理窗口');
                    true
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("12-steep-workspace-manager.png", width: 1280, height: 840)
                window.setFrame(CGRect(x: 0, y: 0, width: 520, height: 780), display: true)
                try await js("""
                    document.querySelector('#workspaces-dialog').close();
                    document.querySelector('.app-shell').classList.add('sidebar-collapsed');
                    true
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await js("""
                    (() => {
                      window.__steepManageWorkspaces();
                      if (!document.querySelector('#workspaces-dialog').open) throw Error('收起侧栏后原生管理入口失效');
                      document.querySelector('.workspace-manager-rows button').click();
                      [...document.querySelectorAll('#workspace-manager-detail button')]
                        .find(button => button.textContent === '移除绑定…').click();
                      const modal = document.querySelector('#workspaces-dialog');
                      const rect = modal.getBoundingClientRect();
                      if (rect.left < 0 || rect.right > innerWidth || modal.scrollWidth > modal.clientWidth ||
                          workspacesFixture.removed.length || !modal.textContent.includes('原生记录都会保留')) {
                        throw Error('窄窗管理弹窗溢出或未执行二次确认');
                      }
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("13-steep-manager-narrow-confirm.png", width: 520, height: 780)
                try await js("""
                    (() => {
                      direct.workspace = 'pm';
                      [...document.querySelectorAll('#workspace-manager-detail button')]
                        .find(button => button.textContent === '确认移除').click();
                      return true;
                    })()
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await js("""
                    if (direct.workspace !== 'all' || workspacesFixture.removed.join(',') !== 'pm' ||
                        document.querySelector('.direct-session-project[data-workspace=pm]') ||
                        document.querySelectorAll('.workspace-manager-rows li').length !== 3) {
                      throw Error('移除 PM 后筛选与目录状态不一致');
                    }
                    true
                    """)
                try await snapshot("14-steep-manager-pm-removed.png", width: 520, height: 780)
                try await js("""
                    [...document.querySelectorAll('#workspace-manager-actions button')]
                      .find(button => button.textContent.startsWith('绑定已有目录')).click();
                    if (workspacesFixture.nativeActions.join(',') !== 'bind' ||
                        !document.querySelector('.direct-session-project[data-workspace=pm]') ||
                        document.querySelectorAll('.workspace-manager-rows li').length !== 4) {
                      throw Error('重新绑定后没有恢复原工作区');
                    }
                    true
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("15-steep-manager-pm-restored.png", width: 520, height: 780)
                try await js("""
                    if (document.querySelector('#foreground-inbox, #foreground-dialog')) {
                      throw Error('App 不应提供单一客户端专属侧栏或弹窗');
                    }
                    true
                    """)
                print("WKWebView 直接对话、协作设置和工作区管理截图通过")
                NSApplication.shared.terminate(nil)
            } catch {
                fail(error)
            }
        }
    }

    private func fail(_ error: Error) {
        FileHandle.standardError.write(Data("\(error)\n".utf8))
        exit(1)
    }
}

try MainActor.assumeIsolated {
    let args = CommandLine.arguments
    guard args.count == 4 else { fatalError("需要 UI 目录、矩阵夹具和截图目录") }
    let app = NSApplication.shared
    let delegate = try CollaborationSnapshots(ui: URL(fileURLWithPath: args[1], isDirectory: true),
        matrix: String(contentsOfFile: args[2], encoding: .utf8), destination: URL(fileURLWithPath: args[3]))
    app.delegate = delegate
    DispatchQueue.global().asyncAfter(deadline: .now() + 30) {
        FileHandle.standardError.write(Data("WKWebView 截图超时\n".utf8))
        exit(1)
    }
    withExtendedLifetime(delegate) { app.run() }
}
