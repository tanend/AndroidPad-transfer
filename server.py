#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
平板有线传输助手 - 本地后端服务（ADB + MTP 双引擎）
支持设备：
1. 小米 Pad / 红米 Pad 及任意开启 USB 调试的 Android 设备（ADB 引擎：极速、免切 MTP、支持一键安装 APK）
2. 华为 MatePad（HarmonyOS NEXT）及仅开启 MTP 的设备（MTP 引擎：自动清理 ptpcamerad、绕开 properties 死锁）
3. 零拷贝直传 Mac 本地文件/文件夹，实时解析百分比进度，传完后自动执行精确字节级完整性校验。
"""

import html
import json
import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ===== 基础路径配置 =====
BASE_DIR = Path(__file__).resolve().parent
MTP_CLI = str(BASE_DIR / "bin" / "mtp-cli")
BUNDLED_ADB = str(BASE_DIR / "bin" / "adb")
UI_HTML_PATH = BASE_DIR / "index.html"
DEFAULT_PORT = int(os.environ.get("MATEPAD_PORT", "18765"))
VPN_LOG_PATH = "/tmp/androidpad_usb_vpn.log"

# 串行化所有 USB 设备操作的全局互斥锁
DEVICE_LOCK = threading.Lock()

# 当前传输任务状态（供前端轮询实时进度）
TASK_LOCK = threading.Lock()
CURRENT_TASK = {
    "id": None,
    "active": False,
    "direction": "",       # upload / download / install
    "filename": "",
    "source": "",
    "target": "",
    "progress": 0,         # 0 ~ 100
    "status": "idle",      # idle / running / verifying / done / error
    "message": "就绪",
    "verified": False,
    "local_size": 0,
    "remote_size": 0,
    "updated_at": 0,
}

# 当前运行中的传输子进程引用，便于重置时强杀
ACTIVE_PROC_LOCK = threading.Lock()
ACTIVE_PROC = None


def update_task(**kwargs):
    """线程安全地更新当前传输任务状态。"""
    with TASK_LOCK:
        CURRENT_TASK.update(kwargs)
        CURRENT_TASK["updated_at"] = time.time()


def get_task_snapshot():
    """获取当前传输任务状态快照。"""
    with TASK_LOCK:
        return dict(CURRENT_TASK)


def find_adb_binary():
    """
    优先查找系统已有或 Unity 正在使用的 adb（避免不同版本 adb 互相重启 daemon），
    若均不存在则回退到 App 内置的 bin/adb。
    """
    # 1. 如果系统中已有正在运行的 adb 进程，优先沿用同路径二进制
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "comm"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        for line in out.splitlines():
            p = line.strip()
            if p.endswith("/adb") and os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    except Exception:
        pass

    # 2. 常见安装路径
    candidates = [
        shutil.which("adb"),
        os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
        "/opt/homebrew/bin/adb",
        "/usr/local/bin/adb",
    ]
    # Unity Hub Editor 内置 Android SDK
    unity_root = Path("/Applications/Unity/Hub/Editor")
    if unity_root.exists():
        for p in sorted(unity_root.glob("*/PlaybackEngines/AndroidPlayer/SDK/platform-tools/adb"), reverse=True):
            candidates.append(str(p))

    candidates.append(BUNDLED_ADB)
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def kill_ptpcamerad():
    """清理新版 macOS 会抢占 MTP 接口的系统相机进程。"""
    for proc_name in ("ptpcamerad", "PTPCamera"):
        try:
            subprocess.run(
                ["killall", "-9", proc_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            pass


def kill_stray_mtp_cli():
    """清理可能残留卡死的 mtp-cli 进程。"""
    try:
        subprocess.run(
            ["pkill", "-9", "-f", MTP_CLI],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except Exception:
        pass


def mtp_quote(path_str: str) -> str:
    """对传给 mtp-cli 子命令的路径参数做安全转义。"""
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def norm_device_path(path_str: str) -> str:
    """规范化平板端逻辑路径（统一以 / 开头，根目录为 /）。"""
    cleaned = (path_str or "/").strip()
    if not cleaned or cleaned == "/":
        return "/"
    return "/" + cleaned.strip("/")


def adb_sdcard_path(logical_path: str) -> str:
    """将逻辑路径（如 /Download）映射为 Android 设备上的 /sdcard 实际路径。"""
    np = norm_device_path(logical_path)
    return "/sdcard" if np == "/" else f"/sdcard{np}"


def run_cmd_capture(cmd, timeout=20):
    """带超时保护的命令执行封装。"""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout, stderr
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise RuntimeError(f"设备命令执行超时（{timeout}秒），请尝试点击“重置 USB 连接”")


def run_process_with_pty_progress(cmd, progress_cb):
    """
    使用伪终端 (pty) 运行传输命令（mtp-cli 或 adb push/pull），
    实时读取百分比进度输出，避免管道缓冲阻塞。
    """
    global ACTIVE_PROC
    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)

    with ACTIVE_PROC_LOCK:
        ACTIVE_PROC = proc

    output_chunks = []
    pct_re = re.compile(r"(\d{1,3})%")
    buffer = ""

    try:
        while True:
            rlist, _, _ = select.select([master_fd], [], [], 0.2)
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                text = data.decode("utf-8", errors="replace")
                output_chunks.append(text)
                buffer += text
                parts = re.split(r"[\r\n]+", buffer)
                buffer = parts[-1]
                for seg in parts[:-1]:
                    matches = pct_re.findall(seg)
                    if matches:
                        pct = min(100, max(0, int(matches[-1])))
                        progress_cb(pct)
            elif proc.poll() is not None:
                try:
                    while True:
                        r2, _, _ = select.select([master_fd], [], [], 0.05)
                        if not r2:
                            break
                        data = os.read(master_fd, 4096)
                        if not data:
                            break
                        output_chunks.append(data.decode("utf-8", errors="replace"))
                except OSError:
                    break
                break
        rc = proc.wait()
        return rc, "".join(output_chunks)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
        with ACTIVE_PROC_LOCK:
            if ACTIVE_PROC is proc:
                ACTIVE_PROC = None


# ==============================================================================
# ADB 引擎（小米 Pad / 红米 Pad / 所有开启 USB 调试的 Android 设备）
# ==============================================================================

def detect_adb_devices():
    """枚举当前已授权连接的 ADB 设备列表。"""
    adb = find_adb_binary()
    if not adb:
        return []
    try:
        rc, out, _ = run_cmd_capture([adb, "devices", "-l"], timeout=8)
    except Exception:
        return []
    if rc != 0:
        return []

    devices = []
    for line in out.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        if state != "device":
            # 未授权或离线设备给出提示项
            if state == "unauthorized":
                devices.append({
                    "id": f"adb:{serial}",
                    "protocol": "adb",
                    "serial": serial,
                    "storage_id": 1,
                    "name": f"未授权设备 ({serial}，请在平板点击允许 USB 调试)",
                    "storage_name": "待授权",
                    "unauthorized": True,
                })
            continue

        # 读取设备市场名或型号名（例如 Redmi Pad SE）
        market_name = ""
        try:
            rc_m, out_m, _ = run_cmd_capture(
                [adb, "-s", serial, "shell", "getprop ro.product.marketname"],
                timeout=4,
            )
            if rc_m == 0:
                market_name = out_m.strip()
        except Exception:
            pass

        if not market_name:
            m = re.search(r"model:(\S+)", line)
            market_name = m.group(1).replace("_", " ") if m else serial

        devices.append({
            "id": f"adb:{serial}",
            "protocol": "adb",
            "serial": serial,
            "storage_id": 1,
            "name": f"{market_name} (ADB 极速)",
            "storage_name": f"{market_name} · 内部存储",
            "unauthorized": False,
        })
    return devices


def list_adb_dir_unlocked(serial: str, logical_path: str):
    """通过 adb shell stat 精确读取 /sdcard 下指定目录的文件列表。"""
    adb = find_adb_binary()
    if not adb:
        raise RuntimeError("未找到 adb 工具")

    norm_base = norm_device_path(logical_path)
    real_dir = adb_sdcard_path(norm_base)
    q_dir = shlex.quote(real_dir)

    # 先检查目录存在，再逐项 stat 输出类型、精确字节数、时间戳、名称
    shell_cmd = (
        f'if [ ! -d {q_dir} ]; then echo "__ERR_NOT_FOUND__"; exit 1; fi; '
        f'cd {q_dir} || exit 1; '
        f'for f in *; do [ -e "$f" ] && stat -c "%F|%s|%Y|%n" "$f"; done'
    )
    rc, out, err = run_cmd_capture([adb, "-s", serial, "shell", shell_cmd], timeout=15)
    if "__ERR_NOT_FOUND__" in out:
        raise RuntimeError(f"目录不存在：{norm_base}")
    if rc != 0:
        msg = (err or out).strip()
        if "not found" in msg.lower() or "offline" in msg.lower():
            raise RuntimeError("设备已断开连接，请检查数据线")
        raise RuntimeError(msg or "读取平板目录失败")

    items = []
    for line in out.splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|", 3)
        if len(parts) != 4:
            continue
        ftype, size_str, mtime_str, name = parts
        name = name.strip()
        if not name or name in (".", ".."):
            continue
        is_dir = "directory" in ftype.lower()
        try:
            size_bytes = 0 if is_dir else int(size_str)
        except ValueError:
            size_bytes = 0
        try:
            mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(mtime_str)))
        except ValueError:
            mtime = ""
        full_path = f"/{name}" if norm_base == "/" else f"{norm_base}/{name}"
        items.append({
            "id": full_path,
            "name": name,
            "path": full_path,
            "is_dir": is_dir,
            "size": size_bytes,
            "mtime": mtime,
        })

    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return items


def adb_stat_file_size(serial: str, logical_file_path: str):
    """读取 ADB 设备上单个文件的精确字节数。"""
    adb = find_adb_binary()
    real_path = adb_sdcard_path(logical_file_path)
    rc, out, _ = run_cmd_capture(
        [adb, "-s", serial, "shell", f"stat -c %s {shlex.quote(real_path)}"],
        timeout=10,
    )
    if rc != 0:
        return None
    try:
        return int(out.strip().splitlines()[-1])
    except Exception:
        return None


# ==============================================================================
# MTP 引擎（华为 MatePad 鸿蒙 NEXT 及仅开 MTP 模式的平板）
# ==============================================================================

def run_mtp_command(args, timeout=20, reset_first=False):
    """执行单条非传输类 mtp-cli 命令（自动清理 ptpcamerad）。"""
    kill_ptpcamerad()
    cmd = [MTP_CLI]
    if reset_first:
        cmd.append("-R")
    cmd.extend(args)
    return run_cmd_capture(cmd, timeout=timeout)


def parse_storages(output: str):
    """解析 mtp-cli storage-list 输出。"""
    storages = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.lower().startswith("selected storage"):
            continue
        m = re.match(r"^(\d+)\s+.*description:\s*(.*)$", line, re.IGNORECASE)
        if m:
            storages.append({
                "id": int(m.group(1)),
                "name": m.group(2).strip() or f"存储 {m.group(1)}",
            })
    return storages


def detect_mtp_devices():
    """探测当前通过 MTP 连接的平板设备（如华为 MatePad）。"""
    if not os.path.isfile(MTP_CLI):
        return []
    try:
        rc, out, _ = run_mtp_command(["storage-list"], timeout=10)
    except Exception:
        return []
    storages = parse_storages(out)
    if rc != 0 or not storages:
        return []

    # 尝试顺手读取一下设备厂商名用于展示（读不到也没关系）
    vendor_label = "MTP 平板"
    try:
        rc_p, out_p, _ = run_cmd_capture(["system_profiler", "SPUSBHostDataType"], timeout=5)
        if rc_p == 0:
            if "HISILICON" in out_p or "Huawei" in out_p or "HDC Device" in out_p:
                vendor_label = "华为 MatePad"
            elif "Xiaomi" in out_p or "Redmi" in out_p:
                vendor_label = "小米 Pad"
    except Exception:
        pass

    devices = []
    for st in storages:
        devices.append({
            "id": f"mtp:{st['id']}",
            "protocol": "mtp",
            "serial": "",
            "storage_id": st["id"],
            "name": f"{vendor_label} · {st['name']} (MTP)",
            "storage_name": f"{vendor_label} · {st['name']}",
            "unauthorized": False,
        })
    return devices


def parse_lsext(output: str, base_path: str):
    """解析 mtp-cli lsext 输出。"""
    items = []
    norm_base = norm_device_path(base_path)
    pattern = re.compile(
        r"^(\d+)\s+(\d+)\s+([0-9a-fA-F]+)\s+(\d+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s{1,2}(.+)$"
    )
    for raw_line in output.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip() or line.lower().startswith("selected storage"):
            continue
        m = pattern.match(line.strip())
        if not m:
            continue
        obj_id = m.group(1)
        obj_type = m.group(3).lower()
        size_bytes = int(m.group(4))
        mtime = m.group(5)
        name = m.group(6).rstrip()
        if not name:
            continue
        is_dir = (obj_type == "3001")
        full_path = f"/{name}" if norm_base == "/" else f"{norm_base}/{name}"
        items.append({
            "id": obj_id,
            "name": name,
            "path": full_path,
            "is_dir": is_dir,
            "size": size_bytes,
            "mtime": mtime,
        })
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return items


def list_mtp_dir_unlocked(storage_id: int, path: str):
    """在已持有 DEVICE_LOCK 的情况下列出 MTP 设备目录。"""
    norm_path = norm_device_path(path)
    rc, out, err = run_mtp_command(
        [f"storage {storage_id}", f'lsext "{mtp_quote(norm_path)}"'],
        timeout=20,
    )
    if rc != 0 and "no mtp device found" in (out + err).lower():
        raise RuntimeError("未检测到 MTP 平板，请确认数据线已连接、平板已解锁且 USB 模式为“传输文件”")
    if rc != 0:
        msg = (err or out).strip() or "读取平板目录失败"
        raise RuntimeError(msg)
    return parse_lsext(out, norm_path)


# ==============================================================================
# 统一传输与管理任务（根据 protocol 自动分派到 ADB 或 MTP）
# ==============================================================================

def parse_device_spec(device_id: str):
    """解析前端传入的 device_id（格式：adb:<serial> 或 mtp:<storage_id>）。"""
    if device_id.startswith("adb:"):
        return "adb", device_id[4:], 1
    if device_id.startswith("mtp:"):
        try:
            sid = int(device_id[4:])
        except ValueError:
            sid = 1
        return "mtp", "", sid
    return "mtp", "", 1


def execute_upload_job(task_id: str, device_id: str, local_paths: list, target_dir: str):
    """后台线程：将 Mac 本地文件/文件夹串行有线直传至平板（ADB/MTP 统一支持）并做字节校验。"""
    protocol, serial, storage_id = parse_device_spec(device_id)
    norm_target = norm_device_path(target_dir)
    total_items = len(local_paths)

    with DEVICE_LOCK:
        try:
            adb = find_adb_binary() if protocol == "adb" else None
            if protocol == "adb" and not adb:
                raise RuntimeError("未找到 adb 工具")

            existing_map = {}
            if protocol == "mtp":
                update_task(status="running", message="正在检查平板目标目录...", progress=0)
                existing_items = list_mtp_dir_unlocked(storage_id, norm_target)
                existing_map = {item["name"]: item for item in existing_items}

            verified_count = 0
            last_local_size = 0
            last_remote_size = 0

            for idx, src_path in enumerate(local_paths, start=1):
                src = Path(src_path)
                if not src.exists():
                    raise RuntimeError(f"本地路径不存在：{src_path}")

                fname = src.name
                is_file = src.is_file()
                local_size = src.stat().st_size if is_file else 0
                last_local_size = local_size
                prefix = f"[{idx}/{total_items}] " if total_items > 1 else ""
                remote_logical = f"/{fname}" if norm_target == "/" else f"{norm_target}/{fname}"

                # MTP 模式同名文件先删后传，避免覆盖异常
                if protocol == "mtp" and fname in existing_map:
                    update_task(
                        filename=fname,
                        source=str(src),
                        target=norm_target,
                        status="running",
                        progress=0,
                        message=f"{prefix}平板中已存在同名项目，正在移除旧文件：{fname}",
                    )
                    run_mtp_command(
                        [f"storage {storage_id}", f'rm "{mtp_quote(remote_logical)}"'],
                        timeout=30,
                    )

                update_task(
                    filename=fname,
                    source=str(src),
                    target=norm_target,
                    status="running",
                    progress=0,
                    local_size=local_size,
                    remote_size=0,
                    verified=False,
                    message=f"{prefix}正在有线上传：{fname}",
                )

                def on_pct(pct):
                    update_task(
                        progress=pct,
                        message=f"{prefix}正在有线上传：{fname}（{pct}%）",
                    )

                if protocol == "adb":
                    # 确保目标目录存在
                    real_target_dir = adb_sdcard_path(norm_target)
                    run_cmd_capture(
                        [adb, "-s", serial, "shell", f"mkdir -p {shlex.quote(real_target_dir)}"],
                        timeout=10,
                    )
                    real_dst = f"{real_target_dir}/{fname}"
                    rc, out = run_process_with_pty_progress(
                        [adb, "-s", serial, "push", str(src), real_dst],
                        on_pct,
                    )
                else:
                    kill_ptpcamerad()
                    rc, out = run_process_with_pty_progress(
                        [
                            MTP_CLI,
                            f"storage {storage_id}",
                            f'cd "{mtp_quote(norm_target)}"',
                            f'put "{mtp_quote(str(src))}"',
                        ],
                        on_pct,
                    )

                if rc != 0:
                    err_lines = [l.strip() for l in out.splitlines() if l.strip()]
                    err_hint = err_lines[-1] if err_lines else f"退出码 {rc}"
                    raise RuntimeError(f"上传 {fname} 失败：{err_hint}")

                # 单文件执行精确字节级完整性校验
                if is_file:
                    update_task(
                        progress=100,
                        status="verifying",
                        message=f"{prefix}正在校验文件完整性：{fname}...",
                    )
                    if protocol == "adb":
                        remote_size = adb_stat_file_size(serial, remote_logical)
                    else:
                        after_items = list_mtp_dir_unlocked(storage_id, norm_target)
                        matched = next((x for x in after_items if x["name"] == fname), None)
                        remote_size = matched["size"] if matched else None

                    if remote_size is None:
                        raise RuntimeError(f"校验失败：平板目录中未找到已上传的 {fname}")
                    last_remote_size = remote_size
                    if remote_size != local_size:
                        raise RuntimeError(
                            f"文件大小不一致（本地 {local_size} B，平板 {remote_size} B），请重试"
                        )
                    verified_count += 1
                else:
                    verified_count += 1

            update_task(
                active=False,
                progress=100,
                status="done",
                verified=True,
                local_size=last_local_size,
                remote_size=last_remote_size,
                message=f"传输完成并校验无损！（共 {verified_count} 项）",
            )
        except Exception as exc:
            update_task(
                active=False,
                status="error",
                verified=False,
                message=str(exc),
            )


def execute_download_job(task_id: str, device_id: str, remote_paths: list, local_dir: str):
    """后台线程：将选中的平板文件/文件夹下载到 Mac 指定目录。"""
    protocol, serial, storage_id = parse_device_spec(device_id)
    dest_root = Path(local_dir)
    if not dest_root.is_dir():
        update_task(active=False, status="error", message=f"Mac 目标目录不存在：{local_dir}")
        return

    total_items = len(remote_paths)
    with DEVICE_LOCK:
        try:
            adb = find_adb_binary() if protocol == "adb" else None
            if protocol == "adb" and not adb:
                raise RuntimeError("未找到 adb 工具")

            for idx, rpath in enumerate(remote_paths, start=1):
                norm_rpath = norm_device_path(rpath)
                fname = Path(norm_rpath).name
                local_target = dest_root / fname
                prefix = f"[{idx}/{total_items}] " if total_items > 1 else ""

                update_task(
                    filename=fname,
                    source=norm_rpath,
                    target=str(dest_root),
                    status="running",
                    progress=0,
                    verified=False,
                    message=f"{prefix}正在下载到 Mac：{fname}",
                )

                def on_pct(pct):
                    update_task(
                        progress=pct,
                        message=f"{prefix}正在下载到 Mac：{fname}（{pct}%）",
                    )

                if protocol == "adb":
                    real_src = adb_sdcard_path(norm_rpath)
                    rc, out = run_process_with_pty_progress(
                        [adb, "-s", serial, "pull", real_src, str(local_target)],
                        on_pct,
                    )
                else:
                    kill_ptpcamerad()
                    rc, out = run_process_with_pty_progress(
                        [
                            MTP_CLI,
                            f"storage {storage_id}",
                            f'get "{mtp_quote(norm_rpath)}" "{mtp_quote(str(local_target))}"',
                        ],
                        on_pct,
                    )

                if rc != 0:
                    err_lines = [l.strip() for l in out.splitlines() if l.strip()]
                    err_hint = err_lines[-1] if err_lines else f"退出码 {rc}"
                    raise RuntimeError(f"下载 {fname} 失败：{err_hint}")

            update_task(
                active=False,
                progress=100,
                status="done",
                verified=True,
                message=f"已成功下载 {total_items} 项到 {dest_root.name}",
            )
        except Exception as exc:
            update_task(
                active=False,
                status="error",
                verified=False,
                message=str(exc),
            )


def execute_adb_install_job(task_id: str, device_id: str, apk_path: str):
    """后台线程：使用 adb install -r 直接将本地 APK 安装到 ADB 平板（如小米 Pad）。"""
    protocol, serial, _ = parse_device_spec(device_id)
    if protocol != "adb":
        update_task(active=False, status="error", message="一键安装仅支持 ADB 连接设备")
        return

    src = Path(apk_path)
    if not src.is_file():
        update_task(active=False, status="error", message=f"APK 文件不存在：{apk_path}")
        return

    with DEVICE_LOCK:
        try:
            adb = find_adb_binary()
            if not adb:
                raise RuntimeError("未找到 adb 工具")

            update_task(
                filename=src.name,
                source=str(src),
                target=f"安装到 {serial}",
                status="running",
                progress=5,
                message=f"正在推送并安装 APK：{src.name}（若平板弹窗请点确认安装）...",
            )

            def on_pct(pct):
                update_task(
                    progress=min(95, pct),
                    message=f"正在推送并安装 APK：{src.name}（{pct}%）...",
                )

            rc, out = run_process_with_pty_progress(
                [adb, "-s", serial, "install", "-r", str(src)],
                on_pct,
            )
            if rc != 0 or "Success" not in out:
                err_lines = [l.strip() for l in out.splitlines() if l.strip()]
                err_hint = err_lines[-1] if err_lines else f"退出码 {rc}"
                raise RuntimeError(f"安装失败：{err_hint}")

            update_task(
                active=False,
                progress=100,
                status="done",
                verified=True,
                message=f"APK 已直接安装成功：{src.name}",
            )
        except Exception as exc:
            update_task(
                active=False,
                status="error",
                verified=False,
                message=str(exc),
            )


# ==============================================================================
# Mac 本地文件系统操作
# ==============================================================================

def list_local_dir(path_str: str, show_hidden: bool = False):
    """读取 Mac 本地目录文件列表。"""
    p = Path(path_str).expanduser()
    if not p.exists() or not p.is_dir():
        raise RuntimeError(f"目录不存在：{path_str}")

    items = []
    try:
        entries = list(p.iterdir())
    except PermissionError:
        raise RuntimeError(f"没有访问权限：{path_str}")

    for entry in entries:
        name = entry.name
        if not show_hidden and name.startswith("."):
            continue
        try:
            st = entry.stat()
            is_dir = entry.is_dir()
            size = 0 if is_dir else st.st_size
            mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
        except OSError:
            continue
        items.append({
            "name": name,
            "path": str(entry),
            "is_dir": is_dir,
            "size": size,
            "mtime": mtime,
        })

    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return str(p.resolve()), items


def get_local_shortcuts():
    """返回 Mac 常用目录快捷入口（自动枚举通用目录、外接/副盘卷与可选自定义配置）。"""
    home = Path.home()
    candidates = []

    # 可选自定义快捷目录配置：~/.androidpad-transfer-shortcuts.json
    # 格式示例：[{"label": "APK 构建目录", "path": "/path/to/Builds/Android"}]
    custom_cfg = home / ".androidpad-transfer-shortcuts.json"
    if custom_cfg.is_file():
        try:
            loaded = json.loads(custom_cfg.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                for item in loaded:
                    if isinstance(item, dict) and item.get("label") and item.get("path"):
                        candidates.append((str(item["label"]), Path(str(item["path"])).expanduser()))
        except Exception:
            pass

    candidates.extend([
        ("桌面", home / "Desktop"),
        ("下载", home / "Downloads"),
        ("文稿", home / "Documents"),
    ])

    # 自动扫描 /Volumes 下已挂载的非系统磁盘卷
    volumes_root = Path("/Volumes")
    if volumes_root.is_dir():
        try:
            for vol in sorted(volumes_root.iterdir(), key=lambda x: x.name.lower()):
                if vol.name.startswith(".") or vol.is_symlink():
                    continue
                if vol.is_dir():
                    candidates.append((vol.name, vol))
        except OSError:
            pass

    candidates.append(("主目录", home))

    result = []
    seen = set()
    for label, p in candidates:
        try:
            if p.exists() and p.is_dir():
                resolved = str(p.resolve())
                if resolved not in seen:
                    seen.add(resolved)
                    result.append({"label": label, "path": resolved})
        except OSError:
            continue
    return result


def pick_files_with_macos_dialog(choose_folder: bool = False):
    """调用 macOS 原生文件/文件夹选择器，零拷贝获取绝对路径。"""
    if choose_folder:
        script = (
            'set f to choose folder with prompt "请选择要上传到平板的文件夹"\n'
            'return POSIX path of f'
        )
    else:
        script = (
            'set fs to choose file with prompt "请选择要上传到平板的文件（可多选）" with multiple selections allowed\n'
            'set out to ""\n'
            'repeat with f in fs\n'
            '  set out to out & (POSIX path of f) & linefeed\n'
            'end repeat\n'
            'return out'
        )
    proc = subprocess.run(
        ["osascript", "-e", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        return []
    return [line.strip().rstrip("/") for line in proc.stdout.splitlines() if line.strip()]


# ==============================================================================
# 快传文字 / 链接（Mac 剪贴板读取、ADB 直开链接/系统分享、全平台交互便签）
# ==============================================================================

URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'\]\)]+", re.IGNORECASE)


def read_macos_clipboard():
    """读取 Mac 当前系统剪贴板文本内容，并自动判断是否包含网址链接。"""
    proc = subprocess.run(
        ["pbpaste"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=3,
    )
    text = proc.stdout if proc.returncode == 0 else ""
    stripped = text.strip()
    urls = URL_EXTRACT_RE.findall(text)
    is_single_url = bool(stripped and re.fullmatch(r"https?://\S+", stripped, re.IGNORECASE))
    return {
        "text": text,
        "is_url": is_single_url,
        "urls": urls[:20],
    }


def normalize_open_url(raw_url: str) -> str:
    """规范化待在平板打开的链接，若未带协议头则自动补全 https://。"""
    u = (raw_url or "").strip()
    if not u:
        raise RuntimeError("链接不能为空")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        u = "https://" + u
    return u


