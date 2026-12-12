import AppKit
import CoreFoundation
import Darwin
import Foundation
import UniformTypeIdentifiers

private let textCopyLimit = 4 * 1024 * 1024
private let rasterCopyLimit = 32 * 1024 * 1024

enum LocalMenuFailure: LocalizedError {
    case changed, unsupported, destination, copy, restore(String)

    var errorDescription: String? {
        switch self {
        case .changed: return "文件或目录已变更，请重新打开菜单。"
        case .unsupported: return "此文件不符合该操作支持的格式或大小。"
        case .destination: return "保存目标已变更、不可用或与原文件相同，请重新选择。"
        case .copy: return "无法保存这个文件的副本。"
        case .restore(let path): return "保存目标在替换时改变，保留的文件位于 \(path)。"
        }
    }
}

struct LocalMenuIdentity: Equatable {
    let device: UInt64
    let inode: UInt64

    init(_ info: stat) {
        device = UInt64(UInt32(bitPattern: info.st_dev))
        inode = info.st_ino
    }

    init?(device: Any?, inode: Any?) {
        func number(_ raw: Any?) -> UInt64? {
            if let value = raw as? String { return UInt64(value) }
            guard let value = raw as? NSNumber, CFGetTypeID(value) != CFBooleanGetTypeID() else { return nil }
            return UInt64(value.stringValue)
        }
        guard let device = number(device), let inode = number(inode) else { return nil }
        self.device = device
        self.inode = inode
    }
}

final class LocalMenuFD {
    let descriptor: Int32

    init?(_ descriptor: Int32) {
        guard descriptor >= 0 else { return nil }
        self.descriptor = descriptor
    }
    deinit { Darwin.close(descriptor) }

    func statValue() throws -> stat {
        var info = stat()
        guard fstat(descriptor, &info) == 0 else { throw LocalMenuFailure.changed }
        return info
    }

    func entry(_ name: String) throws -> stat? {
        var info = stat()
        if fstatat(descriptor, name, &info, AT_SYMLINK_NOFOLLOW) == 0 { return info }
        if errno == ENOENT { return nil }
        throw LocalMenuFailure.changed
    }
}

struct LocalMenuPath {
    let path: String
    let components: [String]

    init?(_ path: String) {
        guard path.hasPrefix("/"), path.utf8.count <= 8192, !path.contains("\0") else { return nil }
        let components = path.split(separator: "/", omittingEmptySubsequences: false).dropFirst().map(String.init)
        if path == "/" {
            self.path = path
            self.components = []
            return
        }
        guard components.allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." }) else { return nil }
        self.path = path
        self.components = components
    }

    var parent: LocalMenuPath { LocalMenuPath("/" + components.dropLast().joined(separator: "/"))! }
    var name: String { components.last ?? "" }

    func open(directory: Bool, reading: Bool) throws -> LocalMenuFD {
        let directoryFlags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC
        guard var handle = LocalMenuFD(Darwin.open("/", directoryFlags)) else { throw LocalMenuFailure.changed }
        for (index, name) in components.enumerated() {
            let last = index == components.count - 1
            let flags = last && !directory ? (reading ? O_RDONLY : O_EVTONLY) | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC : directoryFlags
            guard let next = LocalMenuFD(openat(handle.descriptor, name, flags)) else { throw LocalMenuFailure.changed }
            handle = next
        }
        return handle
    }

    // 保存面板可返回系统别名。只对用户选择的父目录跟随别名以核验身份。
    func selectedDirectoryIdentity() throws -> LocalMenuIdentity {
        var info = stat()
        guard stat(path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR else { throw LocalMenuFailure.destination }
        return LocalMenuIdentity(info)
    }

    func normalizingSystemAlias() throws -> LocalMenuPath {
        guard let first = components.first, ["tmp", "var", "etc"].contains(first),
              let alias = LocalMenuPath("/" + first), let systemParent = LocalMenuPath("/private/" + first),
              let normalized = LocalMenuPath("/private" + path) else { return self }
        let directory = try systemParent.open(directory: true, reading: false)
        // 不对任意用户路径做 realpath，仅核对操作系统已知的短目录名。
        guard try alias.selectedDirectoryIdentity() == LocalMenuIdentity(directory.statValue()) else {
            throw LocalMenuFailure.changed
        }
        return normalized
    }
}

struct LocalMenuFile {
    let location: LocalMenuPath
    let directory: Bool
    let identity: LocalMenuIdentity
    let allowed: Bool
    let copyText: Bool

