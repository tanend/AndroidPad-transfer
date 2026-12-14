# 安卓pad传输助手 (AndroidPad-transfer)

一款专为 **macOS** 打造的轻量级**全简体中文有线文件传输工具**，原生单实例窗口（Swift + AppKit + WKWebView），同时支持 **ADB** 与 **MTP** 双引擎，解决 Mac 通过数据线向小米 Pad、华为 MatePad（含 HarmonyOS NEXT）等平板高速无损传文件的痛点。

## 核心特性

- **ADB + MTP 双引擎自动识别**：
  - **小米 Pad / 开启 USB 调试的安卓设备**：自动走 **ADB 极速模式**，免切换 MTP、锁屏不断连，支持左侧选中 `.apk` 后**一键直接安装到平板**。
  - **华为 MatePad（HarmonyOS NEXT）及仅开 MTP 的设备**：自动走 **MTP 避坑模式**，自动清理 macOS 新版系统抢占接口的 `ptpcamerad` 进程，彻底绕开 OpenMTP 触发鸿蒙 MTP 死锁的 `properties` 查询。
  - **多设备切换**：同时插入多台平板时，顶栏自动显示设备下拉框一键切换。
- **零拷贝高速直传 + 字节级校验**：直接读取 Mac 本地路径推送，实时显示百分比进度；单文件传输完成后自动比对 Mac 本地与平板端的精确字节数，避免坏包。
- **原生 macOS 单实例体验**：程序坞正常显示运行状态小圆点，重复点击图标始终聚焦当前唯一窗口（不会多开）；关闭窗口或按 `⌘ + Q` 自动清理后台服务进程。
- **快传文字 / 链接（一键读 Mac 剪贴板）**：
  - **平板直开网址（ADB）**：输入或粘贴链接一键唤起平板浏览器直接打开。
  - **系统分享/复制面板（ADB）**：直接将文字推送到平板系统分享卡片，一键复制进剪贴板或存入笔记。
  - **交互便签秒传（全平台通用）**：自动提取全部网址生成可点击链接并内置「一键复制全文」按钮的 `.html` 便签（也支持 `.txt` / `.md`），有线直传至平板当前目录。
- **USB 反向共享 VPN（集成 `gnirehtet`）**：
  - 顶栏实时状态灯同步当前 `gnirehtet` 中继与 ADB 反向隧道（端口 `31416`）状态。
  - 自动探测 Shadowrocket / Clash Fake-IP 虚拟网卡（优先使用 `198.18.0.2`，否则回退 `8.8.8.8`），支持自定义 DNS、一键启停与实时日志查看。
  - 关闭传输助手窗口不会中断已开启的 USB VPN 共享。
- **全简体中文双栏文件管理**：左侧浏览 Mac（自动扫描外接/副盘卷），右侧浏览平板内部存储；支持拖拽上传、双向下载、新建文件夹、重命名、删除与一键重置 USB 连接。

## 运行环境

- macOS 12 及以上（Apple Silicon / Intel 均可编译）
- Xcode Command Line Tools（提供 `swiftc`，用于编译原生宿主程序）
- Python 3（系统自带或 Homebrew 安装均可）
- `adb`（仅 ADB 模式需要，程序会自动检测系统 PATH、Android SDK 或 Unity 内置的 `adb`）
- `gnirehtet`（仅「USB 共享 VPN」功能需要，可通过 `brew install gnirehtet` 安装）

## 快速构建与安装

```bash
git clone git@github.com:tanend/AndroidPad-transfer.git
cd AndroidPad-transfer
chmod +x build.sh
./build.sh
```

构建完成后会自动安装至 `/Applications/安卓pad传输助手.app`，直接双击或通过 Spotlight 搜索「安卓pad传输助手」即可启动。

## 使用提示

- **小米 Pad / 安卓平板（推荐 ADB 模式）**：在平板开启「开发者选项 → USB 调试」并点击允许调试，插线即连，支持高速读写 `/sdcard` 及一键安装 APK。
- **华为 MatePad（MTP 模式）**：保持平板亮屏解锁，下拉通知栏将 USB 模式设为「传输文件」即可；若连接异常，点击右上角「重新扫描 / 重置」即可自动清理系统占用并复位。
- **自定义左侧快捷目录（可选）**：可在用户主目录创建 `~/.androidpad-transfer-shortcuts.json` 置顶常用目录：
  ```json
  [
    { "label": "APK 构建目录", "path": "~/Documents/Builds/Android" }
  ]
  ```

## 项目结构

```text
AndroidPad-transfer/
├── main.swift      # macOS 原生单实例窗口与后台进程生命周期托管（AppKit + WKWebView）
├── server.py       # 本地 HTTP API 与 ADB / MTP 双引擎核心实现（零外部 Python 依赖）
├── index.html      # 全简体中文双栏前端交互界面
├── build.sh        # 一键编译、生成图标、打包与本地签名脚本
└── bin/
    └── mtp-cli     # 独立无外部依赖的 MTP 命令行工具
```

## 致谢

- MTP 底层命令行工具 `bin/mtp-cli` 来自开源项目 [android-file-transfer-linux](https://github.com/whoozle/android-file-transfer-linux)（LGPL-2.1）。
