import Foundation

// 仅查询单个文件或请求已有iCloud文件下载，不读取文件正文。
let args = CommandLine.arguments
guard args.count == 3, ["status", "download"].contains(args[1]) else { exit(2) }
let url = URL(fileURLWithPath: args[2])
var result: [String: Any] = [:]
do {
    let keys: Set<URLResourceKey> = [.isUbiquitousItemKey, .ubiquitousItemDownloadingStatusKey,
        .ubiquitousItemIsUploadedKey, .ubiquitousItemIsUploadingKey,
        .ubiquitousItemUploadingErrorKey, .ubiquitousItemDownloadingErrorKey]
    let value = try url.resourceValues(forKeys: keys)
    result["ubiquitous"] = value.isUbiquitousItem == true
    result["downloaded"] = value.ubiquitousItemDownloadingStatus == .current
    result["uploaded"] = value.ubiquitousItemIsUploaded ?? false
    result["uploading"] = value.ubiquitousItemIsUploading ?? false
    if let error = value.ubiquitousItemUploadingError { result["upload_error"] = error.localizedDescription }
    if let error = value.ubiquitousItemDownloadingError { result["download_error"] = error.localizedDescription }
    if args[1] == "download" && value.isUbiquitousItem == true {
        try FileManager.default.startDownloadingUbiquitousItem(at: url)
        result["requested"] = true
    }
} catch { result["error"] = error.localizedDescription }
if let data = try? JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]) {
    FileHandle.standardOutput.write(data)
}
