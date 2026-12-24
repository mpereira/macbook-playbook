// copy-screenshots FOLDER
// Copies each new screenshot in FOLDER to the clipboard, and leaves the file
// there. macOS itself saves a screenshot to a file or to the clipboard, not to
// both. A LaunchAgent keeps this running (tasks/screenshots.yml).
//
// macOS writes the file when the preview in the corner of the screen goes away.
// Not copied: screen recordings, pictures that aren't screenshots, and old
// screenshots that iCloud Drive brings from another Mac.
import AppKit
import UniformTypeIdentifiers

guard CommandLine.arguments.count == 2 else {
    fputs("usage: copy-screenshots FOLDER\n", stderr)
    exit(64)
}
let folder = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let newest: TimeInterval = 10 * 60  // The preview can stay open for a while.

func names() -> Set<String> {
    do {
        return Set(try FileManager.default.contentsOfDirectory(atPath: folder.path).filter { !$0.hasPrefix(".") })
    } catch {
        fputs("copy-screenshots: \(error.localizedDescription)\n", stderr)
        exit(1)
    }
}

// macOS marks each screenshot with this attribute.
func isScreenshot(_ file: URL) -> Bool {
    getxattr(file.path, "com.apple.metadata:kMDItemIsScreenCapture", nil, 0, 0, 0) > 0
}

func copy(_ file: URL, attempts: Int = 10) {
    guard let values = try? file.resourceValues(forKeys: [.contentTypeKey, .creationDateKey]),
        let type = values.contentType, type.conforms(to: .image),
        let created = values.creationDate, -created.timeIntervalSinceNow < newest
    else { return }
    // The mark and the contents can come a moment after the name.
    guard isScreenshot(file), let data = try? Data(contentsOf: file), let image = NSImage(data: data) else {
        if attempts > 1 {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { copy(file, attempts: attempts - 1) }
        }
        return
    }
    let clipboard = NSPasteboard.general
    clipboard.clearContents()
    if type == .png {
        clipboard.setData(data, forType: .png)
    } else {
        clipboard.writeObjects([image])
    }
}

let descriptor = open(folder.path, O_EVTONLY)
guard descriptor >= 0 else {
    fputs("copy-screenshots: \(folder.path): \(String(cString: strerror(errno)))\n", stderr)
    exit(1)
}
var seen = names()
let watcher = DispatchSource.makeFileSystemObjectSource(
    fileDescriptor: descriptor, eventMask: [.write, .delete, .rename], queue: .main)
watcher.setEventHandler {
    // launchd starts it again, on the folder that is there then.
    if !watcher.data.isDisjoint(with: [.delete, .rename]) { exit(1) }
    let now = names()
    now.subtracting(seen).sorted().forEach { copy(folder.appendingPathComponent($0)) }
    seen = now
}
watcher.resume()
dispatchMain()