def adb_open_url_unlocked(serial: str, raw_url: str):
    """通过 ADB Intent 直接在平板浏览器打开指定网址。"""
    adb = find_adb_binary()
    if not adb:
        raise RuntimeError("未找到 adb 工具")
    url = normalize_open_url(raw_url)
    shell_cmd = f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}"
    rc, out, err = run_cmd_capture([adb, "-s", serial, "shell", shell_cmd], timeout=12)
    if rc != 0 or "Error:" in out:
        raise RuntimeError((err or out).strip() or "打开链接失败")
    return url


def adb_share_text_unlocked(serial: str, text: str):
    """通过 ADB Intent 唤起平板系统分享/复制面板，把文字直接推送到平板。"""
    adb = find_adb_binary()
    if not adb:
        raise RuntimeError("未找到 adb 工具")
    content = (text or "").strip()
    if not content:
        raise RuntimeError("文字内容不能为空")
    if len(content.encode("utf-8")) > 3000:
        raise RuntimeError("文字过长（超过 3000 字节），请使用「生成快传便签」秒传到平板")
    shell_cmd = (
        "am start -a android.intent.action.SEND -t text/plain "
        f"--es android.intent.extra.TEXT {shlex.quote(content)}"
    )
    rc, out, err = run_cmd_capture([adb, "-s", serial, "shell", shell_cmd], timeout=12)
    if rc != 0 or "Error:" in out:
        raise RuntimeError((err or out).strip() or "推送分享失败")


