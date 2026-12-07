# -*- coding: utf-8 -*-
"""
qishui-auto · 自动看广告（GUI）
实时手机截图预览 + OCR 识别信息 + 自动点击 + 运行日志
"""

from __future__ import annotations

import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from shutil import which
from typing import Optional

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageTk

from live_screen import LiveScreen, app_dir, bundle_dir, find_scrcpy

# ---------------- 控制台/编码 ----------------
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 延迟导入 OCR（启动更快，也方便在未装包时提示）
RapidOCR = None

# ========================= 配置 =========================
TARGETS = ["领取奖励", "领取", "继续观看", "领取成功", "我知道了"]
OCR_SCORE = 0.55
OCR_MAX_WIDTH = 720
POLL_INTERVAL = 1.2
CLICK_COOLDOWN = 1.8
# 点击坐标随机抖动（像素），及等待时间浮动，降低脚本特征
CLICK_JITTER = 6
SCREEN_W = 0  # 运行时写入
SCREEN_H = 0
MISS_BACK_THRESHOLD = 6
NO_COOLDOWN_TARGETS = {"领取成功", "领取奖励", "领取", "我知道了"}
CENTER_TARGETS = {"领取奖励", "领取"}
# 「继续观看」以底部大按钮为准（顶部可能有同名关闭/跳过）
BOTTOM_TARGETS = {"继续观看"}
# 单次按倒计时最长等待（秒）。原来直接睡到倒计时结束，会把中途弹出的
# 「继续观看」一起睡过去；缩短等待，最多 6 秒就重新看一眼屏幕。
MAX_COUNTDOWN_WAIT = 6.0
# 同一个倒计时数值持续超过该时长，判定为冻结（视频被弹窗暂停，倒计时不走）。
# 留足余量避免 ADB/帧卡顿导致数值短暂不变被误判；另需连续两帧不变才确认。
FROZEN_CD_SECONDS = 3.5

# ROI 放宽：按钮常在底部，旧值会把 y>0.92 的「领取奖励」滤掉导致只识别不点击
TARGET_ROI = {
    "领取奖励": {"x": (0.10, 0.90), "y": (0.10, 0.98)},
    "领取": {"x": (0.10, 0.90), "y": (0.10, 0.98)},
    "继续观看": {"x": (0.05, 0.98), "y": (0.02, 0.98)},
    "领取成功": {"x": (0.00, 1.00), "y": (0.00, 1.00)},
    "我知道了": {"x": (0.10, 0.90), "y": (0.15, 0.98)},
}

OCR_FIX = {
    "领収": "领取", "领职": "领取", "领敢": "领取", "领联": "领取",
    "奨": "奖", "奬": "奖", "勵": "励",
    "继渎": "继续", "继读": "继续", "観看": "观看", "观着": "观看",
}
COUNTDOWN_PAT = re.compile(
    r"(秒后|后再|再看|再闯|后可|后领|后得|后获得|试看|完整观看|观看完整)"
)

# PyInstaller onefile 下 __file__ 指向 %TEMP%\_MEIxxxx，调试图会写进临时目录并随退出删除，
# 所以打包后用 exe 所在目录（app_dir 已处理 frozen）。
SCRIPT_DIR = app_dir()
DEBUG_DIR = SCRIPT_DIR / "debug_clicks"
# 运行日志与识别历史：追加写文件，启动时回读，重启不丢
LOG_DIR = SCRIPT_DIR / "logs"
LOG_FILE = LOG_DIR / "gui.log"
OCR_LOG = LOG_DIR / "ocr.log"


def _resource_path(rel: str) -> Path:
    """打包内置资源优先取 _MEIPASS，其次源码目录 / exe 旁目录。"""
    for base in (bundle_dir(), SCRIPT_DIR, Path(__file__).resolve().parent):
        p = base / rel
        if p.is_file():
            return p
    return bundle_dir() / rel
# =========================================================


# --------------------------- ADB ---------------------------

def find_adb() -> str:
    # 一键启动器可通过 QISHUI_ADB 指定模拟器自带的 adb，避免版本冲突
    env_adb = os.environ.get("QISHUI_ADB", "").strip()
    if env_adb and Path(env_adb).is_file():
        return env_adb
    # 和 scrcpy 用同一个 adb，版本不一致会互相 kill server
    # 打包 onefile 后内置资源解压到 _MEIPASS（bundle_dir），源码运行时是源码目录
    for base in (SCRIPT_DIR, bundle_dir()):
        local = base / "scrcpy" / "adb.exe"
        if local.is_file():
            return str(local)
    hit = which("adb") or which("adb.exe")
    if hit:
        return hit
    for p in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Android" / "platform-tools" / "adb.exe",
        Path(os.environ.get("ANDROID_HOME", "")) / "platform-tools" / "adb.exe",
        Path(r"C:\platform-tools\adb.exe"),
        SCRIPT_DIR / "platform-tools" / "adb.exe",
        SCRIPT_DIR / "adb.exe",
    ):
        try:
            if p.is_file():
                return str(p)
        except Exception:
            pass
    return "adb"


ADB = find_adb()
# 一键启动器可通过 QISHUI_DEVICE_SERIAL 指定模拟器设备
FORCED_SERIAL = os.environ.get("QISHUI_DEVICE_SERIAL", "").strip() or None
DEVICE_SERIAL: Optional[str] = FORCED_SERIAL
# DEVICE_SERIAL 被设备探测线程和工作线程共同读写，加锁避免竞争
_serial_lock = threading.Lock()
# adb 命令串行锁：设备信息轮询线程与工作线程不要并发打 adb，避免偶发 device offline
_adb_lock = threading.Lock()

# Windows: 调用 adb 时不弹出黑色控制台窗口
CREATE_NO_WINDOW = 0x08000000
_NO_WINDOW = {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}
# adb.exe 依赖同目录的 AdbWinApi.dll / AdbWinUsbApi.dll，显式带上其工作目录，
# 避免 onefile 解压到 _MEIPASS 后从其他工作目录启动时找不到 DLL。
_ADB_CWD = str(Path(ADB).parent) if ADB and Path(ADB).is_file() else None


def adb_args(args: list[str]) -> list[str]:
    with _serial_lock:
        serial = DEVICE_SERIAL
    if serial:
        return [ADB, "-s", serial, *args]
    return [ADB, *args]


