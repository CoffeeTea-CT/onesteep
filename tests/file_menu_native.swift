import AppKit
import CoreFoundation
import Darwin
import Foundation

private enum ProbeError: Error { case failed(String) }

private func expect(_ check: @autoclosure () throws -> Bool, _ label: String) throws {
    guard try check() else { throw ProbeError.failed(label) }
}

private func refused(_ label: String, _ operation: () throws -> Void) throws {
    do { try operation() } catch { return }
    throw ProbeError.failed(label)
}

private func file(_ url: URL, allowed: Bool = true, text: Bool = true, directory: Bool = false) throws -> LocalMenuFile {
    var info = stat()
    guard stat(url.path, &info) == 0 else { throw ProbeError.failed("missing fixture") }
    let identity = LocalMenuIdentity(info)
    guard let selected = LocalMenuFile(["path": url.path, "kind": directory ? "dir" : "file", "allowed": allowed,
                                        "can_copy_text": text, "dev": String(identity.device), "ino": String(identity.inode)]) else {
        throw ProbeError.failed("invalid fixture metadata")
    }
    return selected
}

private func quarantine(_ value: Data, at url: URL) throws {
    guard let path = LocalMenuPath(url.path) else { throw ProbeError.failed("invalid quarantine path") }
    let descriptor = try path.open(directory: false, reading: true)
    let code = value.withUnsafeBytes { bytes in
        fsetxattr(descriptor.descriptor, "com.apple.quarantine", bytes.baseAddress, bytes.count, 0, 0)
    }
    try expect(code == 0, "write quarantine fixture")
}

private func quarantine(at url: URL) throws -> Data {
    guard let path = LocalMenuPath(url.path) else { throw ProbeError.failed("invalid quarantine path") }
    let descriptor = try path.open(directory: false, reading: true)
    let size = fgetxattr(descriptor.descriptor, "com.apple.quarantine", nil, 0, 0, 0)
    guard size > 0 else { throw ProbeError.failed("quarantine was lost") }
    var value = Data(count: size)
    let count = value.withUnsafeMutableBytes { bytes in
        fgetxattr(descriptor.descriptor, "com.apple.quarantine", bytes.baseAddress, bytes.count, 0, 0)
    }
    try expect(count == size, "read retained quarantine")
    return value
}