    init?(_ metadata: [String: Any]) {
        guard let path = metadata["path"] as? String, let location = LocalMenuPath(path),
              let kind = metadata["kind"] as? String, kind == "dir" || kind == "file",
              let identity = LocalMenuIdentity(device: metadata["dev"], inode: metadata["ino"]),
              let allowed = metadata["allowed"] as? Bool, let text = metadata["can_copy_text"] as? Bool,
              kind == "dir" || !location.name.isEmpty else { return nil }
        self.location = location
        self.directory = kind == "dir"
        self.identity = identity
        self.allowed = allowed
        self.copyText = text && kind == "file"
    }

    var url: URL { URL(fileURLWithPath: location.path, isDirectory: directory) }
    var suffix: String { url.pathExtension.lowercased() }
    var isZip: Bool { !directory && suffix == "zip" }
    var isPDF: Bool { !directory && suffix == "pdf" }
    var isOffice: Bool { !directory && ["docx", "xlsx", "pptx"].contains(suffix) }
    var isRaster: Bool {
        !directory && ["png", "jpeg", "jpg", "gif", "webp", "tif", "tiff", "heic", "heif", "avif", "bmp"].contains(suffix)
    }
    var isText: Bool { copyText && !isZip && !isRaster && !isPDF && !isOffice }
    var isPassive: Bool { isZip || isRaster || isPDF || isOffice }
    var needsSafeEditor: Bool {
        guard let (_, info) = try? checked() else { return true }
        let activeExtensions = ["command", "sh", "bash", "zsh", "fish", "ksh", "csh", "tcsh", "bat", "cmd", "ps1",
                                "script", "scpt", "applescript", "workflow", "html", "htm", "xhtml", "svg", "js", "mjs", "cjs",
                                "jsx", "ts", "tsx", "vbs", "py", "pyw", "rb", "pl", "php", "lua", "tcl", "jar", "ini"]
        return info.st_mode & 0o111 != 0 || activeExtensions.contains(suffix) ||
            UTType(filenameExtension: suffix)?.conforms(to: .executable) == true
    }

    func checked(reading: Bool = false) throws -> (LocalMenuFD, stat) {
        let descriptor = try location.open(directory: directory, reading: reading)
        let info = try descriptor.statValue()
        let expected = directory ? S_IFDIR : S_IFREG
        guard info.st_mode & S_IFMT == expected, LocalMenuIdentity(info) == identity else { throw LocalMenuFailure.changed }
        return (descriptor, info)
    }

    func matchesSelection(_ selected: URL) throws -> Bool {
        guard selected.isFileURL, let submitted = LocalMenuPath(selected.path) else { return false }
        let picked = try submitted.normalizingSystemAlias()
        let expected = try location.normalizingSystemAlias()
        guard picked.path.utf8.elementsEqual(expected.path.utf8) else { return false }
        let descriptor = try picked.open(directory: directory, reading: false)
        let info = try descriptor.statValue()
        return info.st_mode & S_IFMT == (directory ? S_IFDIR : S_IFREG) && LocalMenuIdentity(info) == identity
    }

    func bytes(limit: Int) throws -> Data {
        let (descriptor, before) = try checked(reading: true)
        guard before.st_size >= 0, before.st_size <= limit else { throw LocalMenuFailure.unsupported }
        let handle = FileHandle(fileDescriptor: descriptor.descriptor, closeOnDealloc: false)
        var data = Data()
        while data.count <= limit {
            guard let next = try handle.read(upToCount: min(65_536, limit + 1 - data.count)), !next.isEmpty else { break }
            data.append(next)
        }
        guard data.count <= limit, data.count == before.st_size,
              try sameFileContents(before, descriptor.statValue()) else { throw LocalMenuFailure.changed }
        return data
    }