def run_adb(args: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
    with _adb_lock:
        return subprocess.run(adb_args(args), capture_output=True, timeout=timeout,
                              cwd=_ADB_CWD, **_NO_WINDOW)


def _kill_scrcpy_by_name() -> None:
    """psutil 不可用时，按映像名结束残留 scrcpy.exe 及其子进程。"""
    if os.name != "nt":
        return
    try:
        subprocess.run(["taskkill", "/IM", "scrcpy.exe", "/T", "/F"],
                       capture_output=True, timeout=8, **_NO_WINDOW)
    except Exception:
        pass


def _scrcpy_residual_processes() -> list:
    """列出本机残留的 scrcpy.exe 进程；psutil 不可用时返回空并交由 taskkill 兜底。"""
    procs = []
    if os.name != "nt":
        return procs
    try:
        import psutil  # type: ignore
        for p in psutil.process_iter(["name", "exe"]):
            try:
                if (p.info.get("name") or "").lower() == "scrcpy.exe":
                    procs.append(p)
            except Exception:
                continue
    except Exception:
        _kill_scrcpy_by_name()
    return procs


def run_adb_text(args: list[str], timeout: int = 15) -> str:
    r = run_adb(args, timeout=timeout)
    return (r.stdout or b"").decode("utf-8", errors="replace").strip()


def run_adb_global(args: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
    # 查设备列表时不带 -s，避免多设备时报错
    with _adb_lock:
        return subprocess.run([ADB, *args], capture_output=True, timeout=timeout,
                              cwd=_ADB_CWD, **_NO_WINDOW)


def run_adb_global_text(args: list[str], timeout: int = 15) -> str:
    r = run_adb_global(args, timeout=timeout)
    return (r.stdout or b"").decode("utf-8", errors="replace").strip()


_DEVICE_RE = re.compile(
    r"^(.*?)\s+(device|offline|unauthorized|recovery|no permissions|authorizing)\b"
)


def parse_adb_devices(text: str) -> list[tuple[str, str]]:
    """解析 adb devices；无线 mDNS 序列号可能带空格，不能只用 split()[0]。"""
    result = []
    for line in (text or "").splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        m = _DEVICE_RE.match(line)
        if m:
            result.append((m.group(1).strip(), m.group(2)))
    return result


_ADB_INIT_PS = r'''$ErrorActionPreference = 'Continue'
$log = Join-Path $env:TEMP 'qishui_ad_init.log'
"=== ADB init $(Get-Date -Format o) ===" | Set-Content -Path $log -Encoding UTF8
function Log($m) { $m | Out-File -Append -Encoding UTF8 $log; Write-Host $m }
$google = '{F72FE0D4-CBCB-407d-8814-9ED673D0DD6B}'
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { Log 'ERROR: not elevated'; exit 1 }
$insts = @(Get-PnpDevice -PresentOnly | Where-Object { $_.FriendlyName -match 'ADB' })
Log ("ADB interfaces: " + $insts.Count)
foreach ($d in $insts) {
    $id = $d.InstanceId
    Log ("interface: " + $id + " status=" + $d.Status)
    & pnputil.exe /enable-device "$id" 2>&1 | ForEach-Object { Log ("enable: " + $_) }
    $key = "HKLM:\SYSTEM\CurrentControlSet\Enum\$id\Device Parameters"
    if (Test-Path $key) {
        $cur = Get-ItemProperty -Path $key
        $g1 = $cur.DeviceInterfaceGUID
        $g2 = ($cur.DeviceInterfaceGUIDs -join ',')
        Log ("guid before: " + $g1 + " | " + $g2)
        if ($g1 -ne $google -or $g2 -notmatch [regex]::Escape($google)) {
            New-ItemProperty -Path $key -Name 'DeviceInterfaceGUID' -PropertyType String -Value $google -Force | Out-Null
            New-ItemProperty -Path $key -Name 'DeviceInterfaceGUIDs' -PropertyType MultiString -Value @($google) -Force | Out-Null
            Log 'guid fixed'
        } else { Log 'guid already ok' }
    } else { Log 'no Device Parameters key' }
    & pnputil.exe /restart-device "$id" 2>&1 | ForEach-Object { Log ("restart: " + $_) }
    Start-Sleep -Milliseconds 800
}
exit 0
'''


def _has_adb_interface() -> bool:
    ps = ("$x = @(Get-PnpDevice -PresentOnly | Where-Object { $_.FriendlyName -match 'ADB' }); "
          "if ($x.Count -gt 0) { 'YES' } else { 'NO' }")
    try:
        r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=25, **_NO_WINDOW)
        return "YES" in (r.stdout or "")
    except Exception:
        return False


def ensure_adb_ready() -> str:
    """启动前初始化 ADB：有 ADB 接口但 adb 看不到设备时，提权修复 GUID/禁用状态。"""
    # 调试/免提权环境可通过环境变量跳过整个初始化流程
    if os.environ.get("QISHUI_SKIP_ADB_INIT", "").strip() in ("1", "true", "True"):
        return ""
    try:
        out = subprocess.run([ADB, "devices"], capture_output=True, text=True,
                             timeout=10, cwd=_ADB_CWD, **_NO_WINDOW).stdout
    except Exception:
        out = ""
    if any(st == "device" for _, st in parse_adb_devices(out)):
        return ""
    if any(st == "unauthorized" for _, st in parse_adb_devices(out)):
        return "ADB 初始化：设备已识别但未授权，请在手机上点「允许 USB 调试」"
    if not _has_adb_interface():
        return "ADB 初始化：未检测到 ADB 接口，请插好数据线并打开 USB 调试"

    tmp = Path(os.environ.get("TEMP", "."))
    ps1 = tmp / "qishui_ad_init.ps1"
    try:
        ps1.write_text(_ADB_INIT_PS, encoding="utf-8")
    except Exception as e:
        return f"ADB 初始化：写入修复脚本失败（{e}）"
    launcher = ("Start-Process -FilePath powershell.exe -ArgumentList "
                f"'-NoProfile','-ExecutionPolicy','Bypass','-File','{ps1}' "
                "-Verb RunAs -Wait -WindowStyle Hidden")
    try:
        r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", launcher],
                           capture_output=True, text=True, timeout=120, **_NO_WINDOW)
    except Exception as e:
        return f"ADB 初始化：提权执行失败（{e}）"
    if r.returncode != 0:
        return "ADB 初始化：需要管理员权限修复 USB 驱动，提权被取消"

    try:
        subprocess.run([ADB, "kill-server"], capture_output=True, timeout=10,
                       cwd=_ADB_CWD, **_NO_WINDOW)
        subprocess.run([ADB, "start-server"], capture_output=True, timeout=10,
                        cwd=_ADB_CWD, **_NO_WINDOW)
        time.sleep(1.0)
        out = subprocess.run([ADB, "devices"], capture_output=True, text=True,
                             timeout=10, cwd=_ADB_CWD, **_NO_WINDOW).stdout
    except Exception as e:
        return f"ADB 初始化：修复后重启 adb 失败（{e}）"
    if any(st == "device" for _, st in parse_adb_devices(out)):
        return "ADB 初始化：USB 驱动已修复，设备已连接"
    return "ADB 初始化：已尝试修复但仍未连接，详见 %TEMP%\\qishui_ad_init.log"


def screenshot() -> Optional[np.ndarray]:
    r = run_adb(["exec-out", "screencap", "-p"], timeout=20)
    if r.returncode != 0 or not r.stdout:
        return None
    return cv2.imdecode(np.frombuffer(r.stdout, np.uint8), cv2.IMREAD_COLOR)


def collect_device_info() -> dict:
    """采集手机基础信息：机型/系统/分辨率/电量/充电/网络。"""
    info: dict = {
        "model": "?",
        "brand": "?",
        "android": "?",
        "resolution": "?",
        "battery": "?",
        "charging": "?",
        "network": "?",
        "ip": "?",
        "wifi": "?",
    }
    try:
        info["model"] = run_adb_text(["shell", "getprop", "ro.product.model"]) or "?"
        info["brand"] = run_adb_text(["shell", "getprop", "ro.product.brand"]) or "?"
        info["android"] = run_adb_text(["shell", "getprop", "ro.build.version.release"]) or "?"
    except Exception:
        pass
    try:
        w, h = get_device_size()
        info["resolution"] = f"{w}x{h}"
    except Exception:
        pass
    # 电量 / 充电
    try:
        bat = run_adb_text(["shell", "dumpsys", "battery"])
        m = re.search(r"level:\s*(\d+)", bat)
        if m:
            info["battery"] = f"{m.group(1)}%"
        st = re.search(r"status:\s*(\d+)", bat)
        # 2=charging 5=full
        if st:
            code = st.group(1)
            info["charging"] = {"2": "充电中", "5": "已充满", "3": "放电", "4": "未充电"}.get(code, f"状态{code}")
        if "AC powered: true" in bat or "USB powered: true" in bat or "Wireless powered: true" in bat:
            if info["charging"] in ("?", "放电", "未充电"):
                info["charging"] = "充电中"
    except Exception:
        pass
    # 网络：WiFi 名 / IP
    try:
        wifi = run_adb_text(["shell", "dumpsys", "wifi"])
        m = re.search(r"mWifiInfo SSID:\s*(.+?),", wifi)
        if not m:
            m = re.search(r'SSID:\s*"?([^",\n]+)"?', wifi)
        if m:
            info["wifi"] = m.group(1).strip().strip('"')
        ip = run_adb_text(["shell", "ip", "-f", "inet", "addr", "show", "wlan0"])
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", ip)
        if m:
            info["ip"] = m.group(1)
            info["network"] = f"WiFi {info['wifi']}" if info["wifi"] not in ("?", "") else "WiFi"
        else:
            # 蜂窝
            cell = run_adb_text(["shell", "ip", "-f", "inet", "addr", "show", "rmnet_data0"])
            m2 = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", cell)
            if m2:
                info["ip"] = m2.group(1)
                info["network"] = "移动数据"
            else:
                info["network"] = "未联网"
    except Exception:
        pass
    return info