private func fileChecks(_ base: URL) throws {
    let files = FileManager.default
    let text = base.appendingPathComponent("文件与空格.txt")
    let signature = Data("合成 UTF-8 文档\n".utf8)
    try signature.write(to: text)
    let original = try file(text)
    try expect(try original.text() == String(decoding: signature, as: UTF8.self), "text round trip")
    let shortText = URL(fileURLWithPath: "/tmp" + text.path.dropFirst("/private/tmp".count))
    try expect(shortText.path.hasPrefix("/tmp/"), "exercise the unresolved system alias returned by AppKit")
    try expect(try original.matchesSelection(shortText), "Open panel short system path matches the selected file")
    let shortRoot = URL(fileURLWithPath: "/tmp" + base.path.dropFirst("/private/tmp".count), isDirectory: true)
    try expect(try file(base, directory: true).matchesSelection(shortRoot), "Open panel short system path matches the selected directory")
    let alternateName = base.appendingPathComponent("same-inode-but-different-path.txt")
    try files.linkItem(at: text, to: alternateName)
    try expect(try !original.matchesSelection(alternateName), "another path is refused even when its inode is identical")
    try files.removeItem(at: alternateName)
    let reference = try original.fileReference()
    try expect(CFURLIsFileReferenceURL(reference as CFURL), "opening uses an identity-bound reference")

    let same = LocalMenuIdentity(device: NSNumber(value: original.identity.device), inode: NSNumber(value: original.identity.inode))
    try expect(same == original.identity && LocalMenuIdentity(device: true, inode: "1") == nil, "lossless metadata")
    try expect(LocalMenuPath("/tmp/../etc") == nil && LocalMenuPath("relative") == nil, "invalid path components")

    let invalid = base.appendingPathComponent("bounded.txt")
    try Data([0x61, 0, 0x62]).write(to: invalid)
    try refused("NUL rejected") { _ = try file(invalid).text() }
    try Data([0xff, 0x61]).write(to: invalid)
    try refused("invalid UTF-8 rejected") { _ = try file(invalid).text() }
    try Data(repeating: 65, count: 4 * 1024 * 1024).write(to: invalid)
    try expect(try file(invalid).text().utf8.count == 4 * 1024 * 1024, "text limit accepted")
    try Data(repeating: 65, count: 4 * 1024 * 1024 + 1).write(to: invalid)
    try refused("text limit rejected") { _ = try file(invalid).text() }

    let link = base.appendingPathComponent("link.txt")
    try files.createSymbolicLink(at: link, withDestinationURL: text)
    try refused("leaf symlink rejected") { _ = try file(link).checked() }
    try expect(try !original.matchesSelection(shortRoot.appendingPathComponent("link.txt")),
               "generic symlink never widens authorization even below the system alias")
    let tree = base.appendingPathComponent("tree", isDirectory: true)
    try files.createDirectory(at: tree, withIntermediateDirectories: false)
    try signature.write(to: tree.appendingPathComponent("child.txt"))
    let alias = base.appendingPathComponent("alias", isDirectory: true)
    try files.createSymbolicLink(at: alias, withDestinationURL: tree)
    try refused("parent symlink rejected") { _ = try file(alias.appendingPathComponent("child.txt")).checked() }
    try expect(try !file(tree.appendingPathComponent("child.txt")).matchesSelection(shortRoot.appendingPathComponent("alias/child.txt")),
               "generic parent symlink never widens authorization")
    let earlier = base.appendingPathComponent("earlier.txt")
    try files.moveItem(at: text, to: earlier)
    try signature.write(to: text)
    try refused("replacement inode rejected") { _ = try original.text() }
    try expect(try !original.matchesSelection(shortText), "matching alias spelling cannot authorize a replacement inode")
    let resolved = CFURLCreateFilePathURL(kCFAllocatorDefault, reference as CFURL, nil)?.takeRetainedValue() as URL?
    try expect(resolved?.path == earlier.path, "reference follows original inode and not replacement")

    let script = base.appendingPathComponent("sample.command")
    try Data("#!/bin/sh\nexit 0\n".utf8).write(to: script)
    try files.setAttributes([.posixPermissions: 0o700], ofItemAtPath: script.path)
    let scriptFile = try file(script)
    try expect(scriptFile.isText && !scriptFile.isRaster && !scriptFile.isZip, "script only exposed as safe text")
    let masquerade = base.appendingPathComponent("script.png")
    try files.copyItem(at: script, to: masquerade)
    try refused("executable png cannot be launched") { try file(masquerade).checkPassiveHeader() }
    let zip = base.appendingPathComponent("archive.zip")
    try Data([0x50, 0x4b, 5, 6] + Array(repeating: 0, count: 18)).write(to: zip)
    let archive = try file(zip)
    try expect(archive.isZip && !archive.isText, "archive copy-text disabled")
    try archive.checkPassiveHeader()

    let pdf = base.appendingPathComponent("format.pdf")
    try Data("%PDF-1.7\n".utf8).write(to: pdf)
    try file(pdf, text: false).checkPassiveHeader()
    try signature.write(to: pdf)
    try refused("renamed text is not PDF") { try file(pdf, text: false).checkPassiveHeader() }
}

private func officeChecks(_ base: URL) throws {
    let files = FileManager.default
    let directory = base.appendingPathComponent("office-source", isDirectory: true)
    let word = directory.appendingPathComponent("word", isDirectory: true)
    try files.createDirectory(at: word, withIntermediateDirectories: true)
    try Data("<Types/>".utf8).write(to: directory.appendingPathComponent("[Content_Types].xml"))
    try Data("<document/>".utf8).write(to: word.appendingPathComponent("document.xml"))
    func archive(_ name: String) throws -> URL {
        let target = base.appendingPathComponent(name)
        let zip = Process()
        zip.executableURL = URL(fileURLWithPath: "/usr/bin/zip")
        zip.currentDirectoryURL = directory
        zip.arguments = ["-q", "-r", target.path, "[Content_Types].xml", "word"]
        try zip.run()
        zip.waitUntilExit()
        try expect(zip.terminationStatus == 0, "make synthetic OOXML archive")
        return target
    }
    try file(archive("ordinary.docx"), text: false).checkPassiveHeader()
    try Data([0xaa]).write(to: word.appendingPathComponent("vbaProject.bin"))
    try refused("macro-bearing archive rejected") { try file(archive("macros.docx"), text: false).checkPassiveHeader() }
}