    func text() throws -> String {
        guard isText else { throw LocalMenuFailure.unsupported }
        let data = try bytes(limit: textCopyLimit)
        guard !data.contains(0), let text = String(data: data, encoding: .utf8) else { throw LocalMenuFailure.unsupported }
        return text
    }

    func checkPassiveHeader() throws {
        let (descriptor, info) = try checked(reading: true)
        guard info.st_mode & 0o111 == 0 else { throw LocalMenuFailure.unsupported }
        if isOffice {
            try PlainOfficePackage.check(descriptor: descriptor, size: info.st_size, suffix: suffix)
            guard sameFileContents(info, try descriptor.statValue()) else { throw LocalMenuFailure.changed }
            return
        }
        var bytes = [UInt8](repeating: 0, count: 32)
        let count = bytes.withUnsafeMutableBytes { pread(descriptor.descriptor, $0.baseAddress, $0.count, 0) }
        guard count > 0 else { throw LocalMenuFailure.unsupported }
        try checkPassiveBytes(Array(bytes.prefix(count)))
    }

    func checkPassiveBytes(_ bytes: [UInt8]) throws {
        let prefix = String(decoding: bytes.prefix(12), as: UTF8.self)
        let starts: ([UInt8]) -> Bool = { bytes.starts(with: $0) }
        let valid: Bool
        switch suffix {
        case "zip": valid = starts([0x50, 0x4b, 3, 4]) || starts([0x50, 0x4b, 5, 6]) || starts([0x50, 0x4b, 7, 8])
        case "pdf": valid = prefix.hasPrefix("%PDF-")
        case "png": valid = starts([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])
        case "jpg", "jpeg": valid = starts([0xff, 0xd8, 0xff])
        case "gif": valid = prefix.hasPrefix("GIF87a") || prefix.hasPrefix("GIF89a")
        case "webp": valid = prefix.hasPrefix("RIFF") && bytes.count >= 12 && Array(bytes[8..<12]) == Array("WEBP".utf8)
        case "tif", "tiff": valid = starts([0x49, 0x49, 0x2a, 0]) || starts([0x4d, 0x4d, 0, 0x2a])
        case "bmp": valid = prefix.hasPrefix("BM")
        case "heic", "heif", "avif":
            valid = bytes.count >= 12 && Array(bytes[4..<8]) == Array("ftyp".utf8) &&
                ["heic", "heix", "hevc", "hevx", "mif1", "msf1", "avif", "avis"].contains(String(decoding: bytes[8..<12], as: UTF8.self))
        default: valid = false
        }
        guard valid else { throw LocalMenuFailure.unsupported }
    }

    func fileReference() throws -> NSURL {
        let (original, _) = try checked()
        guard let reference = CFURLCreateFileReferenceURL(kCFAllocatorDefault, url as CFURL, nil)?.takeRetainedValue(),
              CFURLIsFileReferenceURL(reference),
              let resolved = CFURLCreateFilePathURL(kCFAllocatorDefault, reference, nil)?.takeRetainedValue(),
              try matchesSelection(resolved as URL) else { throw LocalMenuFailure.changed }
        let (_, current) = try checked()
        guard LocalMenuIdentity(try original.statValue()) == LocalMenuIdentity(current) else { throw LocalMenuFailure.changed }
        return reference as NSURL
    }
}

private enum PlainOfficePackage {
    private static func read(_ count: Int, offset: off_t, descriptor: LocalMenuFD) throws -> [UInt8] {
        var bytes = [UInt8](repeating: 0, count: count)
        let read = bytes.withUnsafeMutableBytes { pread(descriptor.descriptor, $0.baseAddress, $0.count, offset) }
        guard read == count else { throw LocalMenuFailure.unsupported }
        return bytes
    }