def build_interactive_note_html(title: str, text: str) -> str:
    """
    生成适配平板浏览器的离线交互便签 HTML：
    - 顶部提供「一键复制全文」按钮（Clipboard API + execCommand 双重兼容）
    - 自动提取所有链接生成快捷打开/复制卡片
    - 正文保留换行且自动将 URL 渲染为可点击超链接
    """
    urls = []
    seen_urls = set()
    for u in URL_EXTRACT_RE.findall(text):
        if u not in seen_urls:
            seen_urls.add(u)
            urls.append(u)

    def linkify(raw_text: str) -> str:
        parts = []
        last = 0
        for m in URL_EXTRACT_RE.finditer(raw_text):
            parts.append(html.escape(raw_text[last:m.start()]))
            u = m.group(0)
            eu = html.escape(u, quote=True)
            parts.append(f'<a href="{eu}" target="_blank" rel="noopener">{eu}</a>')
            last = m.end()
        parts.append(html.escape(raw_text[last:]))
        return "".join(parts)

    links_html = ""
    if urls:
        cards = []
        for idx, u in enumerate(urls):
            eu = html.escape(u, quote=True)
            cards.append(
                f'<div class="link-row">'
                f'<a class="link-url" href="{eu}" target="_blank" rel="noopener">{eu}</a>'
                f'<div class="link-btns">'
                f'<a class="btn sm primary" href="{eu}" target="_blank" rel="noopener">打开</a>'
                f'<button class="btn sm" onclick="copyText(URLS[{idx}])">复制</button>'
                f'</div></div>'
            )
        links_html = f'<section class="card"><h2>识别到的链接（{len(urls)}）</h2>{"".join(cards)}</section>'

    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    raw_json = json.dumps(text, ensure_ascii=False).replace("</", "<\\/")
    urls_json = json.dumps(urls, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", sans-serif; background: #f4f6f9; color: #1e293b; margin: 0; padding: 16px; line-height: 1.65; }}
  .wrap {{ max-width: 860px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }}
  .header {{ background: #fff; border-radius: 14px; padding: 16px 18px; box-shadow: 0 2px 8px rgba(15,23,42,.06); display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }}
  h1 {{ font-size: 18px; margin: 0; }}
  .meta {{ font-size: 12px; color: #64748b; margin-top: 4px; }}
  .card {{ background: #fff; border-radius: 14px; padding: 16px 18px; box-shadow: 0 2px 8px rgba(15,23,42,.06); }}
  h2 {{ font-size: 14px; color: #475569; margin: 0 0 10px 0; }}
  pre {{ white-space: pre-wrap; word-break: break-word; font-family: inherit; font-size: 15px; margin: 0; user-select: text; -webkit-user-select: text; }}
  pre a {{ color: #2563eb; text-decoration: underline; }}
  .btn {{ border: 1px solid #cbd5e1; background: #fff; color: #1e293b; border-radius: 9px; padding: 8px 14px; font-size: 14px; cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; }}
  .btn.primary {{ background: #2563eb; border-color: #2563eb; color: #fff; font-weight: 600; }}
  .btn.sm {{ padding: 5px 10px; font-size: 13px; }}
  .link-row {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 0; border-top: 1px solid #f1f5f9; }}
  .link-row:first-of-type {{ border-top: none; }}
  .link-url {{ color: #2563eb; font-size: 14px; word-break: break-all; flex: 1; text-decoration: none; }}
  .link-btns {{ display: flex; gap: 6px; flex-shrink: 0; }}
  #tip {{ position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%); background: rgba(15,23,42,.9); color: #fff; padding: 8px 16px; border-radius: 8px; font-size: 13px; display: none; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1>{html.escape(title)}</h1>
      <div class="meta">由 Mac 安卓pad传输助手发送 · {now_str}</div>
    </div>
    <button class="btn primary" onclick="copyText(RAW_TEXT)">📋 一键复制全文</button>
  </div>
  {links_html}
  <section class="card">
    <h2>完整内容</h2>
    <pre>{linkify(text)}</pre>
  </section>
</div>
<div id="tip">已复制到剪贴板</div>
<script>
const RAW_TEXT = {raw_json};
const URLS = {urls_json};
function showTip(msg) {{
  const el = document.getElementById('tip');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._t);
  window._t = setTimeout(() => el.style.display = 'none', 2000);
}}
async function copyText(str) {{
  try {{
    if (navigator.clipboard && navigator.clipboard.writeText) {{
      await navigator.clipboard.writeText(str);
      showTip('已复制到平板剪贴板');
      return;
    }}
  }} catch (e) {{}}
  const ta = document.createElement('textarea');
  ta.value = str;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  try {{
    document.execCommand('copy');
    showTip('已复制到平板剪贴板');
  }} catch (e) {{
    showTip('请长按上方文字手动复制');
  }}
  document.body.removeChild(ta);
}}
</script>
</body>
</html>
"""


def execute_send_note_job(task_id: str, device_id: str, text: str, fmt: str, filename: str, target_dir: str):
    """后台线程：将文字/链接生成离线便签文件并有线直传到平板，传完后自动清理临时文件。"""
    tmp_dir = tempfile.mkdtemp(prefix="androidpad_note_")
    try:
        safe_ext = fmt if fmt in ("html", "txt", "md") else "html"
        base_name = (filename or "").strip()
        if not base_name:
            base_name = f"快传便签_{time.strftime('%Y%m%d_%H%M%S')}"
        # 清理文件名非法字符
        base_name = re.sub(r'[\\/:*?"<>|]+', "_", base_name)
        if not base_name.lower().endswith(f".{safe_ext}"):
            full_name = f"{base_name}.{safe_ext}"
        else:
            full_name = base_name

        tmp_file = Path(tmp_dir) / full_name
        if safe_ext == "html":
            content = build_interactive_note_html(base_name, text)
        else:
            content = text
        tmp_file.write_text(content, encoding="utf-8")

        execute_upload_job(task_id, device_id, [str(tmp_file)], target_dir)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ==============================================================================
# USB 反向共享 VPN（基于 gnirehtet，将 Mac 的 VPN 流量经 USB 隧道共享给平板）
# ==============================================================================

def find_gnirehtet_binary():
    """查找本机已安装的 gnirehtet 可执行文件。"""
    candidates = [
        "/opt/homebrew/bin/gnirehtet",
        "/usr/local/bin/gnirehtet",
        shutil.which("gnirehtet"),
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def detect_vpn_dns():
    """
    自动探测 Mac 本机代理（Shadowrocket / Clash 等）的 Fake-IP 虚拟网段：
    若 ifconfig 中存在 198.18.0.x 网段则优先使用 198.18.0.2，否则回退 8.8.8.8。
    """
    try:
        rc, out, _ = run_cmd_capture(["ifconfig"], timeout=3)
        if rc == 0 and "198.18.0." in out:
            return "198.18.0.2", True
    except Exception:
        pass
    return "8.8.8.8", False


def build_vpn_env():
    """构造带正确 ADB 路径的环境变量，确保 gnirehtet 与传输助手共用同一套 adb server。"""
    env = os.environ.copy()
    adb = find_adb_binary()
    extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    if adb:
        env["ADB"] = adb
        extra_paths.insert(0, str(Path(adb).parent))
    env["PATH"] = ":".join(extra_paths) + ":" + env.get("PATH", "")
    return env, adb


def get_vpn_status(serial: str = ""):
    """检测当前 gnirehtet 安装状态、运行进程、推荐 DNS、ADB 隧道状态与最近日志。"""
    gnirehtet_bin = find_gnirehtet_binary()
    detected_dns, has_fakeip = detect_vpn_dns()

    running = False
    running_pids = []
    active_dns = ""
    try:
        rc, out, _ = run_cmd_capture(["pgrep", "-fl", "gnirehtet"], timeout=3)
        if rc == 0:
            for line in out.splitlines():
                line = line.strip()
                if not line or "pgrep" in line:
                    continue
                if "gnirehtet" in line:
                    parts = line.split(None, 1)
                    if parts and parts[0].isdigit():
                        running = True
                        running_pids.append(int(parts[0]))
                        m_dns = re.search(r"-d\s+([0-9a-fA-F.:,]+)", line)
                        if m_dns:
                            active_dns = m_dns.group(1)
    except Exception:
        pass

    # 检测 ADB reverse 隧道是否已建立（不阻塞文件传输锁）
    tunnel_active = False
    adb = find_adb_binary()
    if adb:
        try:
            cmd = [adb, "-s", serial, "reverse", "--list"] if serial else [adb, "reverse", "--list"]
            rc_r, out_r, _ = run_cmd_capture(cmd, timeout=3)
            if rc_r == 0 and "gnirehtet" in out_r:
                tunnel_active = True
        except Exception:
            pass

    recent_logs = ""
    if os.path.isfile(VPN_LOG_PATH):
        try:
            lines = Path(VPN_LOG_PATH).read_text(encoding="utf-8", errors="replace").splitlines()
            recent_logs = "\n".join(lines[-15:])
        except Exception:
            pass

    return {
        "installed": bool(gnirehtet_bin),
        "gnirehtet_path": gnirehtet_bin or "",
        "running": running,
        "pids": running_pids,
        "tunnel_active": tunnel_active,
        "active_dns": active_dns or (detected_dns if running else ""),
        "detected_dns": detected_dns,
        "has_fakeip": has_fakeip,
        "logs": recent_logs,
    }


def start_usb_vpn(custom_dns: str = ""):
    """启动独立后台 gnirehtet autorun 进程（退出传输助手窗口后仍保持 VPN 联网不中断）。"""
    gnirehtet_bin = find_gnirehtet_binary()
    if not gnirehtet_bin:
        raise RuntimeError("未检测到 gnirehtet，请先在终端运行 brew install gnirehtet 安装")

    env, adb = build_vpn_env()
    if not adb:
        raise RuntimeError("未找到 adb 工具，无法启动 USB 共享 VPN")

    dns = (custom_dns or "").strip()
    if not dns:
        dns, _ = detect_vpn_dns()

    status = get_vpn_status()
    if status["running"]:
        # 若已在运行且 DNS 一致，直接返回；若用户切换了 DNS 则重启生效
        if status["active_dns"] == dns:
            return status
        stop_usb_vpn()

    # 写入启动分隔日志，后台脱离父会话常驻运行
    log_fp = open(VPN_LOG_PATH, "a", encoding="utf-8")
    try:
        log_fp.write(f"\n===== [{time.strftime('%Y-%m-%d %H:%M:%S')}] 启动 USB 共享 VPN (DNS={dns}) =====\n")
        log_fp.flush()
        subprocess.Popen(
            [gnirehtet_bin, "autorun", "-d", dns],
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=log_fp,
            env=env,
            start_new_session=True,
        )
    finally:
        log_fp.close()

    time.sleep(1.0)
    return get_vpn_status()


def stop_usb_vpn():
    """先通知平板端停止 gnirehtet VPN 客户端，再结束 Mac 端中继进程。"""
    gnirehtet_bin = find_gnirehtet_binary()
    env, _ = build_vpn_env()
    if gnirehtet_bin:
        try:
            subprocess.run(
                [gnirehtet_bin, "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=6,
            )
        except Exception:
            pass
    try:
        subprocess.run(
            ["pkill", "-f", "gnirehtet"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        pass
    time.sleep(0.4)
    return get_vpn_status()


# ==============================================================================
# HTTP API 处理器
# ==============================================================================

class TabletTransferHandler(BaseHTTPRequestHandler):
    """轻量 HTTP API 与前端页面处理器。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_bytes):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(html_bytes)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            self._send_html(UI_HTML_PATH.read_bytes())
            return

        if path == "/api/task":
            self._send_json({"ok": True, "task": get_task_snapshot()})
            return

        if path == "/api/local/shortcuts":
            self._send_json({"ok": True, "shortcuts": get_local_shortcuts()})
            return

        if path == "/api/clipboard/read":
            try:
                info = read_macos_clipboard()
                self._send_json({"ok": True, **info})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/vpn/status":
            serial = qs.get("serial", [""])[0]
            try:
                self._send_json({"ok": True, "vpn": get_vpn_status(serial)})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/local/list":
            req_path = qs.get("path", [str(Path.home() / "Desktop")])[0]
            show_hidden = qs.get("hidden", ["0"])[0] == "1"
            try:
                resolved, items = list_local_dir(req_path, show_hidden=show_hidden)
                self._send_json({"ok": True, "path": resolved, "items": items})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return

        if path == "/api/devices":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": True, "busy": True, "devices": []})
                return
            with DEVICE_LOCK:
                adb_devs = detect_adb_devices()
                mtp_devs = detect_mtp_devices()
                all_devs = adb_devs + mtp_devs
                self._send_json({
                    "ok": True,
                    "busy": False,
                    "connected": any(not d.get("unauthorized") for d in all_devs),
                    "devices": all_devs,
                })
            return

        if path == "/api/device/list":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "当前正在传输文件，请稍候刷新"}, status=409)
                return
            device_id = qs.get("device", [""])[0]
            req_path = qs.get("path", ["/"])[0]
            if not device_id:
                self._send_json({"ok": False, "error": "未指定设备"}, status=400)
                return

            protocol, serial, storage_id = parse_device_spec(device_id)
            with DEVICE_LOCK:
                try:
                    if protocol == "adb":
                        items = list_adb_dir_unlocked(serial, req_path)
                    else:
                        items = list_mtp_dir_unlocked(storage_id, req_path)
                    self._send_json({
                        "ok": True,
                        "path": norm_device_path(req_path),
                        "items": items,
                    })
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        self._send_json({"ok": False, "error": "未知接口"}, status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception:
            self._send_json({"ok": False, "error": "请求体不是有效的 JSON"}, status=400)
            return

        if path == "/api/local/pick":
            choose_folder = bool(body.get("folder", False))
            paths = pick_files_with_macos_dialog(choose_folder=choose_folder)
            self._send_json({"ok": True, "paths": paths})
            return

        if path == "/api/device/upload":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "已有传输任务正在进行中"}, status=409)
                return
            device_id = body.get("device") or ""
            local_paths = body.get("paths") or []
            target_dir = body.get("target_dir") or "/Download"
            if not device_id:
                self._send_json({"ok": False, "error": "未选择目标设备"}, status=400)
                return
            if not local_paths:
                self._send_json({"ok": False, "error": "请先选择要上传的文件或文件夹"}, status=400)
                return

            task_id = uuid.uuid4().hex[:8]
            update_task(
                id=task_id,
                active=True,
                direction="upload",
                filename=Path(local_paths[0]).name,
                source=local_paths[0],
                target=target_dir,
                progress=0,
                status="running",
                verified=False,
                local_size=0,
                remote_size=0,
                message="正在准备有线上传...",
            )
            threading.Thread(
                target=execute_upload_job,
                args=(task_id, device_id, local_paths, target_dir),
                daemon=True,
            ).start()
            self._send_json({"ok": True, "task_id": task_id})
            return

        if path == "/api/device/download":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "已有传输任务正在进行中"}, status=409)
                return
            device_id = body.get("device") or ""
            remote_paths = body.get("paths") or []
            local_dir = body.get("local_dir") or str(Path.home() / "Downloads")
            if not device_id or not remote_paths:
                self._send_json({"ok": False, "error": "请先选择要下载的平板文件"}, status=400)
                return

            task_id = uuid.uuid4().hex[:8]
            update_task(
                id=task_id,
                active=True,
                direction="download",
                filename=Path(remote_paths[0]).name,
                source=remote_paths[0],
                target=local_dir,
                progress=0,
                status="running",
                verified=False,
                local_size=0,
                remote_size=0,
                message="正在准备下载到 Mac...",
            )
            threading.Thread(
                target=execute_download_job,
                args=(task_id, device_id, remote_paths, local_dir),
                daemon=True,
            ).start()
            self._send_json({"ok": True, "task_id": task_id})
            return

        if path == "/api/device/install_apk":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "已有任务正在进行中"}, status=409)
                return
            device_id = body.get("device") or ""
            apk_path = body.get("path") or ""
            if not device_id.startswith("adb:") or not apk_path:
                self._send_json({"ok": False, "error": "仅 ADB 设备支持直接安装 APK"}, status=400)
                return

            task_id = uuid.uuid4().hex[:8]
            update_task(
                id=task_id,
                active=True,
                direction="install",
                filename=Path(apk_path).name,
                source=apk_path,
                target=device_id,
                progress=0,
                status="running",
                verified=False,
                local_size=0,
                remote_size=0,
                message="正在准备安装 APK...",
            )
            threading.Thread(
                target=execute_adb_install_job,
                args=(task_id, device_id, apk_path),
                daemon=True,
            ).start()
            self._send_json({"ok": True, "task_id": task_id})
            return

        if path == "/api/device/mkdir":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "传输进行中，无法新建文件夹"}, status=409)
                return
            device_id = body.get("device") or ""
            parent_dir = body.get("parent_dir") or "/"
            folder_name = (body.get("name") or "").strip().strip("/")
            if not device_id or not folder_name:
                self._send_json({"ok": False, "error": "参数无效"}, status=400)
                return
            protocol, serial, storage_id = parse_device_spec(device_id)
            norm_parent = norm_device_path(parent_dir)
            new_path = f"/{folder_name}" if norm_parent == "/" else f"{norm_parent}/{folder_name}"
            with DEVICE_LOCK:
                try:
                    if protocol == "adb":
                        adb = find_adb_binary()
                        real_new = adb_sdcard_path(new_path)
                        rc, out, err = run_cmd_capture(
                            [adb, "-s", serial, "shell", f"mkdir -p {shlex.quote(real_new)}"],
                            timeout=15,
                        )
                    else:
                        rc, out, err = run_mtp_command(
                            [f"storage {storage_id}", f'mkpath "{mtp_quote(new_path)}"'],
                            timeout=20,
                        )
                    if rc != 0:
                        raise RuntimeError((err or out).strip() or "新建文件夹失败")
                    self._send_json({"ok": True})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/device/delete":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "传输进行中，无法删除"}, status=409)
                return
            device_id = body.get("device") or ""
            remote_paths = body.get("paths") or []
            if not device_id or not remote_paths:
                self._send_json({"ok": False, "error": "未选择要删除的项目"}, status=400)
                return
            protocol, serial, storage_id = parse_device_spec(device_id)
            with DEVICE_LOCK:
                try:
                    adb = find_adb_binary() if protocol == "adb" else None
                    for rp in remote_paths:
                        norm_rp = norm_device_path(rp)
                        if norm_rp == "/":
                            raise RuntimeError("禁止删除根目录")
                        if protocol == "adb":
                            real_rp = adb_sdcard_path(norm_rp)
                            rc, out, err = run_cmd_capture(
                                [adb, "-s", serial, "shell", f"rm -rf {shlex.quote(real_rp)}"],
                                timeout=30,
                            )
                        else:
                            rc, out, err = run_mtp_command(
                                [f"storage {storage_id}", f'rm "{mtp_quote(norm_rp)}"'],
                                timeout=30,
                            )
                        if rc != 0:
                            raise RuntimeError((err or out).strip() or f"删除 {norm_rp} 失败")
                    self._send_json({"ok": True})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/device/rename":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "传输进行中，无法重命名"}, status=409)
                return
            device_id = body.get("device") or ""
            old_path = body.get("old_path") or ""
            new_name = (body.get("new_name") or "").strip().strip("/")
            if not device_id or not old_path or not new_name:
                self._send_json({"ok": False, "error": "参数无效"}, status=400)
                return
            protocol, serial, storage_id = parse_device_spec(device_id)
            norm_old = norm_device_path(old_path)
            parent = str(Path(norm_old).parent)
            norm_new = f"/{new_name}" if parent == "/" else f"{parent}/{new_name}"
            with DEVICE_LOCK:
                try:
                    if protocol == "adb":
                        adb = find_adb_binary()
                        rc, out, err = run_cmd_capture(
                            [
                                adb,
                                "-s",
                                serial,
                                "shell",
                                f"mv {shlex.quote(adb_sdcard_path(norm_old))} {shlex.quote(adb_sdcard_path(norm_new))}",
                            ],
                            timeout=15,
                        )
                    else:
                        rc, out, err = run_mtp_command(
                            [
                                f"storage {storage_id}",
                                f'rename "{mtp_quote(norm_old)}" "{mtp_quote(new_name)}"',
                            ],
                            timeout=20,
                        )
                    if rc != 0:
                        raise RuntimeError((err or out).strip() or "重命名失败")
                    self._send_json({"ok": True})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/device/reset":
            with ACTIVE_PROC_LOCK:
                if ACTIVE_PROC is not None:
                    try:
                        ACTIVE_PROC.kill()
                    except Exception:
                        pass
            kill_stray_mtp_cli()
            kill_ptpcamerad()
            update_task(active=False, status="idle", progress=0, message="已重置 USB 连接")
            with DEVICE_LOCK:
                adb_devs = detect_adb_devices()
                # MTP 顺便带一次 -R 复位探测
                mtp_devs = []
                if os.path.isfile(MTP_CLI):
                    try:
                        rc, out, _ = run_mtp_command(["storage-list"], timeout=10, reset_first=True)
                        if rc == 0 and parse_storages(out):
                            mtp_devs = detect_mtp_devices()
                    except Exception:
                        pass
                all_devs = adb_devs + mtp_devs
                self._send_json({
                    "ok": True,
                    "connected": any(not d.get("unauthorized") for d in all_devs),
                    "devices": all_devs,
                    "message": "USB 连接已重新扫描" if all_devs else "重置后未检测到设备，请检查数据线与平板解锁状态",
                })
            return

        if path == "/api/device/open_url":
            device_id = body.get("device") or ""
            raw_url = body.get("url") or ""
            protocol, serial, _ = parse_device_spec(device_id)
            if protocol != "adb" or not serial:
                self._send_json({"ok": False, "error": "直开链接仅支持 ADB 连接的平板（如小米 Pad）"}, status=400)
                return
            with DEVICE_LOCK:
                try:
                    opened = adb_open_url_unlocked(serial, raw_url)
                    self._send_json({"ok": True, "url": opened, "message": f"已在平板打开链接：{opened}"})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/device/share_text":
            device_id = body.get("device") or ""
            text = body.get("text") or ""
            protocol, serial, _ = parse_device_spec(device_id)
            if protocol != "adb" or not serial:
                self._send_json({"ok": False, "error": "系统分享面板仅支持 ADB 连接的平板（如小米 Pad）"}, status=400)
                return
            with DEVICE_LOCK:
                try:
                    adb_share_text_unlocked(serial, text)
                    self._send_json({"ok": True, "message": "已推送到平板分享面板，可在平板一键复制或保存到笔记"})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/device/send_note":
            if get_task_snapshot().get("active"):
                self._send_json({"ok": False, "error": "已有传输任务正在进行中"}, status=409)
                return
            device_id = body.get("device") or ""
            text = body.get("text") or ""
            fmt = (body.get("format") or "html").lower()
            filename = body.get("filename") or ""
            target_dir = body.get("target_dir") or "/Download"
            if not device_id:
                self._send_json({"ok": False, "error": "未选择目标平板"}, status=400)
                return
            if not text.strip():
                self._send_json({"ok": False, "error": "发送内容不能为空"}, status=400)
                return

            task_id = uuid.uuid4().hex[:8]
            update_task(
                id=task_id,
                active=True,
                direction="upload",
                filename=filename or "快传便签",
                source="Mac 文本快传",
                target=target_dir,
                progress=0,
                status="running",
                verified=False,
                local_size=0,
                remote_size=0,
                message="正在生成并有线发送快传便签...",
            )
            threading.Thread(
                target=execute_send_note_job,
                args=(task_id, device_id, text, fmt, filename, target_dir),
                daemon=True,
            ).start()
            self._send_json({"ok": True, "task_id": task_id})
            return

        if path == "/api/vpn/start":
            custom_dns = body.get("dns") or ""
            try:
                vpn_state = start_usb_vpn(custom_dns=custom_dns)
                self._send_json({
                    "ok": True,
                    "vpn": vpn_state,
                    "message": "USB 共享 VPN 已启动（首次连接请在平板点击允许 VPN）",
                })
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/vpn/stop":
            try:
                vpn_state = stop_usb_vpn()
                self._send_json({"ok": True, "vpn": vpn_state, "message": "已停止 USB 共享 VPN"})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/shutdown":
            self._send_json({"ok": True, "message": "正在退出平板有线传输助手"})
            threading.Thread(target=lambda: (time.sleep(0.2), os._exit(0)), daemon=True).start()
            return

        self._send_json({"ok": False, "error": "未知接口"}, status=404)


def main():
    port = DEFAULT_PORT
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("127.0.0.1", port), TabletTransferHandler)
    print(f"平板有线传输助手服务已启动: http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
