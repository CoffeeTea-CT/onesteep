import AppKit
import Darwin
import Foundation

private final class Receiver: NSObject, NSApplicationDelegate {
    private func receive(_ url: URL) {
        defer { NSApplication.shared.terminate(nil) }
        guard let root = Bundle.main.object(forInfoDictionaryKey: "SteepProbeRoot") as? String,
              let output = Bundle.main.object(forInfoDictionaryKey: "SteepProbeResult") as? String,
              root.hasPrefix("/private/tmp/"), output.hasPrefix(root + "/"), url.isFileURL,
              url.path.hasPrefix(root + "/"), let text = try? String(contentsOf: url, encoding: .utf8) else { return }
        var info = stat()
        guard stat(url.path, &info) == 0 else { return }
        let receipt = ["path": url.path, "text": text, "dev": String(UInt32(bitPattern: info.st_dev)), "ino": String(info.st_ino)]
        if let bytes = try? JSONSerialization.data(withJSONObject: receipt) {
            try? bytes.write(to: URL(fileURLWithPath: output), options: .atomic)
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard urls.count == 1 else { return }
        receive(urls[0])
    }

    func application(_ sender: NSApplication, openFile filename: String) -> Bool {
        receive(URL(fileURLWithPath: filename))
        return true
    }
}

@main struct NativeMenuReceiver {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let receiver = Receiver()
        app.delegate = receiver
        withExtendedLifetime(receiver) { app.run() }
    }
}