    private static func u16(_ bytes: [UInt8], _ at: Int) -> Int {
        Int(bytes[at]) | Int(bytes[at + 1]) << 8
    }

    private static func u32(_ bytes: [UInt8], _ at: Int) -> Int {
        u16(bytes, at) | u16(bytes, at + 2) << 16
    }

    static func check(descriptor: LocalMenuFD, size: off_t, suffix: String) throws {
        let tailSize = Int(min(size, 65_557))
        guard tailSize >= 22 else { throw LocalMenuFailure.unsupported }
        let tail = try read(tailSize, offset: size - off_t(tailSize), descriptor: descriptor)
        guard let end = stride(from: tail.count - 22, through: 0, by: -1).first(where: {
            u32(tail, $0) == 0x06054b50 && $0 + 22 + u16(tail, $0 + 20) == tail.count
        }), u16(tail, end + 4) == 0, u16(tail, end + 6) == 0 else { throw LocalMenuFailure.unsupported }
        let entries = u16(tail, end + 10)
        let length = u32(tail, end + 12)
        let offset = u32(tail, end + 16)
        guard entries > 0, entries < 0xffff, u16(tail, end + 8) == entries,
              length >= 46, length <= 16 * 1024 * 1024, off_t(offset + length) == size - off_t(tailSize - end) else {
            throw LocalMenuFailure.unsupported
        }
        let central = try read(length, offset: off_t(offset), descriptor: descriptor)
        var index = 0
        var names = Set<String>()
        for _ in 0..<entries {
            guard index + 46 <= central.count, u32(central, index) == 0x02014b50,
                  u16(central, index + 8) & 1 == 0 else { throw LocalMenuFailure.unsupported }
            let start = index + 46
            let end = start + u16(central, index + 28)
            let next = end + u16(central, index + 30) + u16(central, index + 32)
            guard next <= central.count, let decoded = String(bytes: central[start..<end], encoding: .utf8) else {
                throw LocalMenuFailure.unsupported
            }
            let name = decoded.lowercased()
            guard !name.isEmpty, !name.hasPrefix("/"), !name.contains("\\"), !name.contains("\0"),
                  !name.split(separator: "/").contains(".."), !name.contains("vbaproject"), !name.contains("vbadata"),
                  !name.contains("/activex/"), !name.contains("/embeddings/"), !name.contains("/macrosheets/"),
                  !name.contains("/externallinks/"), names.insert(name).inserted else { throw LocalMenuFailure.unsupported }
            index = next
        }
        let document = ["docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"][suffix]
        guard index == central.count, names.contains("[content_types].xml"),
              let document, names.contains(document) else { throw LocalMenuFailure.unsupported }
    }
}

private func sameFileContents(_ first: stat, _ second: stat) -> Bool {
    LocalMenuIdentity(first) == LocalMenuIdentity(second) && first.st_size == second.st_size &&
        first.st_mtimespec.tv_sec == second.st_mtimespec.tv_sec && first.st_mtimespec.tv_nsec == second.st_mtimespec.tv_nsec &&
        first.st_ctimespec.tv_sec == second.st_ctimespec.tv_sec && first.st_ctimespec.tv_nsec == second.st_ctimespec.tv_nsec
}

private func retainQuarantine(from original: LocalMenuFD, to copy: LocalMenuFD) throws {
    let name = "com.apple.quarantine"
    let length = fgetxattr(original.descriptor, name, nil, 0, 0, 0)
    if length < 0 && (errno == ENOATTR || errno == ENOTSUP) { return }
    guard length >= 0, length <= 65_536 else { throw LocalMenuFailure.copy }
    var data = Data(count: length)
    let got = data.withUnsafeMutableBytes { fgetxattr(original.descriptor, name, $0.baseAddress, $0.count, 0, 0) }
    guard got == length else { throw LocalMenuFailure.copy }
    let put = data.withUnsafeBytes { fsetxattr(copy.descriptor, name, $0.baseAddress, $0.count, 0, 0) }
    guard put == 0 else { throw LocalMenuFailure.copy }
}

typealias LocalMenuOpenCompletion = @convention(block) (NSRunningApplication?, NSError?) -> Void

func openLocalMenuFileReference(_ reference: NSURL, application: URL, configuration: NSWorkspace.OpenConfiguration,
                                completion: LocalMenuOpenCompletion?) throws {
    let workspace = NSWorkspace.shared
    let selector = NSSelectorFromString("openURLs:withApplicationAtURL:configuration:completionHandler:")
    guard CFURLIsFileReferenceURL(reference as CFURL), workspace.responds(to: selector) else {
        throw LocalMenuFailure.changed
    }
    // Swift 的 URL 值桥接会把 file reference 降为路径 URL。这里保留 Objective-C NSURL 对象。
    typealias OpenURLs = @convention(c) (NSWorkspace, Selector, NSArray, NSURL, NSWorkspace.OpenConfiguration, LocalMenuOpenCompletion?) -> Void
    let open = unsafeBitCast(workspace.method(for: selector), to: OpenURLs.self)
    open(workspace, selector, NSArray(object: reference), application as NSURL, configuration, completion)
}

struct LocalMenuSave {
    let source: LocalMenuFile
    let target: LocalMenuPath
    private let parent: LocalMenuFD
    private let selectedParent: LocalMenuPath
    private let parentIdentity: LocalMenuIdentity
    private let previous: LocalMenuIdentity?

