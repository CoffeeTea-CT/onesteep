import AppKit
import WebKit

// 真实 WKWebView 加载生产界面，隔离传输只提供历史快照与迟到回执。
@MainActor
private final class DirectHistoryAcceptance: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    private let ui: URL
    private let output: URL
    private let web: WKWebView
    private let window = NSWindow(contentRect: CGRect(x: 80, y: 120, width: 1020, height: 720),
                                  styleMask: [.borderless], backing: .buffered, defer: false)

    init(ui: URL, output: URL) {
        self.ui = ui
        self.output = output
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.userContentController.addUserScript(WKUserScript(source: """
            window.fetch = () => Promise.reject(new Error('隔离验收禁止发起联网请求'));
            """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: configuration)
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            let css = try read("style.css")
            let icon = try Data(contentsOf: ui.appendingPathComponent("app-icon.png")).base64EncodedString()
            let page = try read("index.html")
                .replacingOccurrences(of: #"<script\b[^>]*>[^<]*</script>"#, with: "", options: .regularExpression)
                .replacingOccurrences(of: #"<link rel="stylesheet" href="style.css">"#, with: "<style>\(css)</style>")
                .replacingOccurrences(of: #"src="app-icon.png""#, with: "src=\"data:image/png;base64,\(icon)\"")
            window.contentView = web
            window.title = "隔离对话追读验收"
            window.orderBack(nil)
            web.navigationDelegate = self
            web.loadHTMLString(page, baseURL: ui)
        } catch { fail(error) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let scheme = action.request.url?.scheme
        decisionHandler(scheme == "file" || scheme == "about" ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        Task {
            do {
                let scripts = try ["documents.js", "workspace-collaboration.js", "feishu-settings.js",
                                   "direct-context.js", "native-goals.js"].map(read)
                let app = try read("app.js").replacingOccurrences(of: #"\nstart\(\);\s*$"#, with: "",
                                                                   options: .regularExpression)
                _ = try await web.evaluateJavaScript((scripts + [app, "true"]).joined(separator: "\n;"))
                let evidence = try await web.callAsyncJavaScript(fixture, arguments: [:], in: nil, contentWorld: .page)
                print(evidence ?? "无验收回执")
                try await snapshot("direct-history-wk.png")
                let fixtureURL = ui.deletingLastPathComponent().appendingPathComponent("tests/wk_direct_followups.js")
                let followups = try String(contentsOf: fixtureURL, encoding: .utf8)
                print(try await web.callAsyncJavaScript(followups, arguments: [:], in: nil, contentWorld: .page) ?? "")
                try await snapshot("direct-followups-wk.png")
                window.setContentSize(NSSize(width: 980, height: 660))
                _ = try await web.evaluateJavaScript("document.querySelector('.app-shell').classList.add('sidebar-collapsed'); true")
                try await Task.sleep(nanoseconds: 350_000_000)
                try await snapshot("direct-followups-narrow-wk.png")
                _ = try await web.evaluateJavaScript("""
                    direct.view.run = null; direct.view.pending = [];
                    renderDirectComposer(direct.view);
                    document.querySelector('.dsh-permission-trigger').click();
                    if (document.querySelector('.permission-popover').hidden) throw Error('权限菜单未展开');
                    true
                    """)
                try await Task.sleep(nanoseconds: 250_000_000)
                try await snapshot("direct-followups-permission-wk.png")
                NSApplication.shared.terminate(nil)
            } catch { fail(error) }
        }
    }

    private func read(_ filename: String) throws -> String {
        try String(contentsOf: ui.appendingPathComponent(filename), encoding: .utf8)
    }

    private func snapshot(_ name: String) async throws {
        let image = try await web.takeSnapshot(configuration: nil)
        guard let tiff = image.tiffRepresentation,
              let data = NSBitmapImageRep(data: tiff)?.representation(using: .png, properties: [:]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try data.write(to: output.appendingPathComponent(name))
    }

    private func fail(_ error: Error) -> Never {
        let detail = (error as NSError).userInfo["WKJavaScriptExceptionMessage"] as? String ?? String(describing: error)
        FileHandle.standardError.write(Data("\(detail)\n".utf8))
        exit(1)
    }

    private let fixture = """
        const firstId = '11111111-1111-4111-8111-111111111111';
        const otherId = '22222222-2222-4222-8222-222222222222';
        const revisions = Object.fromEntries(['a', 'b', 'c', 'd', 'e'].map(key => [key, key.repeat(64)]));
        const snapshots = new Map();
        const calls = [];
        const turn = (text, reply) => ({text, reply, images: [], steps: []});
        const dto = (id, title, history_revision, turns) => ({id, title, history_revision, turns,
          agent:'codex', workspace:'core', cwd:'/fixture/core', model:'fixture-model', effort:'medium'});
        const baseline = Array.from({length:28}, (_, index) =>
          turn('原会话提问 ' + index, '公开的验收正文 ' + index + '，用于模拟多轮已完成的普通历史。'));
        snapshots.set(firstId, dto(firstId, '持续读取的会话', revisions.a, baseline));
        snapshots.set(otherId, dto(otherId, '切换后的会话', revisions.d, [turn('另一条会话', '另一条会话现有回答')]));
        let delayOld = false;
        let resolveOld;
        let oldSignal;
        const wait = async (test, message) => {
          for (let n = 0; n < 240; n += 1) {
            if (test()) return;
            await new Promise(done => setTimeout(done, 40));
          }
          throw Error(message + ' · ' + JSON.stringify(calls.slice(-10)));
        };
        const copy = value => JSON.parse(JSON.stringify(value));
        const take = () => document.querySelector('#direct-scroll');
        const visible = text => document.querySelector('#direct-turns').textContent.includes(text);
        const count = text => document.querySelector('#direct-turns').textContent.split(text).length - 1;
        const wasCalled = (id, revision) => calls.some(item => item.id === id && item.since === revision);

        workspaceState = {legacy:true, workspaces:[{id:'core', name:'隔离目录', path:'/fixture/core', legacy:true}]};
        const models = {codex:{available:true, default_model:'fixture-model', default_effort:'medium',
          models:[{id:'fixture-model', label:'Fixture', efforts:['medium']}]}};
        direct.catalog = models;
        token = 'fixture-session';
        csrf = 'fixture-csrf';
        request = async (path, options = {}) => {
          const parsed = new URL(path, 'http://fixture.invalid');
          if (options.body !== undefined || path.includes('/send')) {
            calls.push({path, write:true});
            throw Error('历史查询不得发送本机 Agent 消息');
          }
          if (parsed.pathname === '/v2/models') return models;
          if (parsed.pathname === '/v2/direct/threads') return [...snapshots.values()].map(({turns, ...value}) => copy(value));
          const match = /^\\/v2\\/direct\\/threads\\/codex\\/([a-f0-9-]+)(\\/changes)?$/.exec(parsed.pathname);
          if (!match || !snapshots.has(match[1])) { calls.push({path, unexpected:true}); throw Error(path); }
          const [, id, changes] = match;
          if (!changes) return copy(snapshots.get(id));
          const since = parsed.searchParams.get('since');
          calls.push({id, since, origin:parsed.searchParams.get('origin')});
          if (delayOld && id === firstId) {
            oldSignal = options.signal;
            return new Promise(resolve => { resolveOld = resolve; });
          }
          const snapshot = snapshots.get(id);
          if (id === firstId && since === revisions.a && snapshot.history_revision === revisions.b) {
            return {thread:copy({...snapshot, turns:snapshot.turns.slice(baseline.length)}), replace_from:baseline.length};
          }
          return snapshot.history_revision === since ? {unchanged:true} : {thread:copy(snapshot)};
        };

        // 后台夹具不抢窗口焦点，显式驱动页面可见态来核对触发追读的条件。
        let fixtureVisible = false;
        Object.defineProperty(document, 'hidden', {configurable:true, get:() => !fixtureVisible});
        bindDirectScroll();
        await refreshThreads(true);
        if (!await loadDirectThread('codex', firstId, true)) throw Error('第一条原生会话无法打开');
        if (wasCalled(firstId, revisions.a)) throw Error('隐藏页面仍在读取本机会话变更');
        fixtureVisible = true;
        syncDirectHistoryWatch();
        await wait(() => wasCalled(firstId, revisions.a), '活动会话未开始读取 history_revision');
        if (!calls.some(item => item.id === firstId && item.origin === '1')) throw Error('追读遗漏原会话 origin');
        const feed = document.querySelector('#direct-turns'), viewport = take();
        await wait(() => feed.firstElementChild && viewport.clientHeight > 0 &&
          viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop < 4, '打开原生历史后未定位到最新消息');
        const savedHeight = viewport.scrollHeight;
        const delayedImage = document.createElement('img');
        delayedImage.style.display = 'block';
        feed.firstElementChild.append(delayedImage);
        delayedImage.src = 'data:image/svg+xml,' + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120"></svg>');
        await delayedImage.decode();
        await wait(() => viewport.scrollHeight > savedHeight + 80 &&
          viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop < 4,
          '原生历史图片迟到后未跟随最新消息');
        const first = direct.view;
        first.quotes = ['保留这段原文 @Claude Code'];
        first.text = '编辑中的草稿';
        renderDirectComposer(first);
        const input = document.querySelector('.dsh-composer-input');
        input.focus({preventScroll:true});
        input.setSelectionRange(2, 5);
        const draftState = () => ({sameInput:document.querySelector('.dsh-composer-input') === input,
          text:input.value, focused:document.activeElement === input, caret:[input.selectionStart,input.selectionEnd],
          quote:document.querySelector('.composer-quotes .quote-excerpt')?.textContent});
        const expectedDraft = {sameInput:true, text:'编辑中的草稿', focused:true, caret:[2,5], quote:first.quotes[0]};
        if (JSON.stringify(draftState()) !== JSON.stringify(expectedDraft))
          throw Error('验收夹具未获得输入框草稿、焦点、选区和引文 · ' + JSON.stringify(draftState()));
        const scroller = take();
        const height = scroller.scrollHeight - scroller.clientHeight;
        if (height < 1200) throw Error('验收会话没有形成足够的可滚动历史');
        scroller.dispatchEvent(new WheelEvent('wheel', {deltaY:-120}));
        scroller.scrollTop = Math.round(height / 3);
        const anchor = scroller.scrollTop;
        setTimeout(() => snapshots.set(firstId, dto(firstId, '持续读取的会话', revisions.b,
          [...baseline, turn('本机原生追加的一轮', '异步追加的唯一回复')])), 70);
        await wait(() => visible('异步追加的唯一回复'), '占用活动窗口时没有自动读取原生新增历史');
        if (count('异步追加的唯一回复') !== 1 || !visible('公开的验收正文 0') || Math.abs(scroller.scrollTop - anchor) > 3)
          throw Error('原生历史新增导致消息重复或阅读位置变动');
        if (JSON.stringify(draftState()) !== JSON.stringify(expectedDraft))
          throw Error('原生历史追读改变了草稿、焦点、选区或引文 · ' + JSON.stringify(draftState()));

        delayOld = true;
        await wait(() => Boolean(resolveOld), '未等到切换前的进行中旧请求');
        if (!await loadDirectThread('codex', otherId)) throw Error('切换原生会话失败');
        await wait(() => wasCalled(otherId, revisions.d), '切换后活动会话没有开始追读');
        resolveOld({thread:dto(firstId, '持续读取的会话', revisions.c,
          [...baseline, turn('迟到的旧会话', '迟到数据不得覆盖新会话')])});
        setTimeout(() => snapshots.set(otherId, dto(otherId, '切换后的会话', revisions.e,
          [turn('另一条会话', '另一条会话现有回答'), turn('当前会话追加', '新会话仍在追读')])), 70);
        await wait(() => visible('新会话仍在追读'), '迟到旧响应后新会话未持续追读');
        if (direct.view.thread.id !== otherId || visible('迟到数据不得覆盖新会话') ||
            first.thread.history_revision !== revisions.b)
          throw Error('会话切换后没有丢弃原来的在途结果');
        if (calls.some(item => item.write || item.unexpected)) throw Error('出现非预期请求');
        const openCalls = [], view = direct.view, originalThread = view.thread;
        const originalRequest = request;
        request = async (path, options) => {
          if (path !== '/v2/direct/open-origin') return originalRequest(path, options);
          openCalls.push({...options.body});
          return {...options.body, destination:'native'};
        };
        for (const [agent, native_cli, label] of [
          ['codex',false,'在 Codex 中打开'], ['claude_code',false,'在 Claude Code 中打开'],
          ['antigravity',false,'在 Antigravity IDE 中打开'], ['antigravity',true,'在 Antigravity CLI 中打开']
        ]) {
          view.thread = {...originalThread, agent, native_cli};
          renderDirectHeader(view);
          const open = document.querySelector('#direct-head .dsh-head-action');
          if (open?.textContent !== label) throw Error('原生入口标签有误 ' + agent);
          open.focus();
          open.click();
          await wait(() => !open.disabled, '原生打开未返回');
          const call = openCalls.at(-1);
          if (call.thread_id !== originalThread.id || call.agent !== agent || Boolean(call.origin) !== Boolean(view.origin))
            throw Error('错误的原生会话 ' + JSON.stringify(call));
        }
        view.thread = {...originalThread, agent:'dsh'};
        renderDirectHeader(view);
        if (document.querySelector('#direct-head .dsh-head-action')) throw Error('DSH 标题栏显示了原端入口');
        view.thread = originalThread;
        renderDirectHeader(view);
        request = originalRequest;
        return JSON.stringify({auto_refresh:true, preserved_reader_scroll:anchor, same_draft_caret:[2,5],
          quote_retained:true, suffix_and_full_response:true, stale_response_ignored:true,
          old_request_cancelled:Boolean(oldSignal?.aborted), send_count:0, history_requests:calls.length,
          clicked_origin_actions:openCalls.length});
        """
}

MainActor.assumeIsolated {
    let arguments = CommandLine.arguments
    guard arguments.count == 3 else { fatalError("需要 UI 目录和截图目录") }
    let app = NSApplication.shared
    let delegate = DirectHistoryAcceptance(ui: URL(fileURLWithPath: arguments[1], isDirectory: true),
                                           output: URL(fileURLWithPath: arguments[2], isDirectory: true))
    app.delegate = delegate
    DispatchQueue.global().asyncAfter(deadline: .now() + 45) {
        FileHandle.standardError.write(Data("WKWebView 对话追读验收超时\n".utf8))
        exit(1)
    }
    withExtendedLifetime(delegate) { app.run() }
}