private func saveChecks(_ base: URL) throws {
    let files = FileManager.default
    let origin = base.appendingPathComponent("source.md")
    let content = Data("仅本机夹具".utf8)
    let marker = Data("0081;00000000;SteepFixture;".utf8)
    try content.write(to: origin)
    try quarantine(marker, at: origin)
    let original = try file(origin)
    let systemAlias = URL(fileURLWithPath: "/tmp" + base.path.dropFirst("/private/tmp".count), isDirectory: true)
    let savedThroughAlias = systemAlias.appendingPathComponent("saved-share.zip")
    try expect(savedThroughAlias.path.hasPrefix("/tmp/"), "exercise an unresolved Save panel alias")
    try LocalMenuSave(source: original, to: savedThroughAlias).commit()
    let physicalSaved = base.appendingPathComponent("saved-share.zip")
    try expect(try Data(contentsOf: physicalSaved) == content && quarantine(at: physicalSaved) == marker,
               "Save panel system alias resolves to the selected physical directory")

    let firstFolder = base.appendingPathComponent("alias-first", isDirectory: true)
    let secondFolder = base.appendingPathComponent("alias-second", isDirectory: true)
    try files.createDirectory(at: firstFolder, withIntermediateDirectories: false)
    try files.createDirectory(at: secondFolder, withIntermediateDirectories: false)
    let aliasFolder = base.appendingPathComponent("save-alias", isDirectory: true)
    try files.createSymbolicLink(at: aliasFolder, withDestinationURL: firstFolder)
    let aliased = try LocalMenuSave(source: original, to: aliasFolder.appendingPathComponent("retargeted.md"))
    try files.removeItem(at: aliasFolder)
    try files.createSymbolicLink(at: aliasFolder, withDestinationURL: secondFolder)
    try refused("retargeted save alias rejected") { try aliased.commit() }
    try expect(try files.contentsOfDirectory(atPath: firstFolder.path).isEmpty &&
                   files.contentsOfDirectory(atPath: secondFolder.path).isEmpty, "neither aliased directory was changed")

    let destination = base.appendingPathComponent("copy.md")
    try LocalMenuSave(source: original, to: destination).commit()
    try expect(try Data(contentsOf: destination) == content && quarantine(at: destination) == marker,
               "atomic copy retains quarantine")

    try Data("事先存在的目标".utf8).write(to: destination)
    try LocalMenuSave(source: original, to: destination).commit()
    try expect(try Data(contentsOf: destination) == content && quarantine(at: destination) == marker,
               "approved overwrite retains quarantine")
    let captured = try LocalMenuSave(source: original, to: destination)
    try files.moveItem(at: destination, to: base.appendingPathComponent("retired.md"))
    let newContent = Data("被调换后的目标".utf8)
    try newContent.write(to: destination)
    try refused("destination identity change rejected") { try captured.commit() }
    try expect(try Data(contentsOf: destination) == newContent, "replacement not overwritten")

    let absent = base.appendingPathComponent("was-absent.md")
    let beforeArrival = try LocalMenuSave(source: original, to: absent)
    try newContent.write(to: absent)
    try refused("concurrent destination creation rejected") { try beforeArrival.commit() }
    try expect(try Data(contentsOf: absent) == newContent, "arrival not overwritten")

    let linked = base.appendingPathComponent("same-inode.md")
    try files.linkItem(at: origin, to: linked)
    try refused("same source inode rejected") { _ = try LocalMenuSave(source: original, to: linked) }
    let alias = base.appendingPathComponent("redirected.md")
    try files.createSymbolicLink(at: alias, withDestinationURL: origin)
    try refused("target symlink rejected") { _ = try LocalMenuSave(source: original, to: alias) }

    let parent = base.appendingPathComponent("save-dir", isDirectory: true)
    try files.createDirectory(at: parent, withIntermediateDirectories: false)
    let replacedParent = try LocalMenuSave(source: original, to: parent.appendingPathComponent("inside.md"))
    try files.moveItem(at: parent, to: base.appendingPathComponent("older-save-dir", isDirectory: true))
    try files.createDirectory(at: parent, withIntermediateDirectories: false)
    try refused("destination directory change rejected") { try replacedParent.commit() }
    try expect(try files.contentsOfDirectory(atPath: parent.path).isEmpty, "replacement folder untouched")
}

private func sheetChecks() throws {
    var attached = true
    var callCount = 0
    var attachedWhenCalled = false
    afterLocalMenuSheet(isAttached: { attached }) {
        callCount += 1
        attachedWhenCalled = attached
    }
    DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(125)) { attached = false }
    let until = Date(timeIntervalSinceNow: 2)
    while callCount == 0 && Date() < until {
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.025))
    }
    try expect(callCount == 1 && !attachedWhenCalled, "save success/error continuations wait for sheet detachment")
}