    init(source: LocalMenuFile, to url: URL) throws {
        guard !source.directory, url.isFileURL, let selection = LocalMenuPath(url.path), !selection.name.isEmpty else {
            throw LocalMenuFailure.destination
        }
        let selectedParent = selection.parent
        let selectedIdentity = try selectedParent.selectedDirectoryIdentity()
        let standardized = URL(fileURLWithPath: selectedParent.path, isDirectory: true).standardizedFileURL.path
        // Foundation 有时会把系统目录重新显示成 /tmp 等别名，FD 遍历需使用物理路径。
        guard let resolved = realpath(standardized, nil) else { throw LocalMenuFailure.destination }
        defer { free(resolved) }
        guard let canonical = String(validatingCString: resolved),
              let target = LocalMenuPath((canonical == "/" ? "" : canonical) + "/" + selection.name) else {
            throw LocalMenuFailure.destination
        }
        let parent = try target.parent.open(directory: true, reading: false)
        let identity = LocalMenuIdentity(try parent.statValue())
        guard identity == selectedIdentity, try selectedParent.selectedDirectoryIdentity() == identity else {
            throw LocalMenuFailure.destination
        }
        let current = try parent.entry(target.name)
        if let current {
            guard current.st_mode & S_IFMT == S_IFREG, LocalMenuIdentity(current) != source.identity else {
                throw LocalMenuFailure.destination
            }
        }
        self.source = source
        self.target = target
        self.parent = parent
        self.selectedParent = selectedParent
        self.parentIdentity = identity
        self.previous = current.map(LocalMenuIdentity.init)
    }