def get_device_size() -> tuple[int, int]:
    """读取真机分辨率，优先 Physical size。"""
    txt = run_adb_text(["shell", "wm", "size"])
    m = re.search(r"(\d+)\s*x\s*(\d+)", txt or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    return 1080, 2340


def map_to_device(x: float, y: float, fw: int, fh: int, dw: int, dh: int) -> tuple[int, int]:
    """把影像帧坐标换算成真机点击坐标。"""
    if fw <= 0 or fh <= 0:
        return int(x), int(y)
    return int(round(x * dw / fw)), int(round(y * dh / fh))


def tap(x: int, y: int) -> None:
    """点击并加小幅随机抖动，降低固定坐标点击特征。"""
    time.sleep(random.uniform(0.03, 0.15))
    jx = random.randint(-CLICK_JITTER, CLICK_JITTER)
    jy = random.randint(-CLICK_JITTER, CLICK_JITTER)
    tx, ty = int(x) + jx, int(y) + jy
    if SCREEN_W:
        tx = max(2, min(tx, SCREEN_W - 2))
    if SCREEN_H:
        ty = max(2, min(ty, SCREEN_H - 2))
    run_adb(["shell", "input", "tap", str(tx), str(ty)])


def human_sleep(base: float, spread: float = 0.35) -> None:
    """在 base 附近随机浮动的等待。"""
    time.sleep(max(0.15, base + random.uniform(-spread, spread)))


def press_back() -> None:
    run_adb(["shell", "input", "keyevent", "4"])


# --------------------------- OCR ---------------------------

_ocr = None


def get_ocr():
    global _ocr, RapidOCR
    if _ocr is None:
        if RapidOCR is None:
            from rapidocr_onnxruntime import RapidOCR as _R
            RapidOCR = _R
        _ocr = RapidOCR()
    return _ocr


def normalize(text: str) -> str:
    s = (text or "").strip().replace(" ", "").replace("　", "")
    s = re.sub(r"[×xX✕✖·•|丨\[\]【】()（）]+$", "", s)
    s = re.sub(r"^[×xX✕✖·•|丨]+", "", s)
    for a, b in OCR_FIX.items():
        s = s.replace(a, b)
    return s


def is_countdown_noise(recognized: str) -> bool:
    s = normalize(recognized)
    if not s:
        return True
    if re.search(r"\d+\s*秒", s) or COUNTDOWN_PAT.search(s):
        return True
    return False


def text_hit(recognized: str, target: str) -> bool:
    a, b = normalize(recognized), normalize(target)
    if not a or not b:
        return False
    if is_countdown_noise(a):
        return False
    if len(b) <= 2:
        return a == b or a == b + "了"
    if a == b:
        return True
    if b in a and len(a) <= len(b) + 4:
        return True
    if len(b) >= 4 and any(b[:i] + b[i + 1 :] in a for i in range(len(b))):
        return True
    return False


@dataclass
class OcrBox:
    text: str
    score: float
    cx: float
    cy: float
    matched: str = ""


def run_ocr(screen: np.ndarray) -> list[OcrBox]:
    h, w = screen.shape[:2]
    scale = 1.0
    img = screen
    if w > OCR_MAX_WIDTH:
        scale = OCR_MAX_WIDTH / w
        img = cv2.resize(screen, (OCR_MAX_WIDTH, int(h * scale)), interpolation=cv2.INTER_AREA)
    raw = get_ocr()(img)
    # 兼容新旧 RapidOCR：返回 (result, elapse) 或直接 result 列表
    result = raw[0] if isinstance(raw, tuple) and raw else raw
    boxes: list[OcrBox] = []
    if not result:
        return boxes
    for item in result:
        pts, text, score = item[0], item[1], float(item[2])
        if score < OCR_SCORE:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        cx = (min(xs) + max(xs)) / 2 / scale
        cy = (min(ys) + max(ys)) / 2 / scale
        boxes.append(OcrBox(str(text), score, cx, cy))
    return boxes


def in_roi(target: str, cx: float, cy: float, sw: int, sh: int) -> bool:
    roi = TARGET_ROI.get(target)
    if not roi:
        return True
    x0, x1 = roi["x"]
    y0, y1 = roi["y"]
    return x0 * sw <= cx <= x1 * sw and y0 * sh <= cy <= y1 * sh


def is_live_room(boxes: list[OcrBox], sh: int) -> bool:
    """仅在顶部出现明确直播间特征时返回 True，避免音乐页「关注」误判。"""
    top = sh * 0.18
    has_follow = False
    has_live = False
    for b in boxes:
        if b.cy > top:
            continue
        t = normalize(b.text)
        if "更多直播" in t or t == "正在直播" or t.endswith("的直播间"):
            return True
        if t == "关注":
            has_follow = True
        if "直播" in t:
            has_live = True
    return has_follow and has_live


def is_in_ad(boxes: list[OcrBox]) -> bool:
    for b in boxes:
        t = normalize(b.text)
        if t == "广告" or "秒后可领" in t or re.search(r"\d+\s*秒后", t):
            return True
    return False


def parse_countdown_seconds(boxes: list[OcrBox]) -> Optional[int]:
    """从「03秒后可领奖励 / 再看15秒」等文案解析剩余秒数。"""
    best: Optional[int] = None
    for b in boxes:
        t = normalize(b.text)
        # 03秒后可领奖励 / 5秒后
        m = re.search(r"(\d{1,3})\s*秒后", t)
        if m:
            n = int(m.group(1))
            if 0 <= n <= 180:
                best = n if best is None else min(best, n)
            continue
        # 再看15秒继续解锁
        m = re.search(r"再看\s*(\d{1,3})\s*秒", t)
        if m:
            n = int(m.group(1))
            if 0 <= n <= 180:
                best = n if best is None else min(best, n)
    return best


def _cn_int(s: str) -> Optional[int]:
    """阿拉伯数字或简单中文数字 → int（支持 一~九、十、十一~十九、二十~二十九 等）。"""
    if s.isdigit():
        return int(s)
    digits = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        tens = digits.get(a, 1) if a else 1
        ones = digits.get(b, 0) if b else 0
        return tens * 10 + ones
    return digits.get(s)


def parse_reward_day(boxes: list[OcrBox]) -> Optional[int]:
    """从「第3日无损音质 / 再看1个视频得第3日…」解析奖励进度天数。"""
    for b in boxes:
        t = normalize(b.text)
        m = re.search(r"第\s*([0-9]{1,3}|[一二三四五六七八九十]{1,3})\s*[日天]", t)
        if m:
            v = _cn_int(m.group(1))
            if v is not None and 1 <= v <= 60:
                return v
    return None


def has_continue_watch(boxes: list[OcrBox], sw: int, sh: int) -> bool:
    """「继续观看」大按钮出现 = 广告被奖励弹窗暂停，倒计时不会走。"""
    for b in boxes:
        if not text_hit(b.text, "继续观看"):
            continue
        if not in_roi("继续观看", b.cx, b.cy, sw, sh):
            continue
        if b.cy >= sh * 0.30:  # 顶部同名小标签不算
            return True
    return False


def should_sleep_countdown(in_ad: bool, cd: Optional[int], paused: bool, frozen: bool) -> bool:
    """倒计时可以安全等待时才休眠；被弹窗暂停或数值冻结时直接去点按钮。"""
    return bool(in_ad and cd is not None and cd >= 1 and not paused and not frozen)


# 只关注这几个目标（以及广告/直播间状态词）
FOCUS_WORDS = ("领取", "继续", "观看", "成功", "知道", "广告", "关注", "直播", "反馈")


def is_focus_text(text: str) -> bool:
    t = normalize(text)
    if not t:
        return False
    if any(w in t for w in FOCUS_WORDS):
        return True
    # 倒计时也算状态信息
    if re.search(r"\d+\s*秒", t):
        return True
    return False


def filter_focus(boxes: list[OcrBox], sw: int, sh: int) -> list[OcrBox]:
    """只保留与按钮/状态相关的识别结果，并标记命中目标。"""
    for target in TARGETS:
        for b in boxes:
            if text_hit(b.text, target) and in_roi(target, b.cx, b.cy, sw, sh):
                if not b.matched:
                    b.matched = target
    return [b for b in boxes if b.matched or is_focus_text(b.text)]


def pick_click(boxes: list[OcrBox], sw: int, sh: int) -> Optional[tuple[str, OcrBox, float]]:
    """返回 (target, box, score)。优先级即 TARGETS 顺序。"""
    rejects: list[str] = []
    for target in TARGETS:
        cands = []
        for b in boxes:
            if not text_hit(b.text, target):
                continue
            if not in_roi(target, b.cx, b.cy, sw, sh):
                rejects.append(f"{target}:{b.text!r}@({int(b.cx)},{int(b.cy)}) 出界")
                continue
            cands.append(b)
        if not cands:
            continue
        if target in CENTER_TARGETS:
            mx, my = sw * 0.5, sh * 0.5
            cands.sort(key=lambda b: (-b.score, (b.cx - mx) ** 2 + (b.cy - my) ** 2))
        elif target in BOTTOM_TARGETS:
            # 优先底部按钮，避免点到顶部同名「继续观看」
            cands.sort(key=lambda b: (-b.score, -b.cy, abs(b.cx - sw * 0.5)))
        else:
            cands.sort(key=lambda b: (-b.score, b.cy, -b.cx))
        best = cands[0]
        best.matched = target
        pick_click.last_rejects = []
        return target, best, best.score
    # 便于排查：识别到了但 ROI/文案没过
    if rejects:
        pick_click.last_rejects = rejects[:6]
    else:
        pick_click.last_rejects = []
    return None


pick_click.last_rejects = []  # type: ignore


# --------------------------- GUI ---------------------------

try:
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
except Exception as e:  # pragma: no cover
    print("无法加载 tkinter:", e)
    sys.exit(1)


UI_FONT = "Microsoft YaHei UI"


def _round_rect(canvas, x1, y1, x2, y2, r, **kw):
    """在 Canvas 上画圆角矩形（平滑多边形）。"""
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=24, **kw)