private func menuChecks(_ base: URL) throws {
    _ = NSApplication.shared
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 340, height: 220),
                          styleMask: [.titled, .closable], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    let src = base.appendingPathComponent("menu-file.command")
    try Data("#!/bin/sh\nexit 1".utf8).write(to: src)
    let selected = try file(src, allowed: false)
    let metadata: [String: Any] = ["path": src.path, "kind": "file", "allowed": false, "can_copy_text": true,
                                   "dev": String(selected.identity.device), "ino": String(selected.identity.inode)]
    guard let owner = LocalFileMenu(metadata: metadata, window: window, openPreview: nil,
                                     revalidate: { $0(true) }) else { throw ProbeError.failed("menu initialization") }
    let menu = owner.makeMenu()
    try expect(menu.items.filter { !$0.isSeparatorItem }.map(\.title) ==
        ["打开文件", "在 Terminal 中打开", "打开方式", "另存为…", "复制路径", "复制文件内容", "在 Finder 中显示"],
        "native menu actions")
    let candidates = menu.item(withTitle: "打开方式")?.submenu?.items.compactMap { $0.representedObject as? URL } ?? []
    try expect(candidates.allSatisfy { Bundle(url: $0)?.bundleIdentifier == "com.apple.TextEdit" },
               "active-file app list keeps safe editor")
    let zip = base.appendingPathComponent("menu-file.zip")
    try Data([0x50, 0x4b, 5, 6]).write(to: zip)
    let archive = try file(zip)
    var archiveMeta = metadata
    archiveMeta["path"] = zip.path
    archiveMeta["dev"] = String(archive.identity.device)
    archiveMeta["ino"] = String(archive.identity.inode)
    let archiveMenu = LocalFileMenu(metadata: archiveMeta, window: window, openPreview: nil,
                                    revalidate: { $0(true) })?.makeMenu()
    try expect(archiveMenu?.item(withTitle: "复制文件内容")?.isEnabled == false, "zip item disabled")
    window.close()
}

private func launchCheck(_ base: URL, handler: URL) throws {
    guard handler.path.hasPrefix("/private/tmp/"),
          let bundle = Bundle(url: handler), let id = bundle.bundleIdentifier,
          id.hasPrefix("com.steep.file-menu-test."),
          let result = bundle.object(forInfoDictionaryKey: "SteepProbeResult") as? String,
          result.hasPrefix(base.path + "/") else { throw ProbeError.failed("isolated handler is required") }
    let origin = base.appendingPathComponent("original-open.md")
    let moved = base.appendingPathComponent("moved-open.md")
    let marker = "实际内容来自被选中的原文件"
    try Data(marker.utf8).write(to: origin)
    let selected = try file(origin)
    let reference = try selected.fileReference()
    try FileManager.default.moveItem(at: origin, to: moved)
    try Data("另一个替换文件".utf8).write(to: origin)
    let config = NSWorkspace.OpenConfiguration()
    config.activates = false
    config.promptsUserIfNeeded = false
    let lock = NSLock()
    var launchFailure: NSError?
    try openLocalMenuFileReference(reference, application: handler, configuration: config) { _, error in
        lock.lock()
        launchFailure = error
        lock.unlock()
    }
    let timeout = Date(timeIntervalSinceNow: 12)
    while !FileManager.default.fileExists(atPath: result), timeout.timeIntervalSinceNow > 0 {
        lock.lock()
        let error = launchFailure
        lock.unlock()
        if let error { throw error }
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.05))
    }
    let delivered = try Data(contentsOf: URL(fileURLWithPath: result))
    guard let receipt = try JSONSerialization.jsonObject(with: delivered) as? [String: String] else {
        throw ProbeError.failed("invalid LaunchServices receipt")
    }
    try expect(receipt["path"] == moved.path && receipt["text"] == marker &&
               receipt["dev"] == String(selected.identity.device) && receipt["ino"] == String(selected.identity.inode),
               "LaunchServices delivered the selected file reference, not the path replacement")
    print("LaunchServices delivered actual original inode and the renamed path to the isolated handler.")
}

@main struct NativeFileMenuQA {
    static func main() throws {
        let args = CommandLine.arguments
        guard (2...3).contains(args.count), let parent = LocalMenuPath(args[1]), parent.path.hasPrefix("/private/tmp/") else {
            throw ProbeError.failed("specify an isolated /private/tmp directory")
        }
        let root = URL(fileURLWithPath: parent.path, isDirectory: true).appendingPathComponent("qa-" + UUID().uuidString)
        let files = FileManager.default
        try files.createDirectory(at: root, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? files.removeItem(at: root) }
        try fileChecks(root)
        try officeChecks(root)
        try saveChecks(root)
        try menuChecks(root)
        try sheetChecks()
        if args.count == 3 {
            try launchCheck(URL(fileURLWithPath: parent.path, isDirectory: true),
                            handler: URL(fileURLWithPath: args[2], isDirectory: true))
        }
        print("Native file menu, inode checks, text limits, atomic save, and quarantine passed.")
    }
}
