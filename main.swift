import AppKit
import Foundation
import WebKit

/// 平板有线传输助手 - 原生 macOS App 宿主（单实例 + 程序坞状态指示 + WKWebView）
final class AppDelegate: NSObject, NSApplicationDelegate, WKUIDelegate, WKScriptMessageHandler {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var serverProcess: Process?
    private let port = 18765
    private var serverURL: URL { URL(string: "http://127.0.0.1:\(port)/")! }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()
        setupWindow()
        startBackendAndLoad()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        // 再次点击程序坞图标时，始终聚焦/还原当前唯一窗口，绝不多开
        if let win = window {
            if win.isMiniaturized {
                win.deminiaturize(nil)
            }
            win.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        // 关闭主窗口时同步退出应用与后台服务，程序坞小圆点随即熄灭
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        stopBackend()
    }

    /// 创建标准 macOS 菜单栏（支持复制粘贴、刷新、隐藏与 ⌘+Q 退出）
    private func setupMainMenu() {
        let mainMenu = NSMenu()

        // 应用主菜单
        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu(title: "安卓pad传输助手")
        appMenu.addItem(withTitle: "隐藏 安卓pad传输助手", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出 安卓pad传输助手", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appMenuItem.submenu = appMenu

        // 编辑菜单（确保输入框内 ⌘C / ⌘V / ⌘X / ⌘A / ⌘Z 正常生效）
        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu

        // 窗口菜单
        let winMenuItem = NSMenuItem()
        mainMenu.addItem(winMenuItem)
        let winMenu = NSMenu(title: "窗口")
        let reloadItem = NSMenuItem(title: "重新加载界面", action: #selector(reloadWebView), keyEquivalent: "r")
        reloadItem.target = self
        winMenu.addItem(reloadItem)
        winMenu.addItem(NSMenuItem.separator())
        winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winMenuItem.submenu = winMenu

        NSApp.mainMenu = mainMenu
    }

    @objc private func reloadWebView() {
        webView?.reload()
    }

    /// 创建原生窗口与 WKWebView
    private func setupWindow() {
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "quitApp")

        let rect = NSRect(x: 0, y: 0, width: 1200, height: 780)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "安卓pad传输助手"
        window.minSize = NSSize(width: 920, height: 600)
        window.center()

        webView = WKWebView(frame: rect, configuration: config)
        webView.uiDelegate = self
        webView.autoresizingMask = [.width, .height]
        window.contentView = webView

        // 启动加载提示，避免冷启动短暂白屏
        let loadingHTML = """
        <!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">
        <body style="font-family:-apple-system,PingFang SC,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;background:#f4f6f9;color:#475569;">
          <div style="text-align:center;">
            <div style="font-size:18px;font-weight:600;margin-bottom:8px;">正在启动安卓pad传输助手...</div>
            <div style="font-size:13px;color:#64748b;">正在初始化本地传输引擎与扫描 USB 设备</div>
          </div>
        </body></html>
        """
        webView.loadHTMLString(loadingHTML, baseURL: nil)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    /// 查找本机可用的 Python3 解释器
    private func resolvePythonBinary() -> String {
        let candidates = [
            "/usr/local/bin/python3",
            "/opt/homebrew/bin/python3",
            "/usr/bin/python3",
        ]
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            return path
        }
        return "/usr/bin/python3"
    }

    /// 若旧版独立服务仍在占用端口，先请求其优雅退出
    private func shutdownStaleServerIfNeeded() {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/shutdown") else { return }
        var req = URLRequest(url: url, timeoutInterval: 0.5)
        req.httpMethod = "POST"
        req.httpBody = "{}".data(using: .utf8)
        let sem = DispatchSemaphore(value: 0)
        URLSession.shared.dataTask(with: req) { _, _, _ in sem.signal() }.resume()
        _ = sem.wait(timeout: .now() + 0.6)
        Thread.sleep(forTimeInterval: 0.25)
    }

    /// 检测本地服务端口是否已就绪
    private func isBackendReady() -> Bool {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/task") else { return false }
        var ready = false
        let sem = DispatchSemaphore(value: 0)
        var req = URLRequest(url: url, timeoutInterval: 0.4)
        req.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        URLSession.shared.dataTask(with: req) { _, resp, err in
            if err == nil, let http = resp as? HTTPURLResponse, http.statusCode == 200 {
                ready = true
            }
            sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 0.5)
        return ready
    }

    /// 拉起内嵌的 server.py 并在就绪后加载页面
    private func startBackendAndLoad() {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }

            if self.isBackendReady() {
                self.shutdownStaleServerIfNeeded()
            }

            guard let resURL = Bundle.main.resourceURL else { return }
            let scriptPath = resURL.appendingPathComponent("server.py").path
            let pythonBin = self.resolvePythonBinary()

            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: pythonBin)
            proc.arguments = [scriptPath]
            var env = ProcessInfo.processInfo.environment
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            env["MATEPAD_PORT"] = "\(self.port)"
            proc.environment = env

            // 将日志输出到 /tmp/matepad_transfer.log 便于排查
            let logPath = "/tmp/matepad_transfer.log"
            FileManager.default.createFile(atPath: logPath, contents: nil, attributes: nil)
            if let logHandle = FileHandle(forWritingAtPath: logPath) {
                logHandle.seekToEndOfFile()
                proc.standardOutput = logHandle
                proc.standardError = logHandle
            }

            do {
                try proc.run()
                self.serverProcess = proc
            } catch {
                DispatchQueue.main.async {
                    let alert = NSAlert()
                    alert.messageText = "启动本地传输服务失败"
                    alert.informativeText = error.localizedDescription
                    alert.runModal()
                }
                return
            }

            // 轮询等待后端就绪（最多 5 秒）
            for _ in 0..<40 {
                if self.isBackendReady() {
                    break
                }
                Thread.sleep(forTimeInterval: 0.12)
            }

            DispatchQueue.main.async {
                self.webView.load(URLRequest(url: self.serverURL))
            }
        }
    }

    /// 优雅关闭后台 server.py 子进程
    private func stopBackend() {
        if let proc = serverProcess, proc.isRunning {
            proc.terminate()
            DispatchQueue.global().asyncAfter(deadline: .now() + 0.5) {
                if proc.isRunning {
                    kill(proc.processIdentifier, SIGKILL)
                }
            }
        }
        serverProcess = nil
    }

    // MARK: - WKScriptMessageHandler（响应前端「退出」按钮）
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        if message.name == "quitApp" {
            NSApp.terminate(nil)
        }
    }

    // MARK: - WKUIDelegate（支持原生 alert / confirm / prompt 弹窗）
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "提示"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        alert.runModal()
        completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "请确认"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        let response = alert.runModal()
        completionHandler(response == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = prompt
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        input.stringValue = defaultText ?? ""
        alert.accessoryView = input
        alert.window.initialFirstResponder = input
        let response = alert.runModal()
        if response == .alertFirstButtonReturn {
            completionHandler(input.stringValue)
        } else {
            completionHandler(nil)
        }
    }
}

// ===== 严格单实例入口：若已有同应用在运行，直接将其窗口拉到最前并退出新进程 =====
let bundleId = Bundle.main.bundleIdentifier ?? "com.local.matepad.transfer"
let currentPid = ProcessInfo.processInfo.processIdentifier
let others = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)
    .filter { $0.processIdentifier != currentPid }

if let existing = others.first {
    existing.activate(options: [.activateAllWindows])
    exit(0)
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