class RoundedCard(tk.Canvas):
    """白色大圆角卡片，内容放进 .body。"""

    def __init__(self, master, *, radius=18, fill="#ffffff",
                 outline="#ececf0", shadow="#e6e6eb", parent_bg="#f5f5f7",
                 padding=16, expand=False):
        super().__init__(master, bg=parent_bg, highlightthickness=0, bd=0)
        self.radius = radius
        self.fill = fill
        self.outline = outline
        self.shadow = shadow
        self.padding = padding
        self.expand = expand
        self.body = tk.Frame(self, bg=fill)
        self._win = self.create_window(padding, padding, anchor="nw", window=self.body)
        self.bind("<Configure>", self._on_resize)
        if not expand:
            self.body.bind("<Configure>", self._on_body)
        self._want_h = 0

    def _on_body(self, e):
        h = e.height + self.padding * 2
        if abs(self._want_h - h) >= 1:
            self._want_h = h
            self.configure(height=h)

    def _on_resize(self, e):
        w, h = max(e.width, 1), max(e.height, 1)
        self.delete("cardbg")
        _round_rect(self, 3, 5, w - 4, h - 1, self.radius,
                    fill=self.shadow, outline="", tags="cardbg")
        _round_rect(self, 1, 1, w - 4, h - 4, self.radius,
                    fill=self.fill, outline=self.outline, tags="cardbg")
        self.tag_lower("cardbg")
        self.coords(self._win, self.padding, self.padding)
        self.itemconfigure(self._win, width=max(1, w - self.padding * 2 - 4))
        if self.expand:
            self.itemconfigure(self._win, height=max(1, h - self.padding * 2 - 4))


class PillButton(tk.Canvas):
    """圆角胶囊按钮，支持 .configure(state="normal"/"disabled")。"""

    STYLES = {
        "primary": ("#0071e3", "#0062c4", "#cfe2f7", "#ffffff", "#ffffff"),
        "danger": ("#ff3b30", "#e0342b", "#f6cfcc", "#ffffff", "#ffffff"),
        "ghost": ("#f2f2f7", "#e8e8ed", "#f7f7f9", "#1d1d1f", "#b6b6bb"),
    }

    def __init__(self, master, text, command=None, kind="primary",
                 parent_bg="#ffffff", height=34, font_size=9):
        super().__init__(master, bg=parent_bg, highlightthickness=0, bd=0,
                         height=height)
        self._text = text
        self._command = command
        self._kind = kind
        self._font = (UI_FONT, font_size, "bold" if kind != "ghost" else "normal")
        self._state = "normal"
        self._hover = False
        import tkinter.font as tkfont
        self._width = tkfont.Font(font=self._font).measure(text) + 36
        self.configure(width=self._width)
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def configure(self, cnf=None, **kw):
        if not hasattr(self, "_state"):
            return super().configure(cnf, **kw) if cnf is not None else super().configure(**kw)
        state = kw.pop("state", None)
        if state is not None:
            self._state = state
            self._draw()
        if cnf is not None or kw:
            return super().configure(cnf, **kw) if cnf is not None else super().configure(**kw)

    def _on_click(self, _e):
        if self._state != "disabled" and self._command:
            self._command()

    def _on_enter(self, _e):
        self._hover = True
        self._draw()

    def _on_leave(self, _e):
        self._hover = False
        self._draw()

    def _draw(self):
        self.delete("all")
        w = max(self.winfo_width(), self._width)
        h = max(self.winfo_height(), int(self["height"]))
        base, hover, disabled, fg, fg_dis = self.STYLES[self._kind]
        if self._state == "disabled":
            fill, color = disabled, fg_dis
        else:
            fill, color = (hover if self._hover else base), fg
        _round_rect(self, 0, 0, w - 1, h - 1, h / 2, fill=fill, outline=fill)
        self.create_text(w / 2, h / 2, text=self._text, fill=color,
                         font=self._font)


class StatusPill(tk.Canvas):
    """苹果风状态胶囊：彩色圆点 + 文案。"""

    def __init__(self, master, parent_bg="#f5f5f7", height=26):
        super().__init__(master, bg=parent_bg, highlightthickness=0, bd=0,
                         height=height)
        self._text = ""
        self._bg = "#f2f2f7"
        self._fg = "#6e6e73"
        self._dot = "#c7c7cc"
        self._font = (UI_FONT, 9, "bold")
        self.bind("<Configure>", lambda e: self._draw())

    def set(self, text, bg, fg, dot):
        import tkinter.font as tkfont
        self._text = text
        self._bg, self._fg, self._dot = bg, fg, dot
        w = tkfont.Font(font=self._font).measure(text) + 44
        self.configure(width=w)
        self._draw()

    def _draw(self):
        self.delete("all")
        w = max(self.winfo_width(), 48)
        h = max(self.winfo_height(), 26)
        _round_rect(self, 0, 0, w - 1, h - 1, h / 2,
                    fill=self._bg, outline=self._bg)
        self.create_oval(12, h / 2 - 3.5, 19, h / 2 + 3.5,
                         fill=self._dot, outline="")
        self.create_text(27, h / 2, text=self._text, fill=self._fg,
                         font=self._font, anchor="w")