    func commit() throws {
        let (original, before) = try source.checked(reading: true)
        let name = ".steep-copy-" + UUID().uuidString
        guard mkdirat(parent.descriptor, name, 0o700) == 0 else { throw LocalMenuFailure.copy }
        var preserve = false
        defer { if !preserve { _ = unlinkat(parent.descriptor, name, AT_REMOVEDIR) } }
        guard let scratch = LocalMenuFD(openat(parent.descriptor, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)),
              let writable = LocalMenuFD(openat(scratch.descriptor, "copy", O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)) else {
            throw LocalMenuFailure.copy
        }
        defer { if !preserve { _ = unlinkat(scratch.descriptor, "copy", 0) } }
        guard fcopyfile(original.descriptor, writable.descriptor, nil, copyfile_flags_t(COPYFILE_ALL)) == 0 else {
            throw LocalMenuFailure.copy
        }
        // 系统 copyfile 可能重建 quarantine 标签。另存保留原始来源和隔离标记。
        try retainQuarantine(from: original, to: writable)
        guard fsync(writable.descriptor) == 0 else { throw LocalMenuFailure.copy }
        guard try sameFileContents(before, original.statValue()) else { throw LocalMenuFailure.changed }
        let currentParent = try target.parent.open(directory: true, reading: false)
        guard LocalMenuIdentity(try currentParent.statValue()) == parentIdentity,
              try selectedParent.selectedDirectoryIdentity() == parentIdentity else { throw LocalMenuFailure.destination }
        let current = try parent.entry(target.name)
        guard current.map(LocalMenuIdentity.init) == previous,
              current.map({ $0.st_mode & S_IFMT == S_IFREG }) ?? true else { throw LocalMenuFailure.destination }
        let flags = UInt32(previous == nil ? RENAME_EXCL : RENAME_SWAP)
        guard renameatx_np(scratch.descriptor, "copy", parent.descriptor, target.name, flags) == 0 else {
            throw LocalMenuFailure.destination
        }
        if let previous, let replaced = try? scratch.entry("copy"),
           replaced.st_mode & S_IFMT == S_IFREG, LocalMenuIdentity(replaced) == previous {
            return
        }
        if previous != nil {
            if renameatx_np(scratch.descriptor, "copy", parent.descriptor, target.name, UInt32(RENAME_SWAP)) != 0 {
                preserve = true
                throw LocalMenuFailure.restore(target.parent.path + "/" + name)
            }
            throw LocalMenuFailure.destination
        }
    }
}

func afterLocalMenuSheet(isAttached: @escaping () -> Bool, finish: @escaping () -> Void) {
    // NSSavePanel/NSOpenPanel 的回调可能先于 sheet 脱离宿主窗口。
    DispatchQueue.main.async {
        guard isAttached() else { finish(); return }
        DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(50)) {
            afterLocalMenuSheet(isAttached: isAttached, finish: finish)
        }
    }
}

final class LocalFileMenu: NSObject {
    private enum Action: Int { case open, terminal, openWith, save, copyPath, copyContent, reveal }
    private let file: LocalMenuFile
    private weak var window: NSWindow?
    private let openPreview: (() -> Void)?
    private let revalidate: (@escaping (Bool) -> Void) -> Void

    init?(metadata: [String: Any], window: NSWindow, openPreview: (() -> Void)?,
          revalidate: @escaping (@escaping (Bool) -> Void) -> Void) {
        guard let file = LocalMenuFile(metadata) else { return nil }
        self.file = file
        self.window = window
        self.openPreview = openPreview
        self.revalidate = revalidate
    }

    func popUp(at point: NSPoint, in view: NSView) {
        makeMenu().popUp(positioning: nil, at: point, in: view)
    }

