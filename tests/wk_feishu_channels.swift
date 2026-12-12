import AppKit
import WebKit

// Renders the real settings UI against a local fixture without contacting Feishu.
@MainActor
final class FeishuChannelSnapshots: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    private let ui: URL
    private let output: URL
    private let window = NSWindow(contentRect: CGRect(x: 0, y: 0, width: 1120, height: 820),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
    private let web: WKWebView

    init(ui: URL, output: URL) {
        self.ui = ui
        self.output = output
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.userContentController.addUserScript(WKUserScript(source:
            "window.fetch = () => Promise.reject(new Error('通道验收禁止联网'));",
            injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: configuration)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            let css = try read("style.css")
            let icon = try Data(contentsOf: ui.appendingPathComponent("app-icon.png")).base64EncodedString()
            let markup = try read("index.html")
                .replacingOccurrences(of: #"<script\b[^>]*>[^<]*</script>"#, with: "", options: .regularExpression)
                .replacingOccurrences(of: #"<link rel="stylesheet" href="style.css">"#, with: "<style>\(css)</style>")
                .replacingOccurrences(of: #"src="app-icon.png""#, with: "src=\"data:image/png;base64,\(icon)\"")
            window.contentView = web
            window.orderBack(nil)
            web.navigationDelegate = self
            web.loadHTMLString(markup, baseURL: ui)
        } catch { fail(error) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let scheme = action.request.url?.scheme
        decisionHandler(scheme == "file" || scheme == "about" ? .allow : .cancel)
    }

    private func read(_ name: String) throws -> String {
        try String(contentsOf: ui.appendingPathComponent(name), encoding: .utf8)
    }

    private func js(_ source: String) async throws {
        _ = try await web.evaluateJavaScript(source)
    }

    private func settle() async throws {
        try await Task.sleep(nanoseconds: 130_000_000)
    }

    private func waitFor(_ condition: String) async throws {
        for _ in 0..<22 {
            if try await web.evaluateJavaScript(condition) as? Bool == true { return }
            try await settle()
        }
        let focus = try await web.evaluateJavaScript("""
            JSON.stringify({element:document.activeElement?.outerHTML?.slice(0,420),
              active:document.hasFocus(),matchesFocus:document.activeElement.matches(':focus'),
              outline:getComputedStyle(document.activeElement).outline,events:window.channelFocusEvents})
            """) as? String ?? ""
        throw NSError(domain: "配对码快照", code: 1, userInfo: [NSLocalizedDescriptionKey: condition + " · " + focus])
    }

    private func mouseClick(_ title: String, in selector: String = ".feishu-channels") async throws {
        let values = String(decoding: try JSONEncoder().encode([title, selector]), as: UTF8.self)
        let raw = try await web.evaluateJavaScript("""
            (() => {
              const [title,selector] = \(values);
              const button = [...document.querySelector(selector).querySelectorAll('button')]
                .find(control => (control.textContent.trim() === title || control.getAttribute('aria-label') === title) && !control.disabled);
              const rect = button?.getBoundingClientRect();
              if (!rect) throw Error('找不到原生鼠标目标');
              return [rect.left + rect.width/2, rect.top + rect.height/2];
            })()
            """) as? [Double]
        guard let raw, raw.count == 2 else { throw CocoaError(.validationMissingMandatoryProperty) }
        let point = NSPoint(x: raw[0], y: web.bounds.height - raw[1])
        for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
            guard let event = NSEvent.mouseEvent(with: type, location: point, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
                eventNumber: 1, clickCount: 1, pressure: type == .leftMouseDown ? 1 : 0) else {
                throw CocoaError(.validationMissingMandatoryProperty)
            }
            window.sendEvent(event)
        }
    }

    private func key(_ character: String, code: UInt16) throws {
        guard let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [],
            timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
            characters: character, charactersIgnoringModifiers: character, isARepeat: false, keyCode: code) else {
            throw CocoaError(.validationMissingMandatoryProperty)
        }
        web.keyDown(with: event)
    }

    private func save(_ title: String, width: Int, height: Int) async throws {
        let settings = WKSnapshotConfiguration()
        settings.rect = CGRect(x: 0, y: 0, width: width, height: height)
        settings.snapshotWidth = NSNumber(value: width)
        let image = try await web.takeSnapshot(configuration: settings)
        guard let tiff = image.tiffRepresentation, let bitmap = NSBitmapImageRep(data: tiff),
              let png = bitmap.representation(using: .png, properties: [:]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try png.write(to: output.appendingPathComponent(title))
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        Task {
            do {
                let app = try read("app.js").replacingOccurrences(of: #"\nstart\(\);\s*$"#, with: "", options: .regularExpression)
                let scripts = try read("workspace-collaboration.js") + "\n" + read("feishu-settings.js") + "\n" + app
                try await js(scripts + "\n;true")
                try await scenario()
                print("WK 通讯通道 · 真实渲染与模拟 API 通过")
                NSApplication.shared.terminate(nil)
            } catch { fail(error) }
        }
    }

    private func scenario() async throws {
        try await js("""
        (() => {
          const workspaces = [
            {id:'pm',name:'Primary-Project',path:'/fixture/project',legacy:true},
            {id:'ws-demo-content',name:'内容创作',path:'/fixture/content'},
            {id:'ws-demo-ops',name:'日常运营',path:'/fixture/ops'},
          ];
          window.channelCalls = [];
          window.pairStatus = 'waiting';
          window.fixtureClipboard = '';
          window.pairCounter = 0;
          writeClipboard = async (text) => { fixtureClipboard = text; return true; };
          window.channelFixture = [
            {id:'managed',name:'团队助手',workspace:'pm',managed:true,removable:true,
             enabled:true,connected:true,status:'connected',bot_name:'团队机器人',chat_id:'oc_fixture_team',app_secret:'never_render'},
            {id:'personal',name:'个人助手',workspace:'ws-demo-content',enabled:false,connected:false,status:'paused'},
            {id:'ops',name:'值班提醒',workspace:'ws-demo-ops',enabled:true,connected:false,status:'disconnected',
             last_error:'上次检查未收到连接响应。'},
            {id:'missing',name:'临时机器人',workspace:'ws-removed',workspace_name:'临时目录',enabled:true,
             connected:false,status:'workspace_unavailable'},
          ];
          request = async (path, options) => {
            if (path !== '/v2/feishu/channels') throw Error('快照禁止其它请求');
            const body = options?.body;
            if (body) channelCalls.push(body);
            if (body?.action === 'pair_start') {
              if (body.credentials?.app_secret !== 'fake-value' || 'owner_open_id' in body || 'chat_id' in body) {
                throw Error('暂时无法连接机器人');
              }
              pairStatus = 'waiting';
              return {pairing_id:'pair-fixture-' + ++pairCounter,status:'waiting',code:'CT-0123456789ABCDEF',
                expires_at:new Date(Date.now()+60_000).toISOString(),bot_name:'示例机器人'};
            }
            if (body?.action === 'pair_status') return {status:pairStatus};
            if (body?.action === 'pair_cancel') return {status:'expired'};
            if (body?.action === 'save' && !body.id) {
              if (body.pairing_id !== 'pair-fixture-2' || 'credentials' in body || 'chat_id' in body || 'owner_open_id' in body)
                throw Error('保存只接受匹配后的配对标识');
              channelFixture.push({id:'new',name:body.name,workspace:body.workspace,enabled:true,connected:true,status:'connected'});
            }
            if (body?.action === 'save' && body.id) {
              const row = channelFixture.find(item=>item.id===body.id);
              if ('workspace' in body && !workspaces.some(item=>item.id===body.workspace)) throw Error('绑定必须指向真实登记目录');
              Object.assign(row,{name:body.name,...('workspace' in body?{workspace:body.workspace}:{})});
            }
            if (body?.action === 'remove') channelFixture = channelFixture.filter(row=>row.id!==body.id);
            if (body?.action === 'pause' || body?.action === 'resume') {
              const active = body.action === 'resume';
              Object.assign(channelFixture.find(row=>row.id===body.id),
                {enabled:active,connected:active,status:active?'connected':'paused'});
            }
            return {channels:channelFixture.map(row=>({...row})),available:true};
          };
          window.channelClick = (label, root = document.querySelector('.feishu-channels')) => {
            const button = [...root.querySelectorAll('button')].find(node=>node.textContent.trim()===label);
            if (!button || button.disabled) throw Error('无法点击 '+label);
            button.click();
          };
          window.channelModal = () => document.querySelector('.feishu-channel-dialog');
          window.channelSubmit = () => channelModal().querySelector('form').requestSubmit();
          const settings = {legacy:true,collaboration_matrix:{workspaces:{}},workspaces,
            routing:{accounts:{work:'pm',personal:'pm'},cross_account:{}},health:{channels:[],codex:{},claude_code:{},
            antigravity:{},launch_agent:{}},models:{},workflows:{},default_owners:{}};
          document.querySelector('#settings-dialog').showModal();
          renderSettings(settings, 'routing');
          return true;
        })()
        """)
        try await settle()
        try await js("""
        if (!document.querySelector('.feishu-channel-route').textContent.includes('Primary-Project') ||
            document.querySelectorAll('.feishu-channel-row').length !== 4 ||
            /工作账号|个人账号|本人飞书机器人|never_render|单聊|群聊|oc_fixture_team|已迁移规则|默认工作区/.test(document.querySelector('.feishu-channels').textContent) ||
            document.querySelector('.feishu-legacy-routing') || document.querySelector('#settings-panel-routing').tabIndex >= 0) {
          throw Error('通讯通道首开必须显示绑定目录，整个面板不能进 Tab 顺序');
        }
        window.focusedChannel = () => document.activeElement?.dataset.feishuFocus;
        window.channelFocusEvents = [];
        for (const type of ['keydown','pointerdown','click','cancel','close','focusin','blur']) document.addEventListener(type, event => {
          channelFocusEvents.push([type,event.key,event.isTrusted,event.target?.tagName,event.target?.name,
            event.target?.dataset?.feishuFocus, event.target?.dataset?.feishuFocusReturn]);
          if (channelFocusEvents.length>24) channelFocusEvents.shift();
        },true);
        window.hasReturnOutline = (key, kind, outline) => focusedChannel() === key &&
          document.activeElement.dataset.feishuFocusReturn === kind && getComputedStyle(document.activeElement).outlineStyle === outline;
        true
        """)
        try await save("01-通讯通道.png", width: 1120, height: 820)
        try await mouseClick("新增通道")
        try await waitFor("channelModal().open && document.activeElement.name === 'name'")
        try key("\t", code: 48)
        try await waitFor("document.activeElement.name === 'app_id'")
        try key("\u{1B}", code: 53)
        try await waitFor("!channelModal().open && focusedChannel() === 'add'")
        try await waitFor("hasReturnOutline('add','keyboard','solid')")
        try await save("01a-Esc键盘焦点.png", width: 1120, height: 820)
        try await mouseClick("修改")
        try await waitFor("channelModal().open && document.activeElement.name === 'name'")
        try await mouseClick("取消", in: ".feishu-channel-dialog[open]")
        try await waitFor("!channelModal().open && focusedChannel() === 'edit:managed'")
        try await waitFor("hasReturnOutline('edit:managed','pointer','none')")
        try await save("01b-鼠标取消无蓝框.png", width: 1120, height: 820)
        try key("\t", code: 48)
        try await waitFor("focusedChannel() !== 'edit:managed' && !document.querySelector('[data-feishu-focus-return]')")
        try await mouseClick("修改")
        try await waitFor("channelModal().open")
        try await mouseClick("关闭", in: ".feishu-channel-dialog[open]")
        try await waitFor("!channelModal().open && hasReturnOutline('edit:managed','pointer','none')")
        try key("\r", code: 36)
        try await waitFor("channelModal().open && document.activeElement.name === 'name'")
        try await js("""
        const bindingSelect = channelModal().querySelector('select');
        if (channelModal().querySelector('[type=password]') || bindingSelect.value !== 'pm' ||
            [...bindingSelect.options].filter(option=>!option.disabled).map(option=>option.value).join(',') !== 'pm,ws-demo-content,ws-demo-ops') {
          throw Error('编辑应仅允许真实注册目录，且不回显凭据');
        }
        channelModal().querySelector('[name=name]').value = '团队收件';
        true
        """)
        try await mouseClick("保存修改", in: ".feishu-channel-dialog[open]")
        try await waitFor("!channelModal().open && hasReturnOutline('edit:managed','pointer','none')")
        try await save("01c-鼠标保存无蓝框.png", width: 1120, height: 820)
        try await js("""
        if ('workspace' in channelCalls.at(-1) || !document.querySelector('.feishu-channel-detail h3').textContent.includes('团队收件')) {
          throw Error('只改名时应保留绑定目录');
        }
        if (focusedChannel() !== 'edit:managed') throw Error('修改保存后应恢复到重绘后的修改按钮');
        channelClick('修改');
        channelModal().querySelector('select').value = 'ws-demo-content';
        channelSubmit();
        true
        """)
        try await settle()
        try await js("""
        if (channelCalls.at(-1).workspace !== 'ws-demo-content' || focusedChannel() !== 'edit:managed' ||
            !document.querySelector('.feishu-channel-route').textContent.includes('内容创作')) {
          throw Error('显式改绑必须传真实目录并恢复到修改按钮');
        }
        true
        """)
        try await save("01a-修改后恢复焦点.png", width: 1120, height: 820)
        try await js("""
        channelClick('暂停接单');
        true
        """)
        try await settle()
        try await js("channelClick('恢复接单'); true")
        try await settle()
        try await js("""
        channelClick('新增通道');
        const credentials = channelModal();
        credentials.querySelector('[name=name]').value = '验收通道';
        credentials.querySelector('[name=app_id]').value = 'cli_demo';
        credentials.querySelector('[name=app_secret]').value = 'bad-value';
        channelSubmit();
        true
        """)
        try await settle()
        try await js("""
        if (!channelModal().textContent.includes('暂时无法连接机器人')) throw Error('生成失败应保留应用凭据步骤');
        channelModal().querySelector('[name=app_secret]').value = 'fake-value';
        channelSubmit();
        true
        """)
        try await waitFor("!!channelModal().querySelector('.feishu-pairing-code')")
        try await js("""
        if (channelModal().querySelector('input') || channelModal().querySelector('select') ||
            !channelModal().querySelector('button[type=submit]').disabled ||
            !channelModal().textContent.includes('正在等待配对')) throw Error('等待配对时只应显示码与等待状态');
        channelClick('复制配对码', channelModal());
        true
        """)
        try await settle()
        try await js("if (fixtureClipboard !== 'CT-0123456789ABCDEF') throw Error('复制的配对码发生改变'); true")
        try await save("02-发送配对码.png", width: 1120, height: 820)
        try await js("pairStatus = 'expired'; true")
        try await waitFor("channelModal().textContent.includes('配对码已过期')")
        try await js("""
        if (channelModal().querySelector('code')) throw Error('过期后必须撤掉原配对码');
        channelSubmit();
        const secret = channelModal().querySelector('[name=app_secret]');
        if (!secret || secret.value) throw Error('重新获取前不应保留已提交的密钥');
        secret.value = 'fake-value';
        channelSubmit();
        true
        """)
        try await waitFor("pairCounter === 2 && !!channelModal().querySelector('.feishu-pairing-code')")
        try await js("pairStatus = 'matched'; true")
        try await waitFor("channelModal().textContent.includes('已配对') && !channelModal().querySelector('code')")
        try await js("""
        channelSubmit();
        if (!channelModal().textContent.includes('已配对 · 示例机器人')) throw Error('匹配后才能选择目录');
        channelClick('上一步', channelModal());
        if (document.activeElement.textContent !== '下一步') throw Error('向导返回应聚焦此步操作按钮');
        channelSubmit();
        if (document.activeElement.name !== 'workspace') throw Error('进入绑定目录应聚焦目录选择器');
        channelModal().querySelector('[name=workspace]').value = 'ws-demo-content';
        channelSubmit();
        true
        """)
        try await settle()
        try await js("""
        if (channelCalls.at(-1).workspace !== 'ws-demo-content' || focusedChannel() !== 'add' ||
            !document.querySelector('.feishu-channel-detail h3').textContent.includes('验收通道')) {
          throw Error('保存后应选中该通道并显示已登记目录');
        }
        channelClick('移除');
        if (!channelModal().open || channelCalls.at(-1).action !== 'save' || document.activeElement.textContent !== '取消')
          throw Error('移除需要确认，键盘默认焦点是取消');
        channelSubmit();
        true
        """)
        try await settle()
        try await waitFor("!channelModal().open && focusedChannel() === 'row:managed'")
        window.setFrame(CGRect(x: 0, y: 0, width: 520, height: 780), display: true)
        try await js("""
        document.querySelector('[data-feishu-channel="missing"]').click();
        const columns = document.querySelector('.feishu-channel-columns');
        const [list, details] = columns.children;
        if (document.querySelectorAll('.feishu-channel-row').length !== 4 ||
            details.getBoundingClientRect().top < list.getBoundingClientRect().bottom ||
            !details.textContent.includes('绑定工作区已解绑') ||
            columns.scrollWidth > columns.clientWidth) throw Error('窄窗应该堆叠通道与详细信息，保持仅纵向滚动');
        true
        """)
        try await save("03-窄窗绑定目录解绑.png", width: 520, height: 780)
        try await js("channelFixture = channelFixture.filter(item=>item.id==='managed'); channelClick('刷新'); true")
        try await settle()
        try await js("channelClick('移除'); channelSubmit(); true")
        try await waitFor("!channelModal().open && focusedChannel() === 'empty-add'")
        try await js("""
        if (!document.querySelector('.feishu-channel-empty').textContent.includes('还没有通讯通道') ||
            document.querySelector('.feishu-legacy-routing')) throw Error('空列表不应展示迁移分流或个人凭据');
        true
        """)
        try await mouseClick("新增第一个通道")
        try await waitFor("channelModal().open && channelModal().getBoundingClientRect().right <= innerWidth && document.activeElement.name === 'name'")
        try key("\t", code: 48)
        try await waitFor("document.activeElement.name === 'app_id'")
        try await mouseClick("取消", in: ".feishu-channel-dialog[open]")
        try await waitFor("!channelModal().open && hasReturnOutline('empty-add','pointer','none')")
        try await save("04-无通道.png", width: 520, height: 780)
    }

    private func fail(_ error: Error) {
        FileHandle.standardError.write(Data("\(error)\n".utf8))
        exit(1)
    }
}

MainActor.assumeIsolated {
    let args = CommandLine.arguments
    guard args.count == 3 else { fatalError("需要 UI 目录和截图目录") }
    let app = NSApplication.shared
    let delegate = FeishuChannelSnapshots(ui: URL(fileURLWithPath: args[1], isDirectory: true),
                                          output: URL(fileURLWithPath: args[2], isDirectory: true))
    app.delegate = delegate
    DispatchQueue.global().asyncAfter(deadline: .now() + 25) { exit(2) }
    withExtendedLifetime(delegate) { app.run() }
}
