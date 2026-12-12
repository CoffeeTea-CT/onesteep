import Cocoa
import Foundation
import ServiceManagement
import CryptoKit
import WebKit

private final class WindowDragRegions: NSObject, WKScriptMessageHandler {
    static let name = "steepWindowDragRegions"
    static let world = WKContentWorld.world(name: name)
    static let script = WKUserScript(source: #"""
        const send = window.webkit.messageHandlers.steepWindowDragRegions;
        const find = (selector) => document.querySelector(selector);
        const pack = ({x, y, width, height}) => [x, y, width, height];
        const visible = (element) => element?.getClientRects().length;
        const controls = 'a, button, input, select, textarea, summary, [tabindex], [contenteditable]';
        let scheduled = false;
        let previous = '';

        function update() {
          scheduled = false;
          const regions = [];
          const exclusions = [];
          function include(element, bottom) {
            if (!visible(element)) return;
            const box = element.getBoundingClientRect();
            regions.push([box.x, box.y, box.width, Math.min(box.bottom, bottom) - box.y]);
          }
          if (!find('dialog[open]')) {
            const sidebar = find('.sidebar');
            const direct = find('#direct-main');
            const head = find('.direct-head');
            const tasks = find('#main');
            const topbar = find('.topbar');
            include(sidebar, 96);
            if (direct?.dataset.empty === 'true') include(direct, 96);
            else if (visible(head)) include(head, head.getBoundingClientRect().bottom);
            if (visible(tasks) && visible(topbar)) include(topbar, topbar.getBoundingClientRect().bottom);

            for (const selector of ['.brand-row', '.view-switch', '.direct-head', '.topbar']) {
              find(selector)?.querySelectorAll(controls).forEach((element) => {
                if (visible(element)) exclusions.push(pack(element.getBoundingClientRect()));
              });
            }
            // 窄窗右栏会盖住标题栏。侧面板的整个可交互区域都应把鼠标事件交给 WebKit。
            for (const element of document.querySelectorAll(
              '.direct-heading, .title-block, .sidebar-resizer, .doc-divider, .doc-split-pane, #direct-main > aside'
            )) {
              if (visible(element)) exclusions.push(pack(element.getBoundingClientRect()));
            }
          }
          const next = {regions, exclusions, width: innerWidth, height: innerHeight};
          const key = JSON.stringify(next);
          if (key === previous) return;
          previous = key;
          send.postMessage(next);
        }

        function schedule() {
          if (scheduled) return;
          scheduled = true;
          requestAnimationFrame(update);
        }
        const changes = new MutationObserver(schedule);
        changes.observe(document.body, {
          subtree: true, childList: true, attributes: true,
          attributeFilter: ['hidden', 'open', 'class', 'style', 'data-empty'],
        });
        // 主题切换可能只改变品牌行或标题栏内按钮的位置，外层尺寸不一定变化。
        changes.observe(document.documentElement, {
          attributes: true, attributeFilter: ['data-style', 'data-theme', 'data-system-theme'],
        });
        const resize = new ResizeObserver(schedule);
        for (const selector of ['.sidebar', '#direct-main', '#main', '.direct-head', '.topbar', '.doc-split-pane']) {
          const element = find(selector);
          if (element) resize.observe(element);
        }
        window.addEventListener('resize', schedule);
        update();
        """#, injectionTime: .atDocumentEnd, forMainFrameOnly: true, in: world)

    private var regions: [CGRect] = []
    private var exclusions: [CGRect] = []
    private var viewport = CGSize.zero

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame,
              let body = message.body as? [String: Any],
              let width = body["width"] as? NSNumber, let height = body["height"] as? NSNumber else { return }
        func rects(_ key: String) -> [CGRect] {
            (body[key] as? [[NSNumber]] ?? []).compactMap { coordinates in
                let values = coordinates.map(\.doubleValue)
                guard values.count == 4, values.allSatisfy(\.isFinite), values[2] > 0, values[3] > 0 else { return nil }
                return CGRect(x: values[0], y: values[1], width: values[2], height: values[3])
            }
        }
        viewport = CGSize(width: width.doubleValue, height: height.doubleValue)
        regions = rects("regions")
        exclusions = rects("exclusions")
    }

    func reset() { regions = [] }

    func contains(_ point: CGPoint, in bounds: CGRect) -> Bool {
        guard abs(bounds.width - viewport.width) < 1, abs(bounds.height - viewport.height) < 1,
              bounds.insetBy(dx: 5, dy: 5).contains(point) else { return false }
        return regions.contains { $0.contains(point) } && !exclusions.contains { $0.contains(point) }
    }
}

private final class RunnerWindow: NSWindow {
    let dragRegions = WindowDragRegions()
    private(set) var inputRevision: UInt = 0
    private var contextClick: (point: NSPoint, time: TimeInterval)?

    func takeContextClick() -> NSPoint? {
        defer { contextClick = nil }
        guard let click = contextClick, ProcessInfo.processInfo.systemUptime - click.time < 2 else { return nil }
        return click.point
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .rightMouseDown, .leftMouseDown, .otherMouseDown, .keyDown, .scrollWheel:
            inputRevision &+= 1
            contextClick = nil
            if event.type == .rightMouseDown || (event.type == .leftMouseDown && event.modifierFlags.contains(.control)) {
                contextClick = (event.locationInWindow, ProcessInfo.processInfo.systemUptime)
            }
        default: break
        }
        if event.type == .leftMouseDown, !event.modifierFlags.contains(.control), event.clickCount == 1, isMovable,
           !styleMask.contains(.fullScreen), attachedSheet == nil, let content = contentView {
            let location = content.convert(event.locationInWindow, from: nil)
            let y = content.isFlipped ? location.y : content.bounds.maxY - location.y
            let point = CGPoint(x: location.x, y: y)
            let buttons: [NSWindow.ButtonType] = [.closeButton, .miniaturizeButton, .zoomButton]
            let hitsWindowButton = buttons.contains { kind in
                guard let button = standardWindowButton(kind), !button.isHidden else { return false }
                return button.bounds.contains(button.convert(event.locationInWindow, from: nil))
            }
            if !hitsWindowButton, dragRegions.contains(point, in: content.bounds) {
                if !isKeyWindow, !event.modifierFlags.contains(.command) { makeKeyAndOrderFront(nil) }
                performDrag(with: event)
                return
            }
        }
        super.sendEvent(event)
    }
}

// Finder 路径只在原生事件里读取，Web 内容不接触登记授权。
final class FinderDropWebView: WKWebView {
    var onPaths: (([URL]) -> Void)?

    private func files(_ sender: NSDraggingInfo) -> [URL] {
        (sender.draggingPasteboard.readObjects(forClasses: [NSURL.self],
                                               options: [.urlReadingFileURLsOnly: true]) as? [URL] ?? [])
    }

    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
        guard !files(sender).isEmpty else { return super.draggingEntered(sender) }
        evaluateJavaScript("window.__steepDragHover?.(true)")
        return .copy
    }

    override func draggingUpdated(_ sender: NSDraggingInfo) -> NSDragOperation {
        files(sender).isEmpty ? super.draggingUpdated(sender) : .copy
    }

    override func draggingExited(_ sender: NSDraggingInfo?) {
        evaluateJavaScript("window.__steepDragHover?.(false)")
        super.draggingExited(sender)
    }

    override func prepareForDragOperation(_ sender: NSDraggingInfo) -> Bool {
        !files(sender).isEmpty || super.prepareForDragOperation(sender)
    }

    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        let urls = files(sender)
        guard !urls.isEmpty else { return super.performDragOperation(sender) }
        evaluateJavaScript("window.__steepDragHover?.(false)")
        onPaths?(urls)
        return true
    }
}

// 原生任务窗口与菜单栏入口；任务和状态由同一Python服务管理。
final class RunnerDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKDownloadDelegate, WKUIDelegate, WKScriptMessageHandler, WKScriptMessageHandlerWithReply {
    private enum AppearanceTheme: String {
        case system, light, dark

        var appearance: NSAppearance? {
            switch self {
            case .system: return nil
            case .light: return NSAppearance(named: .aqua)
            case .dark: return NSAppearance(named: .darkAqua)
            }
        }
    }

    private enum AppearanceStyle: String {
        case suci, moye, zimo

        // 原生窗口先于网页绘制，首帧和跟随系统切换时都使用当前主题的画布色。
        var background: NSColor {
            NSColor(name: nil, dynamicProvider: { appearance in
                let dark = appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
                let rgb: Int
                switch self {
                case .suci: rgb = dark ? 0x242421 : 0xFFFEFA
                case .moye: rgb = dark ? 0x1E1E22 : 0xFDFDFD
                case .zimo: rgb = dark ? 0x201F21 : 0xFFFDF9
                }
                return NSColor(srgbRed: CGFloat((rgb >> 16) & 255) / 255,
                               green: CGFloat((rgb >> 8) & 255) / 255,
                               blue: CGFloat(rgb & 255) / 255, alpha: 1)
            })
        }
    }

    private static let appearanceKey = "appearanceTheme"
    private static let styleKey = "appearanceStyle"
    private var appearanceTheme = AppearanceTheme.system
    private var appearanceStyle = AppearanceStyle.suci
    private var item: NSStatusItem!
    private var child: Process?
    private var config: [String: String] = [:]
    private var localID = ""
    private var apiToken = ""
    private let pageURL = URL(string: "http://127.0.0.1:8769")!
    private var started = false
    private var timer: Timer?
    private var window: NSWindow?
    private var openWorkspaceManagerOnLoad = ProcessInfo.processInfo.arguments.contains("--manage-workspaces")
    private var pendingConversation: [String]?
    private var windowTitleObservation: NSKeyValueObservation?
    private var webView: WKWebView?
    private var activeFileMenu: LocalFileMenu?
    private let windowScope = UUID().uuidString

    private func registerDrop(_ urls: [URL]) {
        webView?.evaluateJavaScript("window.__steepDropScope?.()") { [weak self] value, _ in
            guard let scope = value as? String, UUID(uuidString: scope) != nil else { return }
            self?.registerDrop(urls, scope: scope)
        }
    }

    private func registerDrop(_ urls: [URL], scope: String) {
        var request = authenticatedRequest("api/v2/files/authorize")
        request.httpMethod = "POST"
        request.timeoutInterval = 5
        request.setValue("1", forHTTPHeaderField: "X-Runner-CLI")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["window": scope,
                                                                         "paths": urls.map { $0.path }])
        URLSession.shared.dataTask(with: request) { [weak self] data, response, _ in
            let success = (response as? HTTPURLResponse)?.statusCode == 200
            let json = data.flatMap { try? JSONSerialization.jsonObject(with: $0) }
            let payload: [String: Any] = success ? ["scope": scope, "items": json as? [[String: Any]] ?? []] :
                ["scope": scope, "error": (json as? [String: Any])?["error"] as? String ?? "无法添加 Finder 路径"]
            guard let bytes = try? JSONSerialization.data(withJSONObject: payload),
                  let json = String(data: bytes, encoding: .utf8) else { return }
            DispatchQueue.main.async {
                self?.webView?.evaluateJavaScript("window.__steepDropPaths?.(\(json))")
            }
        }.resume()
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        let frame = message.frameInfo
        guard message.webView === webView, frame.isMainFrame,
              frame.securityOrigin.protocol == "http", frame.securityOrigin.host == "127.0.0.1",
              frame.securityOrigin.port == 8769 else { return }
        if message.name == "steepAppearance" {
            guard let payload = message.body as? [String: String], let value = payload["theme"],
                  let theme = AppearanceTheme(rawValue: value),
                  let style = AppearanceStyle(rawValue: payload["style"] ?? appearanceStyle.rawValue) else { return }
            appearanceTheme = theme
            UserDefaults.standard.set(theme.rawValue, forKey: Self.appearanceKey)
            if payload["style"] != nil {
                UserDefaults.standard.set(style.rawValue, forKey: Self.styleKey)
            }
            if style != appearanceStyle {
                appearanceStyle = style
                window?.backgroundColor = style.background
            }
            NSApp.appearance = theme.appearance
            installWindowScripts(controller)
            return
        }
        guard let window, window.attachedSheet == nil else { return }
        if message.name == "steepFileMenu" {
            if let input = message.body as? [String: Any] { presentFileMenu(input) }
            return
        }
        guard message.name == "steepWorkspace", let action = message.body as? String,
              action == "create" || action == "bind" else { return }
        if action == "bind" {
            let panel = NSOpenPanel()
            panel.title = "绑定已有工作区"
            panel.prompt = "绑定目录"
            panel.canChooseDirectories = true
            panel.canChooseFiles = false
            panel.allowsMultipleSelection = false
            panel.canCreateDirectories = false
            panel.beginSheetModal(for: window) { [weak self] response in
                if response == .OK, let path = panel.url { self?.bindWorkspace(path, create: false) }
            }
        } else {
            let panel = NSSavePanel()
            panel.title = "新建空白工作区"
            panel.prompt = "创建目录"
            panel.nameFieldLabel = "工作区名称"
            panel.nameFieldStringValue = "新工作区"
            panel.canCreateDirectories = true
            panel.beginSheetModal(for: window) { [weak self] response in
                if response == .OK, let path = panel.url { self?.bindWorkspace(path, create: true) }
            }
        }
    }

    private func fileMenuTarget(_ fields: [String: String], completion: @escaping ([String: Any]?, String) -> Void) {
        var request = authenticatedRequest("api/v2/files/menu-target")
        request.httpMethod = "POST"
        request.timeoutInterval = 5
        request.setValue("1", forHTTPHeaderField: "X-Runner-CLI")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: fields)
        URLSession.shared.dataTask(with: request) { data, response, _ in
            let object = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let ok = (response as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async { completion(ok ? object : nil, object?["error"] as? String ?? "文件暂不可用") }
        }.resume()
    }

    private func presentFileMenu(_ input: [String: Any]) {
        guard let panel = window as? RunnerWindow, let view = webView, panel.isVisible,
              let point = panel.takeContextClick(), let id = input["requestId"] as? String, UUID(uuidString: id) != nil,
              let path = input["path"] as? String, !path.isEmpty, path.utf8.count <= 8192,
              path.rangeOfCharacter(from: .controlCharacters) == nil else { return }
        var fields = ["path": path]
        if let cwd = input["cwd"] as? String { fields["cwd"] = cwd }
        if let scope = input["scope"] as? String { fields["scope"] = scope }
        let revision = panel.inputRevision
        fileMenuTarget(fields) { [weak self, weak panel, weak view] result, error in
            guard let self, let panel, let view, panel === self.window, panel.isVisible,
                  panel.inputRevision == revision, panel.attachedSheet == nil else { return }
            let anchor = view.convert(point, from: nil)
            let preview: () -> Void = { [weak self, weak view] in
                view?.callAsyncJavaScript("return await window.__steepOpenFileReference?.(requestId)",
                                          arguments: ["requestId": id], in: nil, in: .page) { result in
                    if case let .success(opened) = result, opened as? Bool == true { return }
                    self?.showError("链接所在的消息已切换，请重新右键打开。")
                }
            }
            if let result, let menu = LocalFileMenu(metadata: result, window: panel, openPreview: preview,
                                                    revalidate: { [weak self] done in
                guard let self else { done(false); return }
                self.fileMenuTarget(fields) { current, _ in
                    done(current.map { NSDictionary(dictionary: $0).isEqual(to: result) } ?? false)
                }
            }) {
                self.activeFileMenu = menu
                menu.popUp(at: anchor, in: view)
            } else {
                let menu = NSMenu()
                menu.autoenablesItems = false
                menu.addItem(withTitle: error, action: nil, keyEquivalent: "").isEnabled = false
                let copy = menu.addItem(withTitle: "复制路径", action: #selector(self.copyUnavailablePath(_:)), keyEquivalent: "")
                copy.target = self
                copy.representedObject = path
                menu.popUp(positioning: nil, at: anchor, in: view)
            }
        }
    }

    @objc private func copyUnavailablePath(_ item: NSMenuItem) {
        guard let text = item.representedObject as? String else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }

    // 仅为当前正式窗口刚提交的正文生成一次性凭据。授权目录没有对应的 HTTP 写入口。
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        let frame = message.frameInfo
        guard message.name == "steepMentionGrant", message.webView === webView, frame.isMainFrame,
              frame.securityOrigin.protocol == "http", frame.securityOrigin.host == "127.0.0.1",
              frame.securityOrigin.port == 8769, let window, window.isVisible, window.attachedSheet == nil,
              let input = message.body as? [String: String], let scope = input["scope"], UUID(uuidString: scope) != nil,
              let raw = input["body"], raw.utf8.count <= 128 * 1024, let dataDir = config["data_dir"] else {
            replyHandler(nil, "请从本机对话窗口发送。"); return
        }
        do {
            let data = Data(raw.utf8)
            guard let body = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                replyHandler(nil, "对话请求无效。"); return
            }
            let agent = body["agent"] as? String
            let mode = body["permission_mode"] as? String
            let permission = (mode == "full_access" &&
                agent.map { ["codex", "claude_code", "dsh", "antigravity"].contains($0) } == true) ||
                (agent == "codex" && mode == "follow_native") ||
                (agent == "claude_code" && mode == "workspace_write")
            let mention = (body["collaboration_request_id"] as? String).flatMap { UUID(uuidString: $0) } != nil &&
                (body["collaboration_targets"] as? [[String: String]]).map { !$0.isEmpty } == true &&
                (body["text"] as? String).map { $0.contains("@") } == true
            guard permission || mention else {
                replyHandler(nil, "本轮没有需要签发的桌面对话请求。"); return
            }
            let dir = URL(fileURLWithPath: dataDir).appendingPathComponent("direct-mention-grants", isDirectory: true)
            let fm = FileManager.default
            try fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            guard dir.resolvingSymlinksInPath().standardizedFileURL == URL(fileURLWithPath: dataDir).resolvingSymlinksInPath()
                    .appendingPathComponent("direct-mention-grants", isDirectory: true).standardizedFileURL else {
                replyHandler(nil, "本机对话凭据目录不可用。"); return
            }
            for file in try fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: [.contentModificationDateKey]) {
                if UUID(uuidString: file.lastPathComponent) != nil,
                   let stamp = try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate,
                   stamp.timeIntervalSinceNow < -60 { try? fm.removeItem(at: file) }
            }
            let token = UUID().uuidString.lowercased()
            let hash = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            let receipt = try JSONSerialization.data(withJSONObject: ["scope": scope, "sha256": hash])
            guard fm.createFile(atPath: dir.appendingPathComponent(token).path, contents: receipt,
                                attributes: [.posixPermissions: 0o600]) else {
                replyHandler(nil, "无法签发本次对话。"); return
            }
            replyHandler(token, nil)
        } catch { replyHandler(nil, "本机对话未能签发，请重试。") }
    }

    private func bindWorkspace(_ selected: URL, create: Bool) {
        var request = authenticatedRequest("api/v2/workspaces/bind")
        request.httpMethod = "POST"
        request.timeoutInterval = 10
        request.setValue("1", forHTTPHeaderField: "X-Runner-CLI")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["path": selected.path, "create": create])
        URLSession.shared.dataTask(with: request) { [weak self] data, response, _ in
            let json = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
            var payload: [String: Any]
            if (response as? HTTPURLResponse)?.statusCode == 200, let json {
                payload = json
                payload["selectedPath"] = selected.resolvingSymlinksInPath().path
            } else {
                payload = ["error": json?["error"] as? String ?? "无法登记所选工作区"]
            }
            guard let encoded = try? JSONSerialization.data(withJSONObject: payload),
                  let script = String(data: encoded, encoding: .utf8) else { return }
            DispatchQueue.main.async {
                self?.webView?.evaluateJavaScript("window.__steepWorkspaces?.(\(script))")
            }
        }.resume()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let saved = UserDefaults.standard.string(forKey: Self.appearanceKey),
           let theme = AppearanceTheme(rawValue: saved) {
            appearanceTheme = theme
        }
        if let saved = UserDefaults.standard.string(forKey: Self.styleKey),
           let style = AppearanceStyle(rawValue: saved) {
            appearanceStyle = style
        }
        NSApp.appearance = appearanceTheme.appearance
        NSApp.setActivationPolicy(.regular)
        NSWindow.allowsAutomaticWindowTabbing = false
        let mainMenu = NSMenu()
        let applicationItem = NSMenuItem()
        let applicationMenu = NSMenu()
        applicationMenu.addItem(withTitle: "打开任务中心", action: #selector(showMainWindow), keyEquivalent: "1").target = self
        applicationMenu.addItem(withTitle: "管理工作区…", action: #selector(manageWorkspaces), keyEquivalent: "").target = self
        applicationMenu.addItem(NSMenuItem.separator())
        applicationMenu.addItem(withTitle: "隐藏", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        applicationMenu.addItem(withTitle: "退出窗口（后台继续运行）", action: #selector(quit), keyEquivalent: "q").target = self
        applicationItem.submenu = applicationMenu; mainMenu.addItem(applicationItem)
        let editItem = NSMenuItem(title: "编辑", action: nil, keyEquivalent: "")
        let editMenu = NSMenu(title: "编辑")
        for (title, selector, key) in [("撤销", "undo:", "z"), ("剪切", "cut:", "x"), ("拷贝", "copy:", "c"), ("粘贴", "paste:", "v"), ("全选", "selectAll:", "a")] {
            editMenu.addItem(withTitle: title, action: Selector(selector), keyEquivalent: key)
        }
        editItem.submenu = editMenu; mainMenu.addItem(editItem)
        NSApp.mainMenu = mainMenu
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        setStatusIcon(error: false)
        item.button?.toolTip = "OneSteep"
        let menu = NSMenu()
        menu.addItem(withTitle: "打开任务总览", action: #selector(showMainWindow), keyEquivalent: "o").target = self
        menu.addItem(withTitle: "打开使用说明", action: #selector(openReadme), keyEquivalent: "").target = self
        let loginItem = menu.addItem(withTitle: "登录时自动打开", action: #selector(toggleLogin(_:)), keyEquivalent: "")
        loginItem.target = self
        loginItem.state = SMAppService.mainApp.status == .enabled ? .on : .off
        menu.addItem(NSMenuItem.separator())
        menu.addItem(withTitle: "停止 OneSteep 后台服务", action: #selector(stopService), keyEquivalent: "").target = self
        menu.addItem(withTitle: "重启 OneSteep 后台服务", action: #selector(restartService), keyEquivalent: "").target = self
        menu.addItem(withTitle: "退出窗口（后台继续运行）", action: #selector(quit), keyEquivalent: "q").target = self
        item.menu = menu
        guard let resources = Bundle.main.resourceURL else {
            showError("应用缺少运行资源，请重新安装。"); return
        }
        guard let serviceName = Bundle.main.object(forInfoDictionaryKey: "SteepServiceExecutable") as? String else {
            showError("缺少 OneSteep 后台服务配置，请重新安装。"); return
        }
        let launcher = resources.appendingPathComponent(serviceName)
        guard FileManager.default.isExecutableFile(atPath: launcher.path) else {
            showError("找不到 OneSteep 后台服务，请重新安装。"); return
        }
        config = ["launcher": launcher.path, "readme": resources.appendingPathComponent("runtime/README.md").path]
        prepareStandalone()
    }

    private func prepareStandalone() {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: config["launcher"]!)
        process.arguments = ["prepare"]
        let errors = Pipe()
        let output = Pipe()
        process.standardError = errors
        process.standardOutput = output
        process.terminationHandler = { [weak self] finished in
            let detail = String(data: errors.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            let raw = output.fileHandleForReading.readDataToEndOfFile()
            let receipt = try? JSONSerialization.jsonObject(with: raw) as? [String: String]
            DispatchQueue.main.async {
                guard let self = self else { return }
                if finished.terminationStatus == 0, let local = receipt?["data_dir"] {
                    self.config["data_dir"] = local
                    if self.loadIdentity() { self.startService(); return }
                }
                self.showError("OneSteep 后台服务启动失败。" + String(detail.prefix(500)))
            }
        }
        do { try process.run() } catch { showError(error.localizedDescription) }
    }

    private func loadIdentity() -> Bool {
        guard let local = config["data_dir"],
              let data = try? Data(contentsOf: URL(fileURLWithPath: local).appendingPathComponent("device.json")),
              let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = value["id"] as? String,
              let encoded = value["private"] as? String,
              let seed = Data(base64Encoded: encoded), seed.count == 32 else { return false }
        let mac = HMAC<SHA256>.authenticationCode(for: Data("steep-runner-local-api-v1".utf8), using: SymmetricKey(data: seed))
        apiToken = mac.map { String(format: "%02x", $0) }.joined()
        localID = id
        return true
    }

    private func authenticatedRequest(_ path: String) -> URLRequest {
        var request = URLRequest(url: pageURL.appendingPathComponent(path))
        request.setValue("Bearer " + apiToken, forHTTPHeaderField: "Authorization")
        return request
    }

    private func startService() {
        var request = authenticatedRequest("api/session")
        request.timeoutInterval = 2
        URLSession.shared.dataTask(with: request) { [weak self] data, response, _ in
            DispatchQueue.main.async {
                guard let self = self else { return }
                if (response as? HTTPURLResponse)?.statusCode == 200, let data = data,
                   let session = try? JSONSerialization.jsonObject(with: data) as? [String: String],
                   let csrf = session["csrf"] {
                    guard session["device_id"] == self.localID else {
                        self.showError("另一个 OneSteep 后台服务正在使用端口 8769。请先退出测试实例。")
                        return
                    }
                    self.requestWindowTicket(csrf: csrf); return
                }
                if self.launchAgentLoaded() { self.waitForService() }
                else { self.spawnService() }
            }
        }.resume()
    }

    private func spawnService() {
        if started { return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: config["launcher"]!)
        p.arguments = ["serve", "--execute"]
        let log = URL(fileURLWithPath: config["data_dir"]!).appendingPathComponent("launcher.log")
        if !FileManager.default.fileExists(atPath: log.path) { FileManager.default.createFile(atPath: log.path, contents: nil) }
        if let handle = try? FileHandle(forWritingTo: log) {
            handle.seekToEndOfFile(); p.standardOutput = handle; p.standardError = handle
        }
        p.terminationHandler = { [weak self] process in
            DispatchQueue.main.async {
                guard let self = self, self.child === process else { return }
                self.child = nil
                self.started = false
                self.setStatusIcon(error: true)
                if process.terminationStatus != 0 { self.showError("后台启动或运行失败。任务记录保留，请查看本机诊断，不会自动重复执行。") }
            }
        }
        do {
            try p.run(); child = p; started = true
            waitForService()
        } catch { showError(error.localizedDescription) }
    }

    private var launchAgentTarget: String { "gui/\(getuid())/dev.steep.app" }

    private func launchctl(_ arguments: [String]) -> Bool {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
            process.waitUntilExit()
            return process.terminationStatus == 0
        } catch { return false }
    }

    private func launchAgentLoaded() -> Bool {
        launchctl(["print", launchAgentTarget])
    }

    private func waitForService() {
        timer?.invalidate()
        var attempts = 0
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] timer in
            guard let self = self else { timer.invalidate(); return }
            attempts += 1
            if attempts > 50 {
                timer.invalidate()
                self.showError("后台尚未就绪，请通过 steep doctor 检查。")
                return
            }
            var request = self.authenticatedRequest("api/session"); request.timeoutInterval = 1
            URLSession.shared.dataTask(with: request) { data, response, _ in
                guard (response as? HTTPURLResponse)?.statusCode == 200, let data = data,
                      let session = try? JSONSerialization.jsonObject(with: data) as? [String: String],
                      session["device_id"] == self.localID, let csrf = session["csrf"] else { return }
                DispatchQueue.main.async {
                    guard timer.isValid else { return }
                    timer.invalidate()
                    self.requestWindowTicket(csrf: csrf)
                }
            }.resume()
        }
    }

    private func setStatusIcon(error: Bool) {
        guard let button = item.button else { return }
        let symbol = error ? "exclamationmark.triangle" : "bolt.horizontal.circle"
        if let image = NSImage(systemSymbolName: symbol, accessibilityDescription: "OneSteep") {
            image.isTemplate = true
            button.image = image
            button.title = ""
            button.imagePosition = .imageOnly
        } else {
            button.image = nil
            button.title = error ? "OneSteep !" : "OneSteep"
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard let url = urls.last, url.scheme == "steep", url.host == "chat",
              url.user == nil, url.password == nil, url.port == nil, url.query == nil, url.fragment == nil else { return }
        let parts = url.path.split(separator: "/").map(String.init)
        let agents = ["codex", "claude_code", "dsh", "antigravity"]
        guard parts.count == 2, agents.contains(parts[0]) else { return }
        let id = parts[0] == "dsh" && parts[1].hasPrefix("session-") ? String(parts[1].dropFirst(8)) : parts[1]
        guard UUID(uuidString: id) != nil else { return }
        pendingConversation = parts
        guard let panel = window, let view = webView else {
            if started { openPage() }
            return
        }
        panel.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        Task { @MainActor [weak self] in
            let handled = try? await view.callAsyncJavaScript(
                "if (!window.__steepOpenChat) return false; await window.__steepOpenChat(agent, id); return true;",
                arguments: ["agent": parts[0], "id": parts[1]], in: nil, contentWorld: .page)
            guard let self, self.pendingConversation == parts else { return }
            if handled as? Bool == true {
                self.pendingConversation = nil
            } else {
                self.openPage()
            }
        }
    }

    @objc private func manageWorkspaces() {
        if let panel = window, let view = webView {
            panel.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            view.evaluateJavaScript("(() => { if (!window.__steepManageWorkspaces) return false; window.__steepManageWorkspaces(); return true })()") { [weak self] result, _ in
                if result as? Bool != true {
                    self?.openWorkspaceManagerOnLoad = true
                    self?.openPage()
                }
            }
        } else {
            openWorkspaceManagerOnLoad = true
            openPage()
        }
    }

    @objc private func showMainWindow() {
        guard let panel = window, let view = webView else { openPage(); return }
        if panel.isMiniaturized { panel.deminiaturize(nil) }
        panel.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        // 已完成认证的页面保留会话和草稿。页面加载失败或 WebContent 进程退出时恢复原有换票流程。
        guard !view.isLoading else { return }
        let previousURL = view.url
        view.evaluateJavaScript("typeof window.__steepOpenChat === 'function'") { [weak self, weak view] result, _ in
            guard let self, let view, self.webView === view, view.url == previousURL, !view.isLoading else { return }
            if result as? Bool != true { self.openPage() }
        }
    }

    @objc private func openPage() {
        var request = authenticatedRequest("api/session")
        request.timeoutInterval = 3
        URLSession.shared.dataTask(with: request) { [weak self] data, response, _ in
            guard let self = self else { return }
            guard (response as? HTTPURLResponse)?.statusCode == 200,
                  let data = data, let value = try? JSONSerialization.jsonObject(with: data) as? [String: String],
                  value["device_id"] == self.localID, let csrf = value["csrf"] else {
                DispatchQueue.main.async { self.showError("后台认证未就绪，请核对本机服务版本和设备配置。") }; return
            }
            self.requestWindowTicket(csrf: csrf)
        }.resume()
    }

    private func requestWindowTicket(csrf: String) {
        var ticketRequest = authenticatedRequest("api/auth/ticket")
        ticketRequest.httpMethod = "POST"; ticketRequest.httpBody = Data("{}".utf8); ticketRequest.timeoutInterval = 3
        ticketRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        ticketRequest.setValue(csrf, forHTTPHeaderField: "X-Runner-CSRF")
        URLSession.shared.dataTask(with: ticketRequest) { [weak self] data, response, _ in
            guard let self = self else { return }
            guard (response as? HTTPURLResponse)?.statusCode == 200,
                  let data = data, let value = try? JSONSerialization.jsonObject(with: data) as? [String: String],
                  let ticket = value["ticket"] else {
                DispatchQueue.main.async { self.showError("无法建立面板会话，请稍后重新打开。") }; return
            }
            DispatchQueue.main.async {
                var components = URLComponents(url: self.pageURL, resolvingAgainstBaseURL: false)!
                var items = [URLQueryItem(name: "view", value: self.windowScope)]
                if let chat = self.pendingConversation {
                    items.append(URLQueryItem(name: "chatAgent", value: chat[0]))
                    items.append(URLQueryItem(name: "chatID", value: chat[1]))
                    self.pendingConversation = nil
                }
                if self.openWorkspaceManagerOnLoad {
                    items.append(URLQueryItem(name: "panel", value: "workspaces"))
                    self.openWorkspaceManagerOnLoad = false
                }
                components.queryItems = items
                components.fragment = "ticket=" + ticket
                if let url = components.url { self.presentWindow(url) }
            }
        }.resume()
    }
    private func installWindowScripts(_ controller: WKUserContentController) {
        // Replace the saved appearance for subsequent navigations in this window.
        controller.removeAllUserScripts()
        controller.addUserScript(WindowDragRegions.script)
        let script = """
            window.__steepNativeTheme = "\(appearanceTheme.rawValue)";
            window.__steepNativeStyle = "\(appearanceStyle.rawValue)";
            const root = document.documentElement;
            if (root) {
                root.dataset.style = window.__steepNativeStyle;
                if (window.__steepNativeTheme === "system") delete root.dataset.theme;
                else root.dataset.theme = window.__steepNativeTheme;
            }
            """
        controller.addUserScript(WKUserScript(source: "(() => { \(script) })()",
                                               injectionTime: .atDocumentStart, forMainFrameOnly: true))
    }

    private func presentWindow(_ url: URL) {
        if window == nil {
            let panel = RunnerWindow(contentRect: NSRect(x: 0, y: 0, width: 1240, height: 820),
                                     styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView], backing: .buffered, defer: false)
            let config = WKWebViewConfiguration()
            config.applicationNameForUserAgent = "SteepNative"
            // 网页只提供留白和控件的位置，拖动交给 AppKit，布局和样式保持原样。
            config.userContentController.add(panel.dragRegions, contentWorld: WindowDragRegions.world, name: WindowDragRegions.name)
            installWindowScripts(config.userContentController)
            config.userContentController.add(self, name: "steepAppearance")
            config.userContentController.add(self, name: "steepWorkspace")
            config.userContentController.add(self, name: "steepFileMenu")
            config.userContentController.addScriptMessageHandler(self, contentWorld: .page, name: "steepMentionGrant")
            let view = FinderDropWebView(frame: .zero, configuration: config)
            view.registerForDraggedTypes([.fileURL])
            view.onPaths = { [weak self] urls in self?.registerDrop(urls) }
            view.navigationDelegate = self
            view.uiDelegate = self
            view.setValue(false, forKey: "drawsBackground")
            windowTitleObservation = view.observe(\.title, options: [.new]) { [weak panel] observed, _ in
                panel?.title = observed.title ?? "OneSteep"
            }
            panel.title = "OneSteep"
            panel.minSize = NSSize(width: 980, height: 660)
            panel.titleVisibility = .hidden
            panel.titlebarAppearsTransparent = true
            panel.backgroundColor = appearanceStyle.background

            panel.contentView = view
            panel.isReleasedWhenClosed = false
            panel.center()
            window = panel; webView = view
        }
        webView?.load(URLRequest(url: url))
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        (webView.window as? RunnerWindow)?.dragRegions.reset()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showMainWindow()
        return true
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { decisionHandler(.cancel); return }
        let local = url.scheme == "http" && url.host == "127.0.0.1" && url.port == 8769
        let origin = navigationAction.sourceFrame.securityOrigin
        if local && url.path == "/renew-native-session" && navigationAction.sourceFrame.isMainFrame
            && origin.protocol == "http" && origin.host == "127.0.0.1" && origin.port == 8769 {
            decisionHandler(.cancel)
            openPage()
            return
        }
        let localBlob = url.absoluteString.hasPrefix("blob:http://127.0.0.1:8769/")
        if !local && ["http", "https"].contains(url.scheme ?? "") &&
            origin.protocol == "http" && origin.host == "127.0.0.1" && origin.port == 8769 &&
            navigationAction.navigationType == .linkActivated {
            decisionHandler(.cancel)
            NSWorkspace.shared.open(url)
            return
        }
        if navigationAction.shouldPerformDownload && (local || localBlob) { decisionHandler(.download) }
        else { decisionHandler(local || localBlob ? .allow : .cancel) }
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        guard frame.isMainFrame, frame.securityOrigin.host == "127.0.0.1",
              frame.securityOrigin.port == 8769 else { completionHandler(nil); return }
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        if let window = self.window {
            panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
        } else {
            panel.begin { completionHandler($0 == .OK ? panel.urls : nil) }
        }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename
        panel.begin { result in completionHandler(result == .OK ? panel.url : nil) }
    }

    @objc private func openReadme() {
        if let path = config["readme"] { NSWorkspace.shared.open(URL(fileURLWithPath: path)) }
    }
    @objc private func toggleLogin(_ sender: NSMenuItem) {
        do {
            if SMAppService.mainApp.status == .enabled { try SMAppService.mainApp.unregister() }
            else { try SMAppService.mainApp.register() }
            sender.state = SMAppService.mainApp.status == .enabled ? .on : .off
            if SMAppService.mainApp.status == .requiresApproval {
                showError("macOS尚需你在系统设置的登录项中确认；当前不视为已启用。")
            }
        } catch { showError("登录启动设置未完成：" + error.localizedDescription) }
    }
    @objc private func quit() { NSApp.terminate(nil) }

    private func requestShutdown(_ completion: @escaping (Bool) -> Void) {
        var stop = authenticatedRequest("api/shutdown")
        stop.httpMethod = "POST"
        stop.httpBody = Data("{}".utf8)
        stop.timeoutInterval = 3
        stop.setValue("application/json", forHTTPHeaderField: "Content-Type")
        stop.setValue("1", forHTTPHeaderField: "X-Runner-CLI")
        URLSession.shared.dataTask(with: stop) { _, response, _ in
            DispatchQueue.main.async {
                completion((response as? HTTPURLResponse)?.statusCode == 200)
            }
        }.resume()
    }

    @objc private func stopService() {
        let loaded = launchAgentLoaded()
        requestShutdown { [weak self] stopped in
            guard let self = self else { return }
            if !stopped {
                self.showError("未能停止 OneSteep 后台服务，请通过 steep doctor 检查。")
            } else if loaded {
                self.showError("已请求停止 OneSteep 后台服务。macOS 会自动重新启动服务。")
            }
        }
    }

    @objc private func restartService() {
        if launchAgentLoaded() {
            let target = launchAgentTarget
            DispatchQueue.global().async { [weak self] in
                guard let self = self else { return }
                let restarted = self.launchctl(["kickstart", "-k", target])
                DispatchQueue.main.async {
                    if restarted { self.waitForService() }
                    else { self.showError("LaunchAgent 重启失败，请通过 steep doctor 检查。") }
                }
            }
            return
        }
        requestShutdown { [weak self] stopped in
            guard let self = self else { return }
            if stopped {
                DispatchQueue.main.asyncAfter(deadline: .now() + 1) { self.startService() }
            } else { self.startService() }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        timer?.invalidate()
        if let process = child, process.isRunning, !launchAgentLoaded() { process.terminate() }
    }

    private func showError(_ text: String) {
        let alert = NSAlert(); alert.messageText = "OneSteep"; alert.informativeText = text
        alert.addButton(withTitle: "知道了"); NSApp.activate(ignoringOtherApps: true); alert.runModal()
    }
}

let app = NSApplication.shared
let delegate = RunnerDelegate()
app.delegate = delegate
app.run()