    func makeMenu() -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        let applications = openingApplications()
        menu.addItem(item(file.directory ? "打开目录" : "打开文件", .open,
                          enabled: file.directory || (file.isText && file.allowed && openPreview != nil) || defaultApplication() != nil))
        menu.addItem(item("在 Terminal 中打开", .terminal, enabled: terminalApplication != nil))
        let openWith = NSMenuItem(title: "打开方式", action: nil, keyEquivalent: "")
        let submenu = NSMenu(title: openWith.title)
        submenu.autoenablesItems = false
        for url in applications {
            let application = item(FileManager.default.displayName(atPath: url.path), .openWith)
            application.representedObject = url as NSURL
            submenu.addItem(application)
        }
        openWith.submenu = submenu
        openWith.isEnabled = !applications.isEmpty
        menu.addItem(openWith)
        menu.addItem(.separator())
        menu.addItem(item("另存为…", .save, enabled: !file.directory))
        menu.addItem(.separator())
        menu.addItem(item("复制路径", .copyPath))
        menu.addItem(item("复制文件内容", .copyContent, enabled: file.isText || file.isRaster))
        menu.addItem(.separator())
        menu.addItem(item("在 Finder 中显示", .reveal))
        return menu
    }

    private func item(_ title: String, _ action: Action, enabled: Bool = true) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: #selector(selectItem(_:)), keyEquivalent: "")
        item.target = self
        item.tag = action.rawValue
        item.isEnabled = enabled
        return item
    }

    private func systemApplication(_ name: String) -> URL? {
        let workspace = NSWorkspace.shared
        guard let application = workspace.urlForApplication(withBundleIdentifier: name)?.resolvingSymlinksInPath(),
              application.path.hasPrefix("/System/Applications/") || application.path.hasPrefix("/System/Library/CoreServices/"),
              Bundle(url: application)?.bundleIdentifier == name else { return nil }
        return application
    }

    private var terminalApplication: URL? { systemApplication("com.apple.Terminal") }

    private func passiveApplication(_ url: URL) -> Bool {
        guard url.pathExtension.lowercased() == "app", let id = Bundle(url: url)?.bundleIdentifier else { return false }
        return !["com.apple.Terminal", "com.googlecode.iterm2", "dev.warp.Warp-Stable"].contains(id)
    }

    private func defaultApplication() -> URL? {
        if file.isText && file.needsSafeEditor { return systemApplication("com.apple.TextEdit") }
        guard file.isText || (file.isPassive && !file.needsSafeEditor),
              let url = NSWorkspace.shared.urlForApplication(toOpen: file.url), passiveApplication(url) else {
            return file.isText ? systemApplication("com.apple.TextEdit") : nil
        }
        return url
    }

    private func openingApplications() -> [URL] {
        if file.isText && file.needsSafeEditor { return [systemApplication("com.apple.TextEdit")].compactMap { $0 } }
        guard file.isText || (file.isPassive && !file.needsSafeEditor) else { return [] }
        var apps = NSWorkspace.shared.urlsForApplications(toOpen: file.url).filter(passiveApplication)
        if file.isText, let edit = systemApplication("com.apple.TextEdit") { apps.append(edit) }
        return Array(Set(apps)).sorted { $0.lastPathComponent.localizedStandardCompare($1.lastPathComponent) == .orderedAscending }
    }

    @objc private func selectItem(_ sender: NSMenuItem) {
        guard sender.isEnabled, let action = Action(rawValue: sender.tag) else { return }
        let application = sender.representedObject as? URL
        let needsAccess = action != .copyPath && action != .reveal
        checked {
            if self.file.allowed || !needsAccess {
                self.perform(action, application: application)
            } else {
                self.askAccess { self.perform(action, application: application) }
            }
        }
    }

    private func checked(_ run: @escaping () -> Void) {
        revalidate { valid in
            DispatchQueue.main.async {
                do {
                    guard valid else { throw LocalMenuFailure.changed }
                    _ = try self.file.checked()
                    run()
                } catch { self.show(error) }
            }
        }
    }

    private func askAccess(_ run: @escaping () -> Void) {
        guard let window, window.attachedSheet == nil else { return }
        let panel = NSOpenPanel()
        panel.title = "授权本次文件操作"
        panel.prompt = "允许本次操作"
        panel.directoryURL = file.url.deletingLastPathComponent()
        panel.canChooseDirectories = file.directory
        panel.canChooseFiles = !file.directory
        panel.allowsMultipleSelection = false
        panel.resolvesAliases = false
        panel.nameFieldStringValue = file.location.name
        panel.message = "选择刚才菜单中的同一个\(file.directory ? "目录" : "文件")。"
        panel.beginSheetModal(for: window) { response in
            guard response == .OK else { return }
            let sameSelection = panel.url.flatMap { try? self.file.matchesSelection($0) } == true
            afterLocalMenuSheet(isAttached: { [weak window, weak panel] in panel != nil && window?.attachedSheet === panel }) {
                guard sameSelection else { self.show(LocalMenuFailure.changed); return }
                self.checked(run)
            }
        }
    }

    private func perform(_ action: Action, application: URL?) {
        let workspace = NSWorkspace.shared
        do {
            switch action {
            case .open where file.directory:
                let package = (try? file.url.resourceValues(forKeys: [.isPackageKey]).isPackage) == true
                if package || ["app", "bundle", "plugin", "pkg"].contains(file.suffix) {
                    workspace.activateFileViewerSelecting([file.url])
                } else {
                    guard let finder = systemApplication("com.apple.finder") else { throw LocalMenuFailure.unsupported }
                    workspace.open([file.url], withApplicationAt: finder,
                                   configuration: NSWorkspace.OpenConfiguration(), completionHandler: nil)
                }
            case .open where file.isText && file.allowed && openPreview != nil:
                _ = try file.text()
                openPreview?()
            case .open, .openWith:
                guard let app = (action == .open ? defaultApplication() : application),
                      action == .open || openingApplications().contains(app) else { throw LocalMenuFailure.unsupported }
                let trustedEditor = systemApplication("com.apple.TextEdit")
                background {
                    if self.file.isText {
                        let text = try self.file.text()
                        if self.file.needsSafeEditor || text.hasPrefix("#!") {
                            guard app.resolvingSymlinksInPath() == trustedEditor else { throw LocalMenuFailure.unsupported }
                        }
                    } else { try self.file.checkPassiveHeader() }
                    let reference = try self.file.fileReference()
                    DispatchQueue.main.async {
                        self.openReference(reference, using: app)
                    }
                }
            case .terminal:
                guard let terminal = terminalApplication else { throw LocalMenuFailure.unsupported }
                let directory = file.directory ? file.url : file.url.deletingLastPathComponent()
                workspace.open([directory], withApplicationAt: terminal,
                               configuration: NSWorkspace.OpenConfiguration(), completionHandler: nil)
            case .save:
                savePanel()
            case .copyPath:
                let board = NSPasteboard.general
                board.clearContents()
                board.setString(file.location.path, forType: .string)
            case .copyContent:
                let board = NSPasteboard.general
                if file.isText {
                    let text = try file.text()
                    board.clearContents()
                    board.setString(text, forType: .string)
                } else if file.isRaster, let type = UTType(filenameExtension: file.suffix), type.conforms(to: .image) {
                    let data = try file.bytes(limit: rasterCopyLimit)
                    try file.checkPassiveBytes(Array(data.prefix(32)))
                    board.clearContents()
                    board.setData(data, forType: NSPasteboard.PasteboardType(type.identifier))
                } else { throw LocalMenuFailure.unsupported }
            case .reveal:
                workspace.activateFileViewerSelecting([file.url])
            }
        } catch { show(error) }
    }

    private func openReference(_ reference: NSURL, using application: URL) {
        do {
            try openLocalMenuFileReference(reference, application: application, configuration: .init()) { _, failure in
                if let failure { DispatchQueue.main.async { self.show(failure) } }
            }
        } catch { show(error) }
    }

    private func savePanel() {
        guard !file.directory, let window, window.attachedSheet == nil else { return }
        let panel = NSSavePanel()
        panel.nameFieldStringValue = file.location.name
        panel.directoryURL = file.url.deletingLastPathComponent()
        panel.canCreateDirectories = true
        panel.beginSheetModal(for: window) { response in
            guard response == .OK, let url = panel.url else { return }
            let selected = Result { try LocalMenuSave(source: self.file, to: url) }
            afterLocalMenuSheet(isAttached: { [weak window, weak panel] in panel != nil && window?.attachedSheet === panel }) {
                switch selected {
                case .success(let save): self.checked { self.background { try save.commit() } }
                case .failure(let error): self.show(error)
                }
            }
        }
    }

    private func background(_ work: @escaping () throws -> Void) {
        DispatchQueue.global(qos: .userInitiated).async {
            do { try work() } catch { DispatchQueue.main.async { self.show(error) } }
        }
    }

    private func show(_ error: Error) {
        guard let window, window.isVisible, window.attachedSheet == nil else { return }
        let alert = NSAlert()
        alert.messageText = "无法完成文件操作"
        alert.informativeText = error.localizedDescription
        alert.addButton(withTitle: "知道了")
        alert.beginSheetModal(for: window)
    }
}
