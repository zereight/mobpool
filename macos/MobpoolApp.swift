// Mobpool.app GUI host: a small AppKit + WKWebView shell around the
// Python GUI server bundled as mobpool.pyz in Contents/Resources.
//
// The GUI binary takes no CLI contract: bare `mobpool` on PATH belongs to
// the separate CLI wrapper (Contents/Resources/bin/mobpool), and Finder
// launches may pass -psn_* arguments that must never reach argparse.
//
// Server lifetime follows app lifetime: this process keeps the child's
// stdin pipe open, and the Python side (MOBPOOL_GUI_WATCH_STDIN=1) exits
// on stdin EOF -- including when the app is force-quit, where
// applicationWillTerminate never runs.

import AppKit
import WebKit

@main
struct MobpoolMain {
    static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.regular)
        app.run()
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    private var window: NSWindow?
    private var webView: WKWebView?
    private var child: Process?
    private var stdinPipe: Pipe?
    private var outputBuffer = ""
    private var didLoadURL = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMainMenu()
        let newWindow = makeWindow()
        window = newWindow
        newWindow.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        startServer()
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopServer()
    }

    func applicationShouldHandleReopen(
        _ sender: NSApplication,
        hasVisibleWindows flag: Bool
    ) -> Bool {
        if let window {
            window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
        return true
    }

    // MARK: - Menu

    private func buildMainMenu() {
        // A bare swiftc binary has no default menu, which would leave
        // Cmd+C/V/X/A/Q/W dead (including copy in the WKWebView).
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(
            withTitle: "Quit Mobpool",
            action: #selector(NSApplication.terminate(_:)),
            keyEquivalent: "q"
        )
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(
            withTitle: "Select All",
            action: #selector(NSResponder.selectAll(_:)),
            keyEquivalent: "a"
        )
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        let windowMenuItem = NSMenuItem()
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(
            withTitle: "Minimize",
            action: #selector(NSWindow.performMiniaturize(_:)),
            keyEquivalent: "m"
        )
        windowMenu.addItem(
            withTitle: "Close",
            action: #selector(NSWindow.performClose(_:)),
            keyEquivalent: "w"
        )
        windowMenuItem.submenu = windowMenu
        mainMenu.addItem(windowMenuItem)

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = windowMenu
    }

    // MARK: - Window

    private func makeWindow() -> NSWindow {
        let view = WKWebView(frame: .zero)
        view.navigationDelegate = self
        webView = view

        let newWindow = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1220, height: 820),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        newWindow.title = "Mobpool"
        newWindow.contentView = view
        newWindow.minSize = NSSize(width: 720, height: 480)
        newWindow.center()
        return newWindow
    }

    // MARK: - Python discovery

    private func pythonCandidates() -> [String] {
        // /usr/bin/python3 (usually 3.9.x on macOS) goes last and is only
        // accepted when it reports >= 3.10, so it cannot shadow Homebrew
        // or trigger a Command Line Tools install prompt.
        var candidates: [String] = []
        if let override = ProcessInfo.processInfo.environment["MOBPOOL_PYTHON"],
            !override.isEmpty
        {
            candidates.append(override)
        }
        candidates += [
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
        ]
        let pathEnv = ProcessInfo.processInfo.environment["PATH"] ?? ""
        for dir in pathEnv.split(separator: ":") {
            candidates.append("\(dir)/python3")
        }
        candidates.append("/usr/bin/python3")

        var seen = Set<String>()
        var unique: [String] = []
        for candidate in candidates where !seen.contains(candidate) {
            seen.insert(candidate)
            unique.append(candidate)
        }
        return unique
    }

    private func pythonVersion(at path: String) -> (Int, Int) {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: path)
        proc.arguments = [
            "-c",
            "import sys; print('%d.%d' % sys.version_info[:2])",
        ]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = Pipe()
        do {
            try proc.run()
        } catch {
            return (0, 0)
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        guard proc.terminationStatus == 0,
            let text = String(data: data, encoding: .utf8)
        else {
            return (0, 0)
        }
        let nums = text
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .split(separator: ".")
            .compactMap { Int($0) }
        guard nums.count >= 2 else { return (0, 0) }
        return (nums[0], nums[1])
    }

    private func usablePython() -> String? {
        let fm = FileManager.default
        for candidate in pythonCandidates() {
            if !fm.isExecutableFile(atPath: candidate) {
                continue
            }
            if pythonVersion(at: candidate) >= (3, 10) {
                return candidate
            }
        }
        return nil
    }

    // MARK: - Server child

    private func startServer() {
        guard let python = usablePython() else {
            showAlert(
                title: "Python 3.10+ not found",
                message: """
                Mobpool needs Python 3.10 or newer, but none was found.
                Install one with `brew install python` (or from python.org), \
                or set MOBPOOL_PYTHON to a Python 3.10+ interpreter, then reopen Mobpool.
                """
            )
            NSApp.terminate(nil)
            return
        }
        guard
            let pyz = Bundle.main.url(forResource: "mobpool", withExtension: "pyz")
        else {
            showAlert(
                title: "Bundled CLI missing",
                message:
                    "mobpool.pyz was not found in Contents/Resources. Rebuild Mobpool.app."
            )
            NSApp.terminate(nil)
            return
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: python)
        proc.arguments = [pyz.path, "gui", "--port", "0", "--no-open"]

        var env = ProcessInfo.processInfo.environment
        // Finder/Spotlight launches carry a minimal PATH without Homebrew,
        // which would hide simslim/adb from the Python side.
        let brewPath = "/opt/homebrew/bin:/usr/local/bin"
        env["PATH"] = brewPath + ":" + (env["PATH"] ?? "/usr/bin:/bin")
        env["MOBPOOL_GUI_WATCH_STDIN"] = "1"
        proc.environment = env

        let stdin = Pipe()
        let stdout = Pipe()
        let stderr = Pipe()
        proc.standardInput = stdin
        proc.standardOutput = stdout
        proc.standardError = stderr
        stdinPipe = stdin
        child = proc

        stdout.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty, let self,
                let text = String(data: data, encoding: .utf8)
            else {
                return
            }
            self.handleServerOutput(text)
        }
        stderr.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            if !data.isEmpty, let text = String(data: data, encoding: .utf8) {
                NSLog("[mobpool-gui] \(text)")
            }
        }

        do {
            try proc.run()
        } catch {
            showAlert(title: "Could not start Mobpool", message: "\(error)")
            NSApp.terminate(nil)
        }
    }

    private func handleServerOutput(_ text: String) {
        outputBuffer += text
        while let newline = outputBuffer.firstIndex(of: "\n") {
            let line = String(outputBuffer[..<newline])
            outputBuffer = String(outputBuffer[outputBuffer.index(after: newline)...])
            let prefix = "mobpool GUI running at "
            if line.hasPrefix(prefix) && !didLoadURL {
                let urlText = line.dropFirst(prefix.count)
                    .trimmingCharacters(in: .whitespaces)
                if let url = URL(string: urlText) {
                    didLoadURL = true
                    DispatchQueue.main.async { [weak self] in
                        self?.webView?.load(URLRequest(url: url))
                    }
                }
            }
        }
    }

    private func stopServer() {
        // Stdin EOF is the primary signal (works even after SIGKILL of
        // this app, where applicationWillTerminate never runs); SIGTERM
        // makes the Python side exit gracefully right away.
        if let stdinPipe {
            try? stdinPipe.fileHandleForWriting.close()
            self.stdinPipe = nil
        }
        guard let child else { return }
        child.terminate()
        let deadline = Date().addingTimeInterval(2)
        while child.isRunning && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if child.isRunning {
            kill(child.processIdentifier, SIGKILL)
        }
        self.child = nil
    }

    private func showAlert(title: String, message: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message
        alert.alertStyle = .warning
        alert.runModal()
    }
}