class ToggleSwitch(tk.Canvas):
    """苹果风开关：胶囊轨道 + 圆形滑块。"""

    def __init__(self, master, variable, text, parent_bg="#ffffff"):
        import tkinter.font as tkfont
        self._var = variable
        self._text = text
        self._font = (UI_FONT, 9)
        self._tw, self._th = 42, 23
        w = self._tw + 10 + tkfont.Font(font=self._font).measure(text) + 4
        super().__init__(master, width=w, height=30, bg=parent_bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.bind("<Button-1>", self._toggle)
        self.bind("<Configure>", lambda e: self._draw())
        self._var.trace_add("write", lambda *a: self._draw())

    def _toggle(self, _e):
        self._var.set(not bool(self._var.get()))

    def _draw(self):
        self.delete("all")
        on = bool(self._var.get())
        track = "#34c759" if on else "#e3e3e8"
        knob = "#ffffff"
        h = 30
        y0 = (h - self._th) / 2
        _round_rect(self, 0, y0, self._tw, y0 + self._th, self._th / 2,
                    fill=track, outline=track)
        r = self._th / 2 - 3
        cx = (self._tw - self._th / 2 - 1) if on else (self._th / 2 + 1)
        self.create_oval(cx - r, y0 + self._th / 2 - r,
                         cx + r, y0 + self._th / 2 + r,
                         fill=knob, outline="#d9d9de")
        self.create_text(self._tw + 10, h / 2, text=self._text,
                         fill="#1d1d1f", font=self._font, anchor="w")


class PhoneView(tk.Canvas):
    """竖屏手机预览：深色机身 + 圆角屏幕，画面放进 .screen。"""

    def __init__(self, master, parent_bg="#ffffff", ratio=1224 / 2700):
        super().__init__(master, bg=parent_bg, highlightthickness=0, bd=0)
        self.ratio = ratio
        self.screen = tk.Label(self, bg="#000000", fg="#8e8e93",
                               text="📱\n\n尚未连接手机\n启动后自动刷新",
                               font=(UI_FONT, 11), anchor="center")
        self._win = self.create_window(0, 0, anchor="nw", window=self.screen)
        self._screen_wh = (0, 0)
        self.bind("<Configure>", self._layout)

    def set_ratio(self, ratio: float):
        if ratio > 0 and abs(ratio - self.ratio) > 0.01:
            self.ratio = ratio
            self._layout()

    def screen_size(self):
        return self._screen_wh

    def _layout(self, event=None):
        w = event.width if event else self.winfo_width()
        h = event.height if event else self.winfo_height()
        w, h = max(w, 2), max(h, 2)
        pad = 12
        avail_w, avail_h = max(1, w - pad * 2), max(1, h - pad * 2)
        sw = min(avail_w, avail_h * self.ratio)
        sh = sw / self.ratio
        if sh > avail_h:
            sh = avail_h
            sw = sh * self.ratio
        x0, y0 = (w - sw) / 2, (h - sh) / 2
        self.delete("bezel")
        _round_rect(self, x0 + 1, y0 + 5, x0 + sw + 1, y0 + sh + 5, 26,
                    fill="#e8e8ed", outline="", tags="bezel")
        _round_rect(self, x0, y0, x0 + sw, y0 + sh, 26,
                    fill="#1d1d1f", outline="#1d1d1f", tags="bezel")
        inset = max(8, int(sw * 0.028))
        sx0, sy0 = x0 + inset, y0 + inset
        sx1, sy1 = x0 + sw - inset, y0 + sh - inset
        _round_rect(self, sx0, sy0, sx1, sy1, 18,
                    fill="#000000", outline="#000000", tags="bezel")
        self.tag_lower("bezel")
        self.coords(self._win, sx0, sy0)
        self.itemconfigure(self._win, width=max(1, int(sx1 - sx0)),
                           height=max(1, int(sy1 - sy0)))
        self._screen_wh = (int(sx1 - sx0), int(sy1 - sy0))


class App(tk.Tk):
    # ---------- UI ----------
    BG = "#f5f5f7"
    HEADER_BG = "#ffffff"
    CARD = "#ffffff"
    BORDER = "#e5e5ea"
    TEXT = "#1d1d1f"
    MUTED = "#86868b"
    BLUE = "#0071e3"
    GREEN = "#34c759"
    RED = "#ff3b30"
    AMBER = "#ff9f0a"
    PREVIEW_BG = "#f2f2f7"
    UI_FONT = "Microsoft YaHei UI"

    def __init__(self):
        super().__init__()
        self.title("qishui-auto · 自动看广告（GUI）")
        self.geometry("1240x900")
        self.minsize(1120, 800)
        self.configure(bg=self.BG)
        try:
            self._icon_img = self._logo(64)
            self.iconphoto(True, self._icon_img)
        except Exception:
            pass

        self.msg_q: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: Optional[threading.Thread] = None
        self.running = False
        self._live: Optional[LiveScreen] = None
        self._closing = False
        self.clicks = 0
        self.rounds = 0
        self.started_at = 0.0
        self._photo = None
        self._last_frame: Optional[np.ndarray] = None
        self._last_ocr_keys: set[tuple[str, str]] = set()
        self.log_buf = deque(maxlen=2000)

        self._build_style()
        self._build_ui()
        self._load_histories()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(120, self._poll_queue)

        # 启动时探测设备 + 周期刷新手机信息
        self.after(200, self._refresh_device)
        self.after(400, self._refresh_device_info)
        self.after(8000, self._schedule_device_info)

    @staticmethod
    def _logo(size: int = 44):
        """应用图标：优先加载 assets/icon_src.png，缺失时回退蓝底白三角。"""
        icon_path = _resource_path(Path("assets") / "icon_src.png")
        try:
            if icon_path.is_file():
                im = Image.open(icon_path).convert("RGBA")
                side = min(im.size)
                left = (im.width - side) // 2
                top = (im.height - side) // 2
                im = im.crop((left, top, left + side, top + side))
                return ImageTk.PhotoImage(im.resize((size, size), Image.LANCZOS))
        except Exception:
            pass
        n = size * 4
        im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((0, 0, n - 1, n - 1), radius=int(n * 0.24),
                            fill="#0071e3")
        m = n * 0.30
        d.polygon([(n * 0.40, m), (n * 0.72, n * 0.5), (n * 0.40, n - m)],
                  fill="#ffffff")
        return ImageTk.PhotoImage(im.resize((size, size), Image.LANCZOS))


    def _build_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        f = self.UI_FONT
        style.configure(".", font=(f, 10))
        style.configure("TFrame", background=self.BG)
        style.configure("TLabel", background=self.BG, foreground=self.TEXT)

        style.configure("Treeview", background="#ffffff",
                        fieldbackground="#ffffff", foreground=self.TEXT,
                        rowheight=32, borderwidth=0, font=(f, 9))
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.map("Treeview", background=[("selected", "#e5f0ff")],
                  foreground=[("selected", self.TEXT)])
        style.configure("Treeview.Heading", background="#f5f5f7",
                        foreground=self.MUTED, relief="flat",
                        font=(f, 9, "bold"), padding=(6, 8))
        style.map("Treeview.Heading", background=[("active", "#ececf0")])

        style.configure("Vertical.TScrollbar", background="#d1d1d6",
                        troughcolor="#ffffff", bordercolor="#ffffff",
                        arrowcolor="#8e8e93", borderwidth=0, width=8)
        style.map("Vertical.TScrollbar", background=[("active", "#b9b9c0")])

    def _card(self, parent, title, emoji, accent=None, expand=False):
        """白色圆角卡片：标题行 + 分隔线 + 内容区。"""
        card = RoundedCard(parent, parent_bg=self.BG, expand=expand)
        head = tk.Frame(card.body, bg=self.CARD)
        head.pack(fill="x")
        tk.Label(head, text=f"{emoji}  {title}", bg=self.CARD, fg=self.TEXT,
                 font=(self.UI_FONT, 10, "bold")).pack(side="left")
        if accent:
            dot = tk.Canvas(head, width=12, height=12, bg=self.CARD,
                            highlightthickness=0, bd=0)
            dot.create_oval(2, 2, 10, 10, fill=accent, outline="")
            dot.pack(side="right", pady=2)
        tk.Frame(card.body, bg="#f0f0f5", height=1).pack(fill="x", pady=(10, 9))
        body = tk.Frame(card.body, bg=self.CARD)
        body.pack(fill="both", expand=True)
        return card, body

    def _build_ui(self):
        # 顶栏
        top = tk.Frame(self, bg=self.HEADER_BG, height=84)
        top.pack(fill="x")
        top.pack_propagate(False)

        brand = tk.Frame(top, bg=self.HEADER_BG)
        brand.pack(side="left", padx=(22, 0))
        self._brand_img = self._logo(46)
        tk.Label(brand, image=self._brand_img, bg=self.HEADER_BG).pack(
            side="left", padx=(0, 13), pady=19)

        titles = tk.Frame(brand, bg=self.HEADER_BG)
        titles.pack(side="left")
        tk.Label(titles, text="qishui-auto · 自动看广告（GUI）", bg=self.HEADER_BG,
                 fg=self.TEXT, font=(self.UI_FONT, 17, "bold")).pack(anchor="w")
        tk.Label(titles, text="USB 直连 · OCR 识别 · 自动领取时长",
                 bg=self.HEADER_BG, fg=self.MUTED,
                 font=(self.UI_FONT, 9)).pack(anchor="w", pady=(3, 0))

        btns = tk.Frame(top, bg=self.HEADER_BG)
        btns.pack(side="right", padx=20)
        self.btn_start = PillButton(btns, "启动", self.start_bot, "primary",
                                    parent_bg=self.HEADER_BG)
        self.btn_start.pack(side="left", padx=4)
        self.btn_stop = PillButton(btns, "停止", self.stop_bot, "danger",
                                   parent_bg=self.HEADER_BG)
        self.btn_stop.pack(side="left", padx=4)
        self.btn_stop.configure(state="disabled")
        self.screen_off_var = tk.BooleanVar(value=False)
        ToggleSwitch(btns, self.screen_off_var, "熄屏运行",
                     parent_bg=self.HEADER_BG).pack(side="left", padx=10)
        PillButton(btns, "刷新设备", self._refresh_device, "ghost",
                   parent_bg=self.HEADER_BG).pack(side="left", padx=4)
        PillButton(btns, "保存截图", self._save_shot, "ghost",
                   parent_bg=self.HEADER_BG).pack(side="left", padx=4)
        PillButton(btns, "清空日志", self._clear_log, "ghost",
                   parent_bg=self.HEADER_BG).pack(side="left", padx=4)

        tk.Frame(self, bg=self.BORDER, height=1).pack(fill="x")

        # 底部状态栏（先于主体 pack，保证贴底）
        footer = tk.Frame(self, bg=self.BG, height=46)
        footer.pack(side="bottom", fill="x")
        footer.pack_propagate(False)
        tk.Frame(self, bg=self.BORDER, height=1).pack(side="bottom", fill="x")

        self.status_var = tk.StringVar(value="就绪")
        stat_left = tk.Frame(footer, bg=self.BG)
        stat_left.pack(side="left", padx=22, pady=9)
        self.status_pill = StatusPill(stat_left, parent_bg=self.BG)
        self.status_pill.pack(side="left")
        self.status_pill.set("就绪", "#f2f2f7", "#6e6e73", "#c7c7cc")
        self.status_var.trace_add("write", self._on_status_change)
        tk.Label(footer, text="USB 直连模式 · 连接手机后点「启动」",
                 bg=self.BG, fg="#a1a1a6",
                 font=(self.UI_FONT, 8)).pack(side="right", padx=22)

        # 主体
        main = tk.Frame(self, bg=self.BG)
        main.pack(fill="both", expand=True, padx=18, pady=(16, 8))

        # 左：竖屏手机预览
        left_col = tk.Frame(main, bg=self.BG, width=372)
        left_col.pack(side="left", fill="y")
        left_col.pack_propagate(False)

        left, left_body = self._card(left_col, "手机实时影像", "📱",
                                     accent=self.GREEN, expand=True)
        left.pack(fill="both", expand=True)
        self.phone = PhoneView(left_body, parent_bg=self.CARD)
        self.phone.pack(fill="both", expand=True)
        self.preview = self.phone.screen
        self.preview_info = tk.StringVar(value="分辨率: -   缩放: -")
        tk.Label(left_body, textvariable=self.preview_info, bg=self.CARD,
                 fg=self.MUTED, font=("Consolas", 9),
                 anchor="w").pack(fill="x", pady=(10, 0))

        # 右：仪表盘
        right = tk.Frame(main, bg=self.BG)
        right.pack(side="right", fill="both", expand=True)

        # 底部整条日志（先 pack 到底部，避免被上方扩展卡片挤掉）
        logf, log_body = self._card(right, "运行日志", "📝", accent=self.MUTED)
        logf.pack(side="bottom", fill="x")
        self.log_text = tk.Text(log_body, height=7, bg="#fbfbfd", fg="#3a3a3c",
                                insertbackground="#3a3a3c", font=("Consolas", 9),
                                relief="flat", wrap="word", padx=10, pady=8,
                                spacing1=2, spacing3=2, borderwidth=0,
                                highlightthickness=0, selectbackground="#cfe3ff")
        log_scroll = ttk.Scrollbar(log_body, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")
        self.log_text.configure(state="disabled")

        top_area = tk.Frame(right, bg=self.BG)
        top_area.pack(fill="both", expand=True, pady=(0, 12))

        # 中间窄列：手机信息 / 运行统计 / 奖励进度
        mid = tk.Frame(top_area, bg=self.BG, width=340)
        mid.pack(side="left", fill="y")
        mid.pack_propagate(False)

        devf, dev_body = self._card(mid, "手机信息", "📊", accent=self.BLUE)
        devf.pack(fill="x", pady=(0, 12))
        self.device_var = tk.StringVar(value="设备信息获取中…")
        tk.Label(dev_body, textvariable=self.device_var, bg=self.CARD,
                 fg="#3a3a3c", font=(self.UI_FONT, 9), wraplength=300,
                 justify="left", anchor="w").pack(fill="x")

        statf, stat_body = self._card(mid, "运行统计", "📈", accent=self.AMBER)
        statf.pack(fill="x", pady=(0, 12))
        self.stat_var = tk.StringVar(value="点击 0 次 · 轮次 0 · 用时 0s · ADB: 未检测")
        tk.Label(stat_body, textvariable=self.stat_var, bg=self.CARD,
                 fg=self.BLUE, font=("Consolas", 10, "bold"),
                 wraplength=300, justify="left", anchor="w").pack(fill="x")

        dayf, day_body = self._card(mid, "奖励进度", "🎁",
                                    accent="#ff2d55", expand=True)
        dayf.pack(fill="both", expand=True)
        self.day_var = tk.StringVar(value="未识别")
        day_inner = tk.Frame(day_body, bg=self.CARD)
        day_inner.pack(fill="both", expand=True)
        tk.Label(day_inner, textvariable=self.day_var, bg=self.CARD,
                 fg="#ff2d55", font=(self.UI_FONT, 26, "bold"),
                 anchor="center").pack(fill="x", expand=True)
        tk.Label(day_inner, text="根据广告页「第 N 日」自动识别",
                 bg=self.CARD, fg=self.MUTED,
                 font=(self.UI_FONT, 8)).pack(pady=(0, 10))

        # 右侧大卡：重点识别
        ocrf, ocr_body = self._card(top_area, "重点识别", "🔍",
                                    accent="#af52de", expand=True)
        ocrf.pack(side="left", fill="both", expand=True, padx=(12, 0))
        cols = ("time", "text", "score", "pos", "hit")
        self.tree = ttk.Treeview(ocr_body, columns=cols, show="headings", height=10)
        self.tree.heading("time", text="时间")
        self.tree.heading("text", text="识别文本")
        self.tree.heading("score", text="置信度")
        self.tree.heading("pos", text="坐标")
        self.tree.heading("hit", text="命中")
        self.tree.column("time", width=90, minwidth=72, anchor="center", stretch=False)
        self.tree.column("text", width=300, minwidth=160, anchor="w", stretch=False)
        self.tree.column("score", width=80, minwidth=62, anchor="center", stretch=False)
        self.tree.column("pos", width=130, minwidth=100, anchor="center", stretch=False)
        self.tree.column("hit", width=90, minwidth=72, anchor="center", stretch=False)
        self.tree.tag_configure("odd", background="#fafafc")
        self.tree.tag_configure("even", background="#ffffff")
        self.tree.tag_configure("hit", background="#eefbf3", foreground="#166534")
        ocr_scroll = ttk.Scrollbar(ocr_body, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ocr_scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ocr_scroll.pack(side="right", fill="y")

        # 重点识别列宽自适应
        self.tree.bind("<Configure>", self._fit_tree_columns)

    def _fit_tree_columns(self, event):
        """按比例分配列宽；空间不足时压缩次要列，保证「命中」完整显示。"""
        w = max(240, int(event.width) - 4)
        time_w = max(64, int(w * 0.13))
        score_w = max(54, int(w * 0.115))
        pos_w = max(84, int(w * 0.19))
        hit_w = max(72, int(w * 0.14))
        text_w = w - time_w - score_w - pos_w - hit_w
        if text_w < 120:
            time_w = max(50, int(w * 0.11))
            score_w = max(46, int(w * 0.10))
            pos_w = max(70, int(w * 0.17))
            hit_w = max(60, int(w * 0.13))
            text_w = max(80, w - time_w - score_w - pos_w - hit_w)
        self.tree.column("time", width=time_w)
        self.tree.column("text", width=text_w)
        self.tree.column("score", width=score_w)
        self.tree.column("pos", width=pos_w)
        self.tree.column("hit", width=hit_w)

    def _on_status_change(self, *_):
        s = self.status_var.get()
        if "运行中" in s:
            self.status_pill.set(s, "#e8f8ee", "#1a7f37", "#34c759")
        elif "停止" in s or "未连接" in s or "失败" in s:
            self.status_pill.set(s, "#fdeceb", "#d70015", "#ff3b30")
        elif "检测" in s or "正在" in s:
            self.status_pill.set(s, "#fff4e5", "#b25000", "#ff9f0a")
        else:
            self.status_pill.set(s, "#f2f2f7", "#6e6e73", "#c7c7cc")

    # ---------- helpers ----------
    def log(self, msg: str, level: str = "info"):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}\n"
        self.log_buf.append(line)
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        if level == "click":
            self.log_text.tag_add("click", "end-2l", "end-1l")
            self.log_text.tag_configure("click", foreground="#248a3d")
        elif level == "warn":
            self.log_text.tag_add("warn", "end-2l", "end-1l")
            self.log_text.tag_configure("warn", foreground="#b25000")
        elif level == "err":
            self.log_text.tag_add("err", "end-2l", "end-1l")
            self.log_text.tag_configure("err", foreground="#d70015")

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.log_buf.clear()
        self.tree.delete(*self.tree.get_children())
        self._last_ocr_keys.clear()
        for path in (LOG_FILE, OCR_LOG):
            try:
                path.write_text("", encoding="utf-8")
            except Exception:
                pass

    def _load_histories(self):
        """启动时恢复上次的运行日志和识别历史。"""
        try:
            if LOG_FILE.exists():
                lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-400:]
                if lines:
                    self.log_text.configure(state="normal")
                    self.log_text.insert("end", "\n".join(lines) + "\n")
                    self.log_text.see("end")
                    self.log_text.configure(state="disabled")
                    self.log_buf.extend(lines)
        except Exception:
            pass
        try:
            if OCR_LOG.exists():
                for ln in OCR_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]:
                    parts = ln.split("\t")
                    if len(parts) == 5:
                        vals = list(parts)
                        if vals[4] == "-":
                            vals[4] = "—"
                        if vals[4] not in ("—", ""):
                            tag = "hit"
                        else:
                            tag = "odd" if len(self.tree.get_children()) % 2 else "even"
                        self.tree.insert("", "end", values=tuple(vals), tags=(tag,))
                self.tree.yview_moveto(1.0)
        except Exception:
            pass

    def _schedule_device_info(self):
        self._refresh_device_info()
        self.after(8000, self._schedule_device_info)

    def _refresh_device_info(self):
        def work():
            try:
                info = collect_device_info()
                self.msg_q.put(("device_info", info))
            except Exception as e:
                self.msg_q.put(("device_info", {"error": str(e)}))

        threading.Thread(target=work, daemon=True).start()

    def _refresh_device(self):
        def work():
            try:
                out = run_adb_global_text(["devices"])
                ready = [s for s, st in parse_adb_devices(out) if st == "device"]
                if FORCED_SERIAL:
                    if FORCED_SERIAL not in ready:
                        self.msg_q.put(("device", None, f"指定设备未连接: {FORCED_SERIAL}"))
                        return
                    serial = FORCED_SERIAL
                else:
                    if not ready:
                        self.msg_q.put(("device", None, "未连接设备"))
                        return
                    serial = ready[0]
                model = run_adb_text(["shell", "getprop", "ro.product.model"]) or "?"
                self.msg_q.put(("device", serial, f"{serial} ({model})"))
            except Exception as e:
                self.msg_q.put(("device", None, f"设备检测失败: {e}"))

        threading.Thread(target=work, daemon=True).start()
        self.status_var.set("正在检测设备…")

    def _save_shot(self):
        if self._last_frame is None:
            messagebox.showinfo("提示", "还没有截图，请先启动脚本")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".png",
            filetypes=[("PNG", "*.png"), ("JPEG", "*.jpg")],
            initialfile=f"screen_{datetime.now().strftime('%H%M%S')}.png",
        )
        if not path:
            return
        suffix = Path(path).suffix.lower()
        if suffix in (".jpg", ".jpeg"):
            ok = cv2.imwrite(path, self._last_frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
        else:
            ok = cv2.imwrite(path, self._last_frame)
        if not ok:
            messagebox.showerror("保存失败", "截图写入失败，请检查路径是否可写")
            return
        self.log(f"截图已保存: {path}")

    def _update_preview(self, frame: np.ndarray, boxes: list[OcrBox]):
        self._last_frame = frame
        h, w = frame.shape[:2]
        # 画框标注
        vis = frame.copy()
        for b in boxes:
            color = (0, 255, 0) if b.matched else (255, 200, 0)
            thickness = 3 if b.matched else 1
            # 用中心画小框
            x, y = int(b.cx), int(b.cy)
            cv2.rectangle(vis, (max(0, x - 40), max(0, y - 18)),
                          (min(w - 1, x + 120), min(h - 1, y + 18)), color, thickness)

        # 缩放到竖屏手机屏幕区域
        self.phone.set_ratio(w / h if h else 0.45)
        scr_w, scr_h = self.phone.screen_size()
        if scr_w < 40 or scr_h < 40:
            scr_w, scr_h = 400, 880
        scale = max(0.05, min(scr_w / w, scr_h / h))
        disp_w, disp_h = max(1, int(w * scale)), max(1, int(h * scale))
        rgb = cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)
        rgb = cv2.resize(rgb, (disp_w, disp_h), interpolation=cv2.INTER_AREA)
        img = Image.fromarray(rgb)
        self._photo = ImageTk.PhotoImage(img)
        self.preview.configure(image=self._photo, text="")
        self.preview_info.set(f"分辨率: {w}x{h}   显示: {disp_w}x{disp_h}   OCR框: {len(boxes)}")

    def _update_ocr_table(self, boxes: list[OcrBox]):
        """追加历史，不再每帧清空；只记录新出现的文本/命中状态。"""
        ts = datetime.now().strftime("%H:%M:%S")
        rows = []
        seen = set()
        for b in boxes[:30]:
            hit = b.matched or "—"
            key = (b.text[:28], hit)
            if key in seen:
                continue
            seen.add(key)
            rows.append((ts, b.text[:28].replace("\t", " "),
                         f"{b.score:.2f}", f"({int(b.cx)},{int(b.cy)})", hit))
        new_rows = [r for r in rows if (r[1], r[4]) not in self._last_ocr_keys]
        self._last_ocr_keys = {(r[1], r[4]) for r in rows}
        if not new_rows:
            return
        for r in new_rows:
            if r[4] not in ("-", "—", ""):
                tag = "hit"
            else:
                tag = "odd" if len(self.tree.get_children()) % 2 else "even"
            self.tree.insert("", "end", values=r, tags=(tag,))
        children = self.tree.get_children()
        if len(children) > 500:
            for iid in children[: len(children) - 500]:
                self.tree.delete(iid)
        self.tree.yview_moveto(1.0)
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(OCR_LOG, "a", encoding="utf-8") as f:
                for r in new_rows:
                    f.write("\t".join(map(str, r)) + "\n")
        except Exception:
            pass

    def _poll_queue(self):
        latest_frame = None
        latest_boxes = None
        try:
            while True:
                kind = self.msg_q.get_nowait()
                if kind[0] == "log":
                    _, msg, level = kind
                    self.log(msg, level)
                elif kind[0] == "frame":
                    _, latest_frame, latest_boxes = kind
                elif kind[0] == "day":
                    self.day_var.set(f"第 {kind[1]} 日")
                elif kind[0] == "stat":
                    _, clicks, rounds, elapsed, extra = kind
                    self.stat_var.set(
                        f"点击 {clicks} 次 · 轮次 {rounds} · 用时 {elapsed:.0f}s · {extra}"
                    )
                elif kind[0] == "device":
                    _, serial, text = kind
                    if serial:
                        global DEVICE_SERIAL
                        with _serial_lock:
                            DEVICE_SERIAL = FORCED_SERIAL or serial
                        self.status_var.set(f"设备: {text}")
                        self.log(f"已连接设备: {text}", "info")
                    else:
                        self.status_var.set(text)
                        self.log(text, "err")
                elif kind[0] == "device_info":
                    info = kind[1]
                    if "error" in info:
                        self.device_var.set(f"设备信息: {info['error']}")
                    else:
                        self.device_var.set(
                            f"机型: {info.get('brand','?')} {info.get('model','?')}  ·  Android {info.get('android','?')}\n"
                            f"分辨率: {info.get('resolution','?')}  ·  电量: {info.get('battery','?')} ({info.get('charging','?')})\n"
                            f"网络: {info.get('network','?')}  ·  IP: {info.get('ip','?')}\n"
                            f"WiFi: {info.get('wifi','?')}"
                        )
                elif kind[0] == "stopped":
                    self.running = False
                    self.btn_start.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    self.status_var.set("已停止")
        except queue.Empty:
            pass
        # 只画最新一帧，避免队列积压导致画面延迟
        if latest_frame is not None:
            self._update_preview(latest_frame, latest_boxes or [])
            if latest_boxes:
                self._update_ocr_table(latest_boxes)
        self.after(33, self._poll_queue)

    # ---------- 控制 ----------
    def start_bot(self):
        if self.running:
            return
        self.stop_event.clear()
        self.running = True
        self.clicks = 0
        self.rounds = 0
        self.started_at = time.time()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.status_var.set("运行中…")
        self.log("启动自动看广告脚本（实时影像）", "info")
        self.worker = threading.Thread(target=self._worker_loop, daemon=True)
        self.worker.start()

    def stop_bot(self):
        self.stop_event.set()
        self.status_var.set("正在停止…")
        self.log("收到停止指令", "warn")

    def _cleanup_background(self):
        """窗口关闭时停止影像流并结束残留的 scrcpy / adb 后台进程。"""
        if self._closing:
            return
        self._closing = True
        self.stop_event.set()
        # 停掉实时影像流（内部会 kill scrcpy 子进程）
        if self._live is not None:
            try:
                self._live.stop()
            except Exception:
                pass
        # 结束本机由本程序拉起的 scrcpy.exe 残留进程
        try:
            for proc in _scrcpy_residual_processes():
                try:
                    proc.terminate()
                except Exception:
                    pass
        except Exception:
            pass
        # 关闭 adb server，避免 adb.exe 常驻后台
        try:
            run_adb_global(["kill-server"], timeout=8)
        except Exception:
            pass

    def _on_close(self):
        self._cleanup_background()
        self.destroy()

    def _worker_loop(self):
        global DEVICE_SERIAL
        live: Optional[LiveScreen] = None
        try:
            self.msg_q.put(("log", f"ADB: {ADB}", "info"))
            out = run_adb_global_text(["devices"])
            ready = [s for s, st in parse_adb_devices(out) if st == "device"]
            if FORCED_SERIAL:
                if FORCED_SERIAL not in ready:
                    self.msg_q.put(("log", f"指定设备未连接: {FORCED_SERIAL}", "err"))
                    self.msg_q.put(("stopped",))
                    return
                with _serial_lock:
                    DEVICE_SERIAL = FORCED_SERIAL
            else:
                if not ready:
                    self.msg_q.put(("log", "未检测到已授权设备，请开启 USB 调试", "err"))
                    self.msg_q.put(("stopped",))
                    return
                with _serial_lock:
                    DEVICE_SERIAL = ready[0]
                if len(ready) > 1:
                    self.msg_q.put(("log", f"多设备，使用 {ready[0]}", "warn"))

            dev_w, dev_h = get_device_size()
            global SCREEN_W, SCREEN_H
            SCREEN_W, SCREEN_H = dev_w, dev_h
            # 流分辨率保持真机宽高比，避免坐标系/ROI 被拉变形
            scale = 0.5 if dev_w >= 1000 else 1.0
            stream_w, stream_h = int(dev_w * scale) // 2 * 2, int(dev_h * scale) // 2 * 2
            self.msg_q.put(("log", f"真机分辨率 {dev_w}x{dev_h} · 影像流 {stream_w}x{stream_h}", "info"))

            self.msg_q.put(("log", "加载 OCR 模型…", "info"))
            get_ocr()
            self.msg_q.put(("log", "OCR 就绪，启动实时影像流", "info"))
            # 尽量保持设备不休眠（USB 供电时）
            try:
                run_adb_text(["shell", "svc", "power", "stayon", "true"])
            except Exception:
                pass

            live = LiveScreen(
                ADB,
                DEVICE_SERIAL,
                size=f"{stream_w}x{stream_h}",
                on_log=lambda s: self.msg_q.put(("log", s, "info")),
                screen_off=bool(self.screen_off_var.get()),
            )
            self._live = live
            live.start()

            miss = 0
            last_seq = -1
            last_click: dict[tuple, float] = {}
            last_click_cleanup = 0.0
            ocr_gap = 0.0
            last_cd: Optional[int] = None
            last_cd_at = 0.0
            cd_stable_frames = 0  # 倒计时数值连续不变的帧数，避免单帧卡顿误判冻结
            last_day: Optional[int] = None
            while not self.stop_event.is_set():
                # 预览始终跟最新影像帧
                frame = live.latest()
                if frame is None:
                    if int(time.time()) % 3 == 0:
                        self.msg_q.put(("log", f"等待实时影像 mode={live.mode}", "info"))
                    time.sleep(0.15)
                    continue

                seq = live.latest_seq()
                if seq != last_seq:
                    self.msg_q.put(("frame", frame.copy(), []))
                    last_seq = seq

                # OCR 节流：约每 1 秒识别一次，中间只刷预览
                now = time.time()
                if now - ocr_gap < 0.9:
                    time.sleep(0.12)
                    continue
                ocr_gap = now

                boxes = run_ocr(frame)
                sh, sw = frame.shape[:2]
                focus = filter_focus(boxes, sw, sh)
                day = parse_reward_day(boxes)
                if day is not None and day != last_day:
                    last_day = day
                    self.msg_q.put(("day", day))
                    self.msg_q.put(("log", f"识别到奖励进度：第 {day} 日", "click"))
                self.msg_q.put(("frame", frame.copy(), focus))
                self.rounds += 1

                if is_live_room(boxes, sh):
                    self.msg_q.put(("log", "识别到直播间顶部特征，立即返回", "warn"))
                    press_back()
                    miss = 0
                    time.sleep(1.2)
                    continue

                in_ad = is_in_ad(boxes)
                cd = parse_countdown_seconds(boxes)
                now = time.time()
                if cd != last_cd:
                    last_cd = cd
                    last_cd_at = now
                    cd_stable_frames = 0
                else:
                    cd_stable_frames += 1
                # 冻结需同时满足：数值持续超过阈值、且连续多帧不变，排除单帧 ADB/解码卡顿
                frozen = (cd is not None and cd >= 1
                          and (now - last_cd_at) >= FROZEN_CD_SECONDS
                          and cd_stable_frames >= 2)
                paused = has_continue_watch(boxes, sw, sh)

                if should_sleep_countdown(in_ad, cd, paused, frozen):
                    # 按倒计时分段休眠，结束后立刻探查「领取奖励」
                    wait = max(0.3, min(cd - 0.2, MAX_COUNTDOWN_WAIT))
                    self.msg_q.put(("log", f"广告倒计时 {cd}s，等待 {wait:.1f}s 后探查领取奖励", "info"))
                    time.sleep(wait)
                    continue
                if in_ad and cd is not None and cd >= 1:
                    why = "继续观看弹窗" if paused else "倒计时数值冻结"
                    self.msg_q.put(("log", f"倒计时停在 {cd}s（{why}），跳过等待，直接探查按钮", "warn"))

                picked = pick_click(boxes, sw, sh)
                if picked:
                    target, box, score = picked
                    fx, fy = int(box.cx), int(box.cy)
                    # 影像帧坐标 → 真机坐标（帧分辨率可能被缩放）
                    x, y = map_to_device(fx, fy, sw, sh, dev_w, dev_h)
                    # 同点防抖：2 秒内不重复点同一按钮
                    now = time.time()
                    # 定期清理过期防抖记录，避免长时间挂机字典只增不减
                    if now - last_click_cleanup > 10.0:
                        last_click = {k: t for k, t in last_click.items() if now - t < 2.0}
                        last_click_cleanup = now
                    key = (target, x, y)
                    if key in last_click and now - last_click[key] < 2.0:
                        self.msg_q.put(("log", f"跳过重复点击「{target}」@({x},{y})", "warn"))
                        time.sleep(0.4)
                        continue
                    last_click[key] = now
                    self.clicks += 1
                    self.msg_q.put(
                        ("log",
                         f"点击「{target}」 score={score:.2f} text={box.text!r} "
                         f"帧({fx},{fy})→机({x},{y})",
                         "click")
                    )
                    try:
                        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
                        vis = frame.copy()
                        cv2.circle(vis, (fx, fy), 28, (0, 0, 255), 3)
                        cv2.imwrite(str(DEBUG_DIR / f"{datetime.now().strftime('%H%M%S')}_{target}.jpg"), vis)
                    except Exception:
                        pass
                    tap(x, y)
                    miss = 0
                    if target in NO_COOLDOWN_TARGETS:
                        self.msg_q.put(("stat", self.clicks, self.rounds,
                                        time.time() - self.started_at, f"{target} 已点"))
                        continue
                    human_sleep(CLICK_COOLDOWN, 0.5)
                else:
                    tag = "广告中" if in_ad else "待机"
                    preview = " | ".join(normalize(b.text) for b in focus[:8]) or "（无重点文字）"
                    extra = ""
                    if getattr(pick_click, "last_rejects", None):
                        extra = " · 拒绝: " + "; ".join(pick_click.last_rejects[:3])
                    self.msg_q.put(("log", f"未命中[{tag}] {preview[:80]}{extra}", "info"))
                    human_sleep(POLL_INTERVAL, 0.4)
                    if in_ad:
                        miss = 0
                    else:
                        miss += 1
                        if miss >= MISS_BACK_THRESHOLD:
                            self.msg_q.put(("log", f"连续 {miss} 次未命中，按返回防卡死", "warn"))
                            press_back()
                            miss = 0
                            time.sleep(1.5)

                self.msg_q.put((
                    "stat", self.clicks, self.rounds, time.time() - self.started_at,
                    f"{live.mode}/{live.fps:.1f}fps · " + ("广告等待中" if in_ad else "识别中"),
                ))

        except Exception as e:
            self.msg_q.put(("log", f"工作线程异常: {type(e).__name__}: {e}", "err"))
        finally:
            if live is not None:
                try:
                    live.stop()
                except Exception:
                    pass
            self.msg_q.put(("stopped",))


def _write_crash(exc_type, exc_value, exc_tb) -> None:
    """windowed 打包后无控制台，把未捕获异常落到 logs/crash.log 便于排查。"""
    import traceback
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "crash.log", "a", encoding="utf-8") as f:
            f.write(f"\n=== {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=f)
    except Exception:
        pass


def main():
    init_msg = ensure_adb_ready()
    app = App()
    if init_msg:
        app.after(800, lambda: app.log(init_msg, "info"))
    app.mainloop()


if __name__ == "__main__":
    # 捕获主线程未处理异常并落盘；工作线程异常已在 _worker_loop 内记录
    sys.excepthook = _write_crash
    main()
